# ruff: noqa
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

"""The deployed agent: a coding run whose trajectory lives in the session.

``CoderAgent(BaseAgent)`` validates the JSON dispatch payload
(``{repo, sha, branch, issue}``), prepares the git workspace
(``app.workspace``), and delegates the coding loop in-process to
``AntigravityAgent`` (``google.adk.labs.antigravity.AntigravityAgent``)
configured with ``LocalAgentConfig`` and ``CapabilitiesConfig``
(``google.antigravity``). Yielding an ADK event per step is what makes the
trajectory something Agent Platform can render: the Runner persists each event
to Agent Platform Sessions as it arrives.

Three measured facts shape what follows, and none is guessable:

1. ``LocalAgentConfig``'s default policy is ``confirm_run_command``, and with no
   handler it **denies ``run_command`` outright**. Unattended that means the
   agent cannot run the tests -- and it will report them as passing anyway.
   ``policy.allow_all()`` is required, not a convenience.
2. ``policy.workspace_only([tree])`` restricts the **file tools only** -- its
   own docstring says "Other tools are unaffected". Measured: refused
   ``write_to_file`` outside the tree, then wrote the same path through the
   shell. It is a guardrail against a stray edit, not a sandbox. The disposable
   container is the boundary.
3. ``AntigravityAgent`` stores ``_antigravity_conversation_id_coder`` in ADK
   session state via ``EventActions(state_delta=...)`` and resumes
   ``<save_dir>/<conversation_id>.db`` via ``CREATE_OR_RESUME``. If
   ``<conversation_id>.db`` is absent on this container instance's ``/tmp``, we
   clear the stale state key before running so
   ``_resume_was_silently_dropped()`` does not raise ``RuntimeError`` --
   resuming the trajectory when the same instance serves the next dispatch and
   starting cleanly when a new instance takes over. **The branch remains the
   durable record across instances**, which is why the agent is told to push
   after every iteration rather than at the end.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncGenerator

from google.adk.agents.base_agent import BaseAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.apps import App
from google.adk.events.event import Event
from google.adk.events.event_actions import EventActions
from google.genai import types

from app import workspace

logger = logging.getLogger(__name__)

MODEL = os.environ.get("CODER_MODEL", "gemini-3.6-flash")
# The whole Gemini 3 family answers only from `global`; a regional endpoint
# returns a 404 that names the model and reads like a typo.
MODEL_LOCATION = os.environ.get("MODEL_LOCATION", "global")
# Outside the workspace root on purpose: workspace.prepare wipes that directory,
# and this is where the resumable trajectory lives.
SAVE_DIR = "/tmp/agentic-sdlc-trajectories"
# The invocation cap is ~600s and hard. The coding loop gets less than that so
# its final push lands on the right side of the deadline.
BUDGET_SECONDS = float(os.environ.get("INVOCATION_BUDGET_SECONDS", "500"))
KILL_AFTER = BUDGET_SECONDS + 30
CONVERSATION_ID_STATE_KEY = "_antigravity_conversation_id_coder"

TASK = """\
You are finishing an implementation in this repository, against a contract you \
did not write and may not change.

1. Read `docs/spec.md`. It is the specification, and it has already been \
   argued over -- treat it as settled.
2. Read the contract tests (`tests/`, especially any `test_*_contract.py`). \
   They encode the spec's resolved ambiguities. **Do not edit any test file.**
3. Write the implementation until the tests pass. Run `python -m pytest -q` \
   yourself after every change; do not assume a change worked.
4. Call `commit_and_push` after every iteration that changes a file, with a \
   message a reviewer could follow. The branch is the only durable record of \
   this run -- if you are cut off, whatever you last pushed is all that survives.
5. Call `time_remaining` when you are unsure how much room is left. When it is \
   nearly gone, push and report honestly where you got to. A truthful partial \
   result is worth more than a claim of success.

