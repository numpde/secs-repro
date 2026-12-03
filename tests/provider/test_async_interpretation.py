"""Scientific selection yields while shared carriers and source readers work."""

from provider_core.diagnostic_reporting import ReportingSettings

from provider_core.interpreter_settings import InterpreterSettings
from secs_inference.provider.interpreter_config import interpreter_policy

import asyncio
from copy import deepcopy
import json
from time import monotonic
from types import SimpleNamespace
import unittest

from provider_core.execution import ObservationGapExpired
from provider_core.interpreter import ModelWindowExpired
from secs_inference.provider.input_operations import SelectedRepresentation
from secs_inference.provider.interpreter import InterpretationFailed, InterpretationSession, PreparationRejected
from provider_core.hosting import StartDeadlineExpired


def call(name, arguments, identity):
    return {
        "id": identity,
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(arguments),
        },
    }


def choice(identity="choice"):
    return call(
        "select_representation",
        {
            "representation_id": "proton-spectrum",
            "formula": "C2H6O",
            "formula_evidence": {"kind": "job_specification", "quote": "C2H6O"},
            "processing": "as_stored",
            "explanation": "The representation identifies proton data.",
        },
        identity,
    )


async def _accept_selection(action):
    return action


class ScriptedCarrier:
    identity = '{}'
    retirement_confirmed = True

    def __init__(self, *turns):
        self.turns = iter(turns)
        self.requests = []

    async def complete(self, messages, tools, *, not_after=None):
        self.requests.append(deepcopy(messages))
        turn = next(self.turns)

        if isinstance(turn, Exception):
            raise turn

        return {"role": "assistant", "tool_calls": turn}

    async def retire(self):
        pass


class AsyncInterpretationTests(unittest.IsolatedAsyncioTestCase):
    async def test_pre_dispatch_deadline_survives_interpreter_deadline(self):
        refusal = StartDeadlineExpired("fixture no-write deadline")

        async def inspect(_source):
            await asyncio.sleep(0.06)
            raise refusal

        chat = ScriptedCarrier(
            [call("inspect_source", {"source": {"upload_ref": "upload:chosen", "member": None}}, "inspect")]
        )

        session = self.session(chat, inspect)
        session.deadline = monotonic() + 0.05

        with self.assertRaises(StartDeadlineExpired) as caught:
            await session.run(_accept_selection)

        self.assertIs(caught.exception, refusal)

    async def test_observation_expiry_survives_interpreter_deadline(self):
        expiry = ObservationGapExpired(1, executor=SimpleNamespace(_observation_read_started=False))

        async def inspect(_source):
            await asyncio.sleep(0.06)
            raise expiry

        chat = ScriptedCarrier(
            [call("inspect_source", {"source": {"upload_ref": "upload:chosen", "member": None}}, "inspect")]
        )

        session = self.session(chat, inspect)
        session.deadline = monotonic() + 0.05

        with self.assertRaises(ObservationGapExpired) as caught:
            await session.run(_accept_selection)

        self.assertIs(caught.exception, expiry)

    def session(self, chat, inspect, turns=3):
        async def inspect_with_deadline(source, _deadline):
            return await inspect(source)

        return InterpretationSession(
            InterpreterSettings(
                (lambda **_: chat,),
                policy=interpreter_policy(timeout_seconds=3, context_bytes=1000000),
                secrets=()
            ),
            "Find C2H6O",
            (),
            inspect_with_deadline,
            deadline=monotonic() + 3,
            reporting=ReportingSettings(),
        )

    async def test_inspection_yields_and_rejection_keeps_the_original_conversation_budget(self):
        (entered, release) = (asyncio.Event(), asyncio.Event())

        async def inspect(source):
            self.assertEqual(source.upload_ref, "upload:chosen")
            entered.set()
            await release.wait()

            return {"representations": [{"id": "proton-spectrum"}]}

        chat = ScriptedCarrier(
            [call("inspect_source", {"source": {"upload_ref": "upload:chosen", "member": None}}, "inspect")],
            [choice()],
            [call("report_interpretation_problem", {"explanation": "No supported input remains."}, "refusal")],
        )

        session = self.session(chat, inspect)

        async def reject(decision):
            self.assertIsInstance(decision, SelectedRepresentation)
            raise PreparationRejected("The selected representation cannot be prepared.")

        task = asyncio.create_task(session.run(reject))

        try:
            await asyncio.wait_for(entered.wait(), 1)
            self.assertFalse(task.done())
            release.set()

            with self.assertRaises(InterpretationFailed):
                await task

            self.assertEqual(len(chat.requests), 3)
            self.assertEqual(chat.requests[-1][-2]["tool_call_id"], "choice")
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    async def test_multiple_tools_per_turn_perform_no_scientific_access(self):
        async def inspect(_source):
            self.fail("Multiple tools must not execute")

        chat = ScriptedCarrier([choice("one"), choice("two")], [choice("corrected")])
        session = self.session(chat, inspect, turns=2)

        self.assertIsInstance(await session.run(_accept_selection), SelectedRepresentation)
        feedback = chat.requests[-1][-3:-1]

        self.assertEqual([item["tool_call_id"] for item in feedback], ["one", "two"])
        self.assertEqual(len(chat.requests), 2)

    async def test_carrier_failure_is_not_input_feedback_or_an_implicit_resend(self):
        failure = OSError("model service unavailable")
        chat = ScriptedCarrier(failure)
        session = self.session(chat, None)

        with self.assertRaises(OSError) as caught:
            await session.run(_accept_selection)

        self.assertIs(caught.exception, failure)
        self.assertEqual(len(chat.requests), 1)
        self.assertEqual(session.conversation.correction_failures, ())

    async def test_deadline_during_inspection_is_not_semantic_feedback(self):
        entered = asyncio.Event()

        async def inspect(_source):
            entered.set()
            await asyncio.sleep(0.06)
            raise ModelWindowExpired()

        chat = ScriptedCarrier(
            [call("inspect_source", {"source": {"upload_ref": "upload:chosen", "member": None}}, "inspect")]
        )

        session = self.session(chat, inspect)
        session.deadline = monotonic() + 0.05

        with self.assertRaises(InterpretationFailed):
            await session.run(_accept_selection)

        self.assertTrue(entered.is_set())
        self.assertEqual(len(chat.requests), 1)
        self.assertEqual(len(chat.requests), 1)
        self.assertEqual(session.rejections, [])

    async def test_cancelled_observation_does_not_turn_interruption_into_input_feedback(self):
        for phase in ("carrier", "inspection"):
            with self.subTest(phase=phase):
                entered = asyncio.Event()

                class Carrier(ScriptedCarrier):
                    async def complete(self, messages, tools, *, not_after=None):
                        if phase == "carrier":
                            self.requests.append(deepcopy(messages))
                            entered.set()
                            await asyncio.Event().wait()

                        return await super().complete(messages, tools, not_after=not_after)

                async def inspect(_source):
                    entered.set()
                    await asyncio.Event().wait()

                chat = Carrier(
                    [call("inspect_source", {"source": {"upload_ref": "upload:chosen", "member": None}}, "inspect")]
                )

                session = self.session(chat, inspect)
                task = asyncio.create_task(session.run(_accept_selection))

                await asyncio.wait_for(entered.wait(), 1)
                task.cancel()

                with self.assertRaises(asyncio.CancelledError):
                    await task

                self.assertEqual(len(chat.requests), 1)
                self.assertEqual(session.conversation.correction_failures, ())
                self.assertEqual(session.rejections, [])
