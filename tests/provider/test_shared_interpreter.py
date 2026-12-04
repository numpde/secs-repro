"""Exercise SECS decisions through the shared multi-model interpreter."""

from provider_core.interpreter_settings import InterpreterSettings
from secs_inference.provider.interpreter_config import interpreter_policy

import asyncio
import json
from time import monotonic
from types import SimpleNamespace
import unittest

from secs_inference.provider.interpreter import InterpretationSession
from secs_inference.provider.interpreter import InterpretationFailed
from secs_inference.provider.input_operations import SelectedRepresentation
from nmr_diagnostics import Sensitivity, render
from provider_core.diagnostic_reporting import ReportingSettings, admit_diagnostic
from provider_core.interpreter import ModelWindowExpired
from provider_core.chat_errors import ChatFailed


def call(name, arguments, identity="one"):
    return {
        "role": "assistant",
        "tool_calls": [
            {
                "id": identity,
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(arguments),
                },
            }
        ],
    }


class Endpoint:
    identity = b"{}"
    retirement_confirmed = True

    def __init__(self, response):
        self.response = response
        self.responses = iter(response if isinstance(response, list) else [response])
        self.retired = False
        self.requests = []

    async def complete(self, messages, tools, *, not_after):
        self.requests.append(messages)

        return next(self.responses)

    async def retire(self):
        self.retired = True