Never report tests as passing unless you ran them and saw them pass.
"""

# The issue is the team's record of this work, so the commits reference it and
# merging the branch closes it. Every commit carries the trailer rather than
# only the last: the invocation is capped, so any push could be the final one,
# and a repeated Closes line costs nothing.
ISSUE_RULE = """\
This work is tracked by issue #{issue}. End every commit message with a line \
reading `Closes #{issue}`.
"""

USAGE = (
    'Send a JSON payload naming the work, for example:\n'
    '  {"repo": "you/your-fork", "sha": "<commit>", "branch": "agent/parse",\n'
    '   "issue": "1"}\n'
    'The sha is pinned deliberately: nothing committed after dispatch is visible.'
)


def _payload(ctx: InvocationContext) -> dict | None:
    """The dispatch payload, or None if the message was not one."""
    for part in (ctx.user_content.parts if ctx.user_content and ctx.user_content.parts else []):
        if not part.text:
            continue
        try:
            parsed = json.loads(part.text.strip())
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and {"repo", "sha", "branch"} <= parsed.keys():
            return parsed
    return None


def _build_coding_agent(name: str, tree: str) -> BaseAgent:
    """Build the in-process AntigravityAgent scoped to the prepared repository tree."""
    from google.adk.labs.antigravity import AntigravityAgent
    from google.antigravity import CapabilitiesConfig, LocalAgentConfig
    from google.antigravity.hooks import policy

    config = LocalAgentConfig(
        workspaces=[tree],
        capabilities=CapabilitiesConfig(),
        policies=[policy.allow_all(), *policy.workspace_only([tree])],
        tools=[workspace.commit_and_push, workspace.time_remaining],
        vertex=True,
        project=os.environ.get("GOOGLE_CLOUD_PROJECT", ""),
        location=MODEL_LOCATION,
        model=MODEL,
        save_dir=SAVE_DIR,
        system_instructions=(
            "You are a careful engineer working alone against a deadline. You "
            "verify by running things, never by reasoning about what would "
            "happen. You push your work as you go."
        ),
    )
    return AntigravityAgent(name=name, config=config)


class CoderAgent(BaseAgent):
    """Runs one coding job, reporting every step as an event in the session."""

    async def _run_async_impl(
        self, ctx: InvocationContext
    ) -> AsyncGenerator[Event, None]:
        def say(text: str) -> Event:
            return Event(
                invocation_id=ctx.invocation_id,
                author=self.name,
                content=types.Content(role="model", parts=[types.Part(text=text)]),
            )

        job = _payload(ctx)
        if job is None:
            yield say(f"I could not read a dispatch payload.\n\n{USAGE}")
            return

        yield say(
            f"Dispatching {job['repo']} at {job['sha'][:12]} onto {job['branch']}."
        )

        workspace.set_budget(BUDGET_SECONDS)
        tree, note = await workspace.prepare(job["repo"], job["sha"], job["branch"])
        if tree is None:
            yield say(note)
            return
        yield say(note)

        os.makedirs(SAVE_DIR, exist_ok=True)

        stored_id = (
            ctx.session.state.get(CONVERSATION_ID_STATE_KEY)
            if ctx.session and ctx.session.state
            else None
        )
        replayed = bool(
            stored_id and os.path.exists(os.path.join(SAVE_DIR, f"{stored_id}.db"))
        )
        if stored_id and not replayed:
            ctx.session.state.pop(CONVERSATION_ID_STATE_KEY, None)
            yield Event(
                invocation_id=ctx.invocation_id,
                author=self.name,
                branch=ctx.branch,
                actions=EventActions(state_delta={CONVERSATION_ID_STATE_KEY: None}),
            )
        yield say(
            f"session {ctx.session.id} ({'resumed' if stored_id else 'new'}); "
            f"SDK conversation {'replayed' if replayed else 'fresh'}"
        )

        task = TASK + (
            "\n" + ISSUE_RULE.format(issue=job["issue"]) if job.get("issue") else ""
        )
        coding_ctx = ctx.model_copy(
            update={"user_content": types.Content(role="user", parts=[types.Part(text=task)])}
        )

        coding_agent = _build_coding_agent(self.name, tree)
        started = time.monotonic()
        calls = 0
        try:
            async with asyncio.timeout(KILL_AFTER):
                async for event in coding_agent._run_async_impl(coding_ctx):
                    for part in (
                        event.content.parts
                        if event.content and event.content.parts
                        else []
                    ):
                        if getattr(part, "function_call", None):
                            calls += 1
                    yield event
        except TimeoutError:
            yield say(
                f"the coding run was killed at {KILL_AFTER:.0f}s. Whatever it pushed "
                "before then is on the branch."
            )

        unlanded = await workspace.verify_pushed()
        if unlanded:
            yield say(f"THE WORK DID NOT LAND: {unlanded}")

        yield say(
            f"{calls} tool calls in {round(time.monotonic() - started, 1)}s, "
            f"{round(workspace.seconds_left())}s of budget left."
        )


root_agent = CoderAgent(
    name="coder",
    description="Implements a pinned commit's contract and pushes the result.",
)

app = App(
    root_agent=root_agent,
    name="app",
)
