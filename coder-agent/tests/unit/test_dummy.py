# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Unit tests for in-process CoderAgent conversation state and trajectory handling."""

from __future__ import annotations

import json
import os
from unittest.mock import AsyncMock

import pytest
from google.adk.agents.base_agent import BaseAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events.event import Event
from google.adk.events.event_actions import EventActions
from google.adk.sessions.in_memory_session_service import InMemorySessionService
from google.genai import types

from app import agent as app_agent
from app import workspace


async def _make_ctx(
    payload: dict[str, str], state: dict[str, object]
) -> InvocationContext:
    session_service = InMemorySessionService()
    session = await session_service.create_session(
        app_name="app",
        user_id="dev-user",
        session_id="sess-123",
        state=state,
    )
    return InvocationContext(
        invocation_id="inv-1",
        agent=app_agent.root_agent,
        session=session,
        session_service=session_service,
        user_content=types.Content(
            role="user", parts=[types.Part(text=json.dumps(payload))]
        ),
    )


@pytest.mark.asyncio
async def test_coder_agent_clears_stale_conversation_id_when_db_missing(
    monkeypatch, tmp_path
) -> None:
    """When <stored_id>.db is missing from SAVE_DIR, CoderAgent clears the stale state key."""
    save_dir = str(tmp_path / "trajectories")
    monkeypatch.setattr(app_agent, "SAVE_DIR", save_dir)
    monkeypatch.setattr(
        workspace,
        "prepare",
        AsyncMock(return_value=(str(tmp_path / "tree"), "started at abcdef123456")),
    )
    monkeypatch.setattr(workspace, "verify_pushed", AsyncMock(return_value=None))
    monkeypatch.setattr(workspace, "seconds_left", lambda: 450.0)

    seen_state_during_coding: dict[str, object] = {}

    class FakeCodingAgent(BaseAgent):
        async def _run_async_impl(self, ctx: InvocationContext):
            seen_state_during_coding.update(ctx.session.state)
            yield Event(
                invocation_id=ctx.invocation_id,
                author=self.name,
                actions=EventActions(
                    state_delta={app_agent.CONVERSATION_ID_STATE_KEY: "conv-fresh-999"}
                ),
                content=types.Content(
                    role="model", parts=[types.Part(text="Implemented.")]
                ),
            )

    monkeypatch.setattr(
        app_agent,
        "_build_coding_agent",
        lambda name, tree: FakeCodingAgent(name=name),
    )

    ctx = await _make_ctx(
        {"repo": "org/repo", "sha": "abcdef1234567890", "branch": "agent/fix", "issue": "7"},
        state={app_agent.CONVERSATION_ID_STATE_KEY: "stale-missing-db"},
    )

    events = [ev async for ev in app_agent.root_agent._run_async_impl(ctx)]

    # Stale key was popped from ctx.session.state before delegating to _build_coding_agent
    assert app_agent.CONVERSATION_ID_STATE_KEY not in seen_state_during_coding
    # And a clearing state_delta event was emitted
    assert any(
        ev.actions
        and ev.actions.state_delta == {app_agent.CONVERSATION_ID_STATE_KEY: None}
        for ev in events
    )
    texts = [
        part.text
        for ev in events
        for part in (ev.content.parts if ev.content and ev.content.parts else [])
        if part.text
    ]
    assert any("session sess-123 (resumed); SDK conversation fresh" in t for t in texts)


@pytest.mark.asyncio
async def test_coder_agent_replays_when_db_exists_and_relays_events(
    monkeypatch, tmp_path
) -> None:
    """When <stored_id>.db exists in SAVE_DIR, CoderAgent preserves the key, relays events, and counts tool calls."""
    save_dir = str(tmp_path / "trajectories")
    os.makedirs(save_dir, exist_ok=True)
    with open(os.path.join(save_dir, "conv-existing-123.db"), "wb") as fh:
        fh.write(b"sqlite3")

    monkeypatch.setattr(app_agent, "SAVE_DIR", save_dir)
    monkeypatch.setattr(
        workspace,
        "prepare",
        AsyncMock(return_value=(str(tmp_path / "tree"), "resumed agent/fix")),
    )
    verify_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(workspace, "verify_pushed", verify_mock)
    monkeypatch.setattr(workspace, "seconds_left", lambda: 488.0)

    seen_state_during_coding: dict[str, object] = {}

    class FakeCodingAgent(BaseAgent):
        async def _run_async_impl(self, ctx: InvocationContext):
            seen_state_during_coding.update(ctx.session.state)
            yield Event(
                invocation_id=ctx.invocation_id,
                author=self.name,
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                name="run_command", args={"command": "pytest -q"}
                            )
                        )
                    ],
                ),
            )
            yield Event(
                invocation_id=ctx.invocation_id,
                author=self.name,
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_response=types.FunctionResponse(
                                name="run_command", response={"output": "3 passed"}
                            )
                        )
                    ],
                ),
            )
            yield Event(
                invocation_id=ctx.invocation_id,
                author=self.name,
                content=types.Content(
                    role="model", parts=[types.Part(text="All tests pass.")]
                ),
            )

    monkeypatch.setattr(
        app_agent,
        "_build_coding_agent",
        lambda name, tree: FakeCodingAgent(name=name),
    )

    ctx = await _make_ctx(
        {"repo": "org/repo", "sha": "abcdef1234567890", "branch": "agent/fix", "issue": "7"},
        state={app_agent.CONVERSATION_ID_STATE_KEY: "conv-existing-123"},
    )

    events = [ev async for ev in app_agent.root_agent._run_async_impl(ctx)]

    assert (
        seen_state_during_coding.get(app_agent.CONVERSATION_ID_STATE_KEY)
        == "conv-existing-123"
    )
    verify_mock.assert_awaited_once()

    texts = [
        part.text
        for ev in events
        for part in (ev.content.parts if ev.content and ev.content.parts else [])
        if part.text
    ]
    assert any(
        "session sess-123 (resumed); SDK conversation replayed" in t for t in texts
    )
    assert any("All tests pass." in t for t in texts)
    assert any("1 tool calls in " in t and "488s of budget left." in t for t in texts)