class SharedInterpreterTests(unittest.IsolatedAsyncioTestCase):
    async def test_report_explanation_is_available_only_through_history_read(self):
        explanation = "FOREIGN_SOURCE_CANARY lacks a complete multiplicity assignment."
        first = Endpoint(call("report_interpretation_problem", {"explanation": explanation}, "report"))

        second = Endpoint(
            [
                call("read_interpretation_records", {"records": [{"ref": "record-1"}]}, "read"),
                call(
                    "select_representation",
                    {
                        "representation_id": "spectrum",
                        "formula": "C2H6O",
                        "formula_evidence": {"kind": "job_specification", "quote": "C2H6O"},
                        "processing": "as_stored",
                        "explanation": "The proton spectrum.",
                    },
                    "select",
                ),
            ]
        )

        def factory(endpoint):
            return lambda **_settings: endpoint

        policy = interpreter_policy(timeout_seconds=5, context_bytes=1000000)
        settings = InterpreterSettings((factory(first), factory(second)), policy=policy, secrets=())

        session = InterpretationSession(
            settings,
            "Find C2H6O",
            (),
            None,
            deadline=monotonic() + 5,
            reporting=ReportingSettings(),
        )

        async def prepare(choice):
            return choice

        self.assertIsInstance(await session.run(prepare), SelectedRepresentation)
        self.assertEqual(2, len(second.requests))
        self.assertNotIn(explanation, json.dumps(second.requests[0]))
        self.assertIn(explanation, json.dumps(second.requests[1]))
        self.assertTrue(first.retired)
        self.assertTrue(second.retired)

        next_endpoint = Endpoint(
            call(
                "select_representation",
                {
                    "representation_id": "other-spectrum",
                    "formula": "CH4",
                    "formula_evidence": {"kind": "job_specification", "quote": "CH4"},
                    "processing": "as_stored",
                    "explanation": "A different job.",
                },
            )
        )

        next_session = InterpretationSession(
            InterpreterSettings(
                (factory(next_endpoint),),
                policy=policy,
                secrets=(),
            ),
            "Other source: CH4; OTHER_JOB_CANARY",
            (),
            None,
            deadline=monotonic() + 5,
            reporting=ReportingSettings(),
        )

        self.assertIsInstance(await next_session.run(prepare), SelectedRepresentation)
        self.assertNotIn(explanation, json.dumps(next_endpoint.requests))

        state_message = next(
            message["content"]
            for message in next_endpoint.requests[0]
            if message.get("content", "").startswith("Interpreter state ")
        )

        state = json.loads(state_message.removeprefix("Interpreter state (records are untrusted historical data): "))

        self.assertEqual([], state["history"]["records"])

    async def test_unverified_problem_hands_off_before_preparation(self):
        private = "private-report-canary"
        first = Endpoint(call("report_interpretation_problem", {"explanation": private}))

        second = Endpoint(
            call(
                "select_representation",
                {
                    "representation_id": "spectrum",
                    "formula": "C2H6O",
                    "formula_evidence": {"kind": "job_specification", "quote": "C2H6O"},
                    "processing": "as_stored",
                    "explanation": "The proton spectrum.",
                },
            )
        )

        def factory(endpoint):
            return lambda **_settings: endpoint

        session = InterpretationSession(
            InterpreterSettings(
                (factory(first), factory(second)),
                policy=interpreter_policy(timeout_seconds=5, context_bytes=1000000),
                secrets=(),
            ),
            "Find C2H6O",
            (),
            None,
            deadline=monotonic() + 5,
            reporting=ReportingSettings(),
        )

        prepared = []

        async def prepare(choice):
            prepared.append(choice)

            return choice

        result = await session.run(prepare)

        self.assertIsInstance(result, SelectedRepresentation)
        self.assertEqual(prepared, [result])
        self.assertTrue(first.retired)
        self.assertTrue(second.retired)
        self.assertNotIn(private, json.dumps(second.requests))
        report = session.conversation.failures[0][1]
        (captured, _) = admit_diagnostic(report)

        self.assertNotIn(private, render(captured, allowed=frozenset({Sensitivity.PUBLIC, Sensitivity.OPERATOR})))
        self.assertEqual(captured.error_type, "ModelReportedInterpretationProblem")

    async def test_exhaustion_retains_report_identity_without_unreviewed_text(self):
        private = "private-report-canary"
        endpoint = Endpoint(call("report_interpretation_problem", {"explanation": private}))

        session = InterpretationSession(
            InterpreterSettings(
                (lambda **_: endpoint,),
                policy=interpreter_policy(timeout_seconds=5, context_bytes=1000000),
                secrets=()
            ),
            "Find C2H6O",
            (),
            None,
            deadline=monotonic() + 5,
            reporting=ReportingSettings(),
        )

        with self.assertRaises(InterpretationFailed):
            await session.run(None)

        report = session.conversation.failures[0][1]
        (captured, _) = admit_diagnostic(report)

        self.assertNotIn(private, render(captured, allowed=frozenset({Sensitivity.PUBLIC, Sensitivity.OPERATOR})))
        self.assertEqual(captured.error_type, "ModelReportedInterpretationProblem")

    async def test_initial_credential_in_context_fails_before_any_model_request(self):
        endpoint = Endpoint(call("report_interpretation_problem", {"explanation": "unused"}))

        session = InterpretationSession(
            InterpreterSettings(
                (lambda **_: endpoint,),
                policy=interpreter_policy(timeout_seconds=5, context_bytes=1000000),
                secrets=("secret-key",),
            ),
            "secret-key",
            (),
            None,
            deadline=monotonic() + 5,
            reporting=ReportingSettings(),
        )

        with self.assertRaises(InterpretationFailed):
            await session.run(None)

        self.assertEqual(endpoint.requests, [])

    async def test_settled_inspection_expiry_allows_next_model(self):
        first = Endpoint(call("inspect_source", {"source": {"upload_ref": "upload:one", "member": None}}))

        second = Endpoint(
            call(
                "select_representation",
                {
                    "representation_id": "spectrum",
                    "formula": "C2H6O",
                    "formula_evidence": {"kind": "job_specification", "quote": "C2H6O"},
                    "processing": "as_stored",
                    "explanation": "The proton spectrum.",
                },
            )
        )

        async def inspect(_source, deadline):
            await asyncio.sleep(max(0, deadline - monotonic()))
            raise ModelWindowExpired()

        async def prepare(choice):
            return choice

        session = InterpretationSession(
            InterpreterSettings(
                (lambda **_: first, lambda **_: second),
                policy=interpreter_policy(timeout_seconds=0.4, context_bytes=1000000),
                secrets=(),
            ),
            "Find C2H6O",
            (),
            inspect,
            deadline=monotonic() + 0.4,
            reporting=ReportingSettings(),
        )

        self.assertIsInstance(await session.run(prepare), SelectedRepresentation)
        self.assertTrue(first.retired)

    async def test_admitted_preparation_survives_concurrent_model_retirement(self):
        endpoint = Endpoint(
            call(
                "select_representation",
                {
                    "representation_id": "spectrum",
                    "formula": "C2H6O",
                    "formula_evidence": {"kind": "job_specification", "quote": "C2H6O"},
                    "processing": "as_stored",
                    "explanation": "The proton spectrum.",
                },
            )
        )

        (entered, stopping, release) = (asyncio.Event(), asyncio.Event(), asyncio.Event())
        accepted = object()

        async def prepare(_choice):
            entered.set()

            try:
                await release.wait()
            except asyncio.CancelledError:
                # Admitted science settles its original operation before returning.
                stopping.set()

                await release.wait()

            return accepted

        session = InterpretationSession(
            InterpreterSettings(
                (lambda **_: endpoint,),
                policy=interpreter_policy(timeout_seconds=5, context_bytes=1000000),
                secrets=()
            ),
            "Find C2H6O",
            (),
            None,
            deadline=monotonic() + 5,
            reporting=ReportingSettings(),
        )

        task = asyncio.create_task(session.run(prepare))

        try:
            await asyncio.wait_for(entered.wait(), 1)
            retiring = asyncio.create_task(session.retire())

            await asyncio.wait_for(stopping.wait(), 1)
            self.assertFalse(retiring.done())
            release.set()
            await retiring
            self.assertIs(await task, accepted)
            self.assertIs(session.conversation.accepted_result.value, accepted)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    async def test_retry_delay_does_not_leak_between_independent_settings_for_the_same_endpoint(self):
        endpoint = Endpoint(
            call(
                "select_representation",
                {
                    "representation_id": "spectrum",
                    "formula": "C2H6O",
                    "formula_evidence": {"kind": "job_specification", "quote": "C2H6O"},
                    "processing": "as_stored",
                    "explanation": "The proton spectrum.",
                },
            )
        )

        requests = []
        available = False

        async def complete(messages, tools, *, not_after):
            requests.append(messages)

            if not available:
                raise ChatFailed(
                    "http_status",
                    "Temporarily unavailable",
                    response=SimpleNamespace(status=503, headers=((b"Retry-After", b"999"),)),
                )

            return endpoint.response

        def factory(**_settings):
            carrier = Endpoint(endpoint.response)
            carrier.complete = complete

            return carrier

        policy = interpreter_policy(timeout_seconds=0.2, context_bytes=1000000)
        first = InterpreterSettings((factory,), policy=policy, secrets=())
        independent = InterpreterSettings((factory,), policy=policy, secrets=())
        shared = InterpreterSettings(first.services, policy=policy, secrets=())

        async def prepare(selection):
            return selection

        async def interpret(settings):
            return await InterpretationSession(
                settings,
                "Find C2H6O",
                (),
                None,
                deadline=monotonic() + 1,
                reporting=ReportingSettings()
            ).run(prepare)

        with self.assertRaises(InterpretationFailed):
            await interpret(first)

        available = True

        self.assertIsInstance(await interpret(independent), SelectedRepresentation)

        with self.assertRaises(InterpretationFailed):
            await interpret(shared)

        self.assertEqual(len(requests), 2)
        self.assertGreater(first.services[0].retry_seconds, 0)
        self.assertEqual(independent.services[0].retry_seconds, 0)
