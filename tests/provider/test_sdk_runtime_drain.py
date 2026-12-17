"""SECS selects durable modeled outcomes and holds uncertain science without a terminal report."""

import asyncio
import base64
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
from provider_core.analysis import AnalysisOutcomeUnresolved
from provider_core.api import ProviderAPI
from provider_core.api_config import api_settings_with_material
from provider_core.attempt_record import RecoveryScope, StartPending, TerminalOperation
from provider_core.adapters.nmr.v1.attempt_request import start_body
from provider_core.adapters.nmr.v1.signing import SigningIdentity
from provider_core.controller import AttemptController, ControllerFailed, LiveStartPolicy
from provider_core.conversation import ConversationRetirementFailed
from provider_core.delivery_client import DeliveryEndpoint
from provider_core.delivery_store import DeliveryQueue, QueueLimits
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.hosting import StartDeadlineExpired
from provider_core.ownership import AttemptClaims, LiveAttemptLimits
from provider_core.shared_delivery_client import SharedDeliveryClient
from provider_core.shared_delivery_ipc import SharedDeliveryInbox, SharedDeliverySocket
from provider_core.transport import HttpResponse
from provider_core.validation.upstream.nmr.v1.job_input import FeedInputFacts, VerifiedJobInput
from nmr_diagnostics import sensitivity, Sensitivity, snapshot
from nmr_input.errors import InputReadError
from nmr_input.refs import SourceRef
from secs_inference.provider.analysis import ANALYSIS_KIND_REF
from secs_inference.provider.outcomes import FailureCode
from secs_inference.provider.input_rejection import PreparationRejection
from secs_inference.provider.worker_model import PreparationResult
from test_async_interpretation import call, choice
import test_sdk_session as fixtures

(ORIGIN, PROVIDER) = ("https://api.test", "provider:secs-test")
ATTEMPT = "execution_attempt:sha256:" + "b" * 64
PAYLOAD = b"Find C2H6O"

FACTS = FeedInputFacts(
    "job:chosen",
    "nmr.job.specification.text.v1",
    "sha256:" + sha256(PAYLOAD).hexdigest(),
    len(PAYLOAD)
)


class LifecycleTransport:
    """Authored API replies; actual SDK signing and wire admission remain active."""

    (exchange_seconds, retirement_seconds) = (1, 1)
    (retirement_confirmed, pending_owner, last_failure) = (True, None, None)

    def __init__(self, *, fail_observations=0, fail_conditions=0, facts=FACTS, attempt=ATTEMPT):
        self.fail_observations = fail_observations
        self.fail_conditions = fail_conditions
        self.observation_requests = []
        self.condition_requests = []

        (self.facts, self.attempt) = (facts, attempt)

    @staticmethod
    def unavailable():
        body = (
            json
            .dumps(
                {
                    "type": "urn:nmr-api:problem:service-unavailable",
                    "title": "Unavailable",
                    "status": 503,
                    "instance": "urn:nmr-api:request:fixture",
                    "request_id": "request:fixture",
                    "code": "service_unavailable",
                    "detail": "Retry the request",
                }
            )
            .encode()
        )

        return HttpResponse(
            503,
            (
                (b"content-type", b"application/problem+json"),
                (b"cache-control", b"no-store"),
                (b"nmr-api-topology", b"dev-local"),
                (b"x-request-id", b"request:fixture"),
            ),
            body,
        )

    async def retire(self, *, owner=None):
        pass

    async def exchange(self, request, *, maximum_bytes, owner=None):
        path = request.url.path

        if path.endswith("/start"):
            document = {
                "schema_id": "nmr.provider.execution_attempt_start_response.v1",
                "execution_attempt_ref": self.attempt,
                "job_ref": self.facts.job_ref,
                "analysis_kind_ref": ANALYSIS_KIND_REF,
                "provider_ref": PROVIDER,
                "state": "in_progress",
                "started_at": "2026-10-29T00:00:00Z",
                "replayed": False,
            }
        elif path.endswith("/progress"):
            command = json.loads(request.content)

            if command["condition_code"] is not None:
                self.condition_requests.append(request)

                if self.fail_conditions:
                    self.fail_conditions -= 1

                    return self.unavailable()

            document = {
                "schema_id": "nmr.provider.execution_attempt_progress_response.v1",
                "execution_attempt_ref": self.attempt,
                "phase": command["phase"],
                "condition_code": command["condition_code"],
                "updated_at": "2026-10-29T00:00:00Z",
            }
        elif (request.method == "GET") and path.endswith(self.attempt):
            self.observation_requests.append(request)

            if self.fail_observations:
                self.fail_observations -= 1

                return self.unavailable()

            document = {
                "schema_id": "nmr.provider.execution_attempt_read_response.v1",
                "execution_attempt_ref": self.attempt,
                "job_ref": self.facts.job_ref,
                "state": "in_progress",
                "job_state": "closed",
            }
        else:
            raise AssertionError(f"Unexpected API effect: {request.method} {path}")

        body = json.dumps(document).encode()

        if len(body) > maximum_bytes:
            raise AssertionError("Fixture response exceeds the production route ceiling")

        return HttpResponse(
            200,
            (
                (b"content-type", b"application/json"),
                (b"cache-control", b"no-store"),
                (b"nmr-api-topology", b"dev-local"),
            ),
            body,
        )


class SdkRuntimeDrainTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

        (self.root / "ipc").mkdir(mode=0o700)
        (self.root / "queue").mkdir(mode=0o700)
        self.endpoint = DeliveryEndpoint(ORIGIN, PROVIDER, self.root / "ipc/delivery.sock")
        self.limits = QueueLimits(2, 4194304, 2, 4194304)
        self.queue = DeliveryQueue(self.root / "queue", limits=self.limits)

        self.addCleanup(self.queue.close)

        self.inbox = SharedDeliveryInbox(
            self.queue,
            SharedDeliverySocket(self.endpoint.socket_path, None),
            request_seconds=1,
            on_accepted=lambda _outcome: None,
            on_failure=lambda *_args: None,
        )

        await self.inbox.start()
        self.addAsyncCleanup(self.inbox.close)
        self.key = Ed25519PrivateKey.generate()

        credential = (
            json
            .dumps(
                {
                    "schema_id": "nmr.provider.private_signing_credential.v1",
                    "profile": "dev-local",
                    "principal_ref": PROVIDER,
                    "credential_ref": "credential:test",
                    "algorithm": "ed25519",
                    "public_key_spki_der_b64": base64
                    .b64encode(
                        self.key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
                    )
                    .decode(),
                    "private_key_pkcs8_pem": self.key
                    .private_bytes(
                        Encoding.PEM,
                        PrivateFormat.PKCS8,
                        NoEncryption()
                    )
                    .decode(),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            .encode()
            + b"\n"
        )

        (_, _, publication) = api_settings_with_material(
            {
                "origin": ORIGIN,
                "profile": "dev-local",
                "topology": "dev-local",
                "provider_ref": PROVIDER,
                "credential_file": "/fixture/credential",
                "exchange_seconds": 1,
                "retirement_seconds": 1,
            },
            lambda *_args, **_kwargs: credential,
        )

        self.delivery = SharedDeliveryClient(self.endpoint, publication, exchange_seconds=1, retirement_seconds=1)

        self.addAsyncCleanup(self.delivery.retire)
        self.claims = AttemptClaims.live(limits=LiveAttemptLimits(1, 131072, 2097152))
        self.scope = RecoveryScope(ORIGIN, PROVIDER, "secs", "consumer-outcomes")

    def controller(self, science, *, facts=FACTS, attempt=ATTEMPT):
        api = ProviderAPI(
            SigningIdentity(ORIGIN, "credential:test", self.key),
            LifecycleTransport(facts=facts, attempt=attempt),
            expected_topology="dev-local",
        )

        self.addAsyncCleanup(api.retire)

        return AttemptController.live(
            api,
            self.claims,
            science,
            scope=self.scope,
            stopping=asyncio.Event(),
            admission_stopping=asyncio.Event(),
            start_policy=LiveStartPolicy(0.001, lambda *_args: None, lambda *_args: None),
            preverified_input=VerifiedJobInput(facts, PAYLOAD),
            delivery=self.delivery,
            on_delivery_retry=lambda *_args: None,
            delivery_retry_initial_seconds=0.01,
            delivery_retry_max_seconds=0.01,
            allowed_job_states=frozenset({"open", "closed"}),
            poll_seconds=0.01,
            task_settle_seconds=1,
        )

    def pending(self, facts):
        return StartPending(self.scope, ANALYSIS_KIND_REF, facts, start_body(facts.job_ref, "request-" + facts.job_ref))

    async def test_settled_failure_is_durable_before_next_job_succeeds(self):
        original = StartDeadlineExpired("Scientific work did not start within its fixed window")
        (first, calls, *_) = fixtures.SdkSessionTests.make_session(self, original)
        calls.last_call_start_deadline_expired = True
        failed = self.controller(first)

        await failed.run(self.pending(FACTS))
        self.assertTrue(failed.shutdown_ready)
        self.assertEqual(self.claims.live_owners(), ())
        self.assertEqual(self.queue.status(ORIGIN, PROVIDER, ATTEMPT)["operation"], TerminalOperation.FAIL.value)
        row = self.queue.next_pending(ORIGIN, PROVIDER)
        document = json.loads(row.body)
        graph = document['failure_diagnostic']

        self.assertEqual(graph['schema_id'], 'nmr.failure_diagnostic.v1')
        root_failure = graph['nodes'][graph['root']]

        self.assertEqual(root_failure['error_type'], 'StartDeadlineExpired')
        self.assertIn(root_failure['occurrence'], document['failure_message'])
        self.assertNotIn('/unused-unit-source', row.body.decode())

        second_facts = FeedInputFacts(
            'job:second',
            FACTS.input_schema_id,
            FACTS.input_fingerprint,
            FACTS.input_byte_length
        )

        second_attempt = 'execution_attempt:sha256:' + 'c' * 64
        (second, *_) = fixtures.SdkSessionTests.make_session(self, PreparationResult(None), fixtures.report(), job_ref=second_facts.job_ref)
        completed = self.controller(second, facts=second_facts, attempt=second_attempt)

        await completed.run(self.pending(second_facts))
        self.assertTrue(completed.shutdown_ready)
        self.assertEqual(self.claims.live_owners(), ())
        await self.delivery.retire()
        await self.inbox.close()
        self.queue.close()
        reopened = DeliveryQueue(self.root / 'queue', limits=self.limits)

        try:
            items = {row['execution_attempt_ref']: row for row in reopened.inventory(ORIGIN, PROVIDER)}

            self.assertEqual(
                {
                    key: value['operation']
                    for (key, value) in items.items()
                },
                {ATTEMPT: TerminalOperation.FAIL.value, second_attempt: TerminalOperation.COMPLETE.value},
            )
        finally:
            reopened.close()

    async def test_interpretation_failure_is_durable_before_next_job_succeeds(self):
        (first, calls, *_) = fixtures.SdkSessionTests.make_session(
            self,
            turns=[
                [
                    call(
                        "report_interpretation_problem",
                        {"explanation": "No supported source selection was established."},
                        "report",
                    )
                ]
            ],
        )

        await self._failure_then_next_job_succeeds(first)
        self.assertEqual(calls.invocations, [])

    async def test_current_source_facts_are_durable_before_next_job_succeeds(self):
        with sensitivity(Sensitivity.INPUT, independent=True):
            selected_points = 128
            diagnostic = snapshot(InputReadError(t"Cannot prepare the selected spectrum: {selected_points=}."))
        rejected = PreparationResult(PreparationRejection((SourceRef("upload:chosen"),), diagnostic))
        explanation = "No executable selection remains."
        (first, calls, *_) = fixtures.SdkSessionTests.make_session(
            self, rejected,
            turns=[[choice("invalid")], [call("report_interpretation_problem", {"explanation": explanation}, "report")]],
            reporting=ReportingSettings.from_config({
                "logging": {"level": "INFO"}, "diagnostics": {"job": ["public", "input", "external"]},
            }),
        )
        document = await self._failure_then_next_job_succeeds(first)
        self.assertIn("selected_points=128", document["failure_message"])
        self.assertEqual(1, document["failure_message"].count(explanation))
        self.assertNotIn(explanation, json.dumps(document["failure_diagnostic"]))
        self.assertIn(diagnostic.occurrence, json.dumps(document["failure_diagnostic"]))
        self.assertEqual(len(calls.invocations), 1)

    async def _failure_then_next_job_succeeds(self, first):
        failed = self.controller(first)

        await failed.run(self.pending(FACTS))
        self.assertTrue(failed.shutdown_ready)
        self.assertEqual(self.claims.live_owners(), ())

        return await self._next_job_succeeds_after_interpretation_failure()

    async def test_source_retirement_retry_preserves_durable_failure_without_replaying_interpretation(self) -> None:
        with sensitivity(Sensitivity.INPUT, independent=True):
            selected_points = 128
            diagnostic = snapshot(InputReadError(t"Cannot prepare the selected spectrum: {selected_points=}."))

        rejected = PreparationResult(PreparationRejection((SourceRef("upload:chosen"),), diagnostic))
        (first, calls, sources, carrier, events) = fixtures.SdkSessionTests.make_session(
            self, rejected,
            turns=[[choice("invalid")], [call("report_interpretation_problem", {"explanation": "No executable selection remains."}, "report")]],
        )
        sources.retirement_failure = OSError("The original source owner has not retired")
        controller = self.controller(first)

        try:
            with self.assertRaises(ControllerFailed):
                await controller.run(self.pending(FACTS))

            self.assertFalse(controller.shutdown_ready)
            self.assertIn(controller, self.claims.live_owners())
            self.assertNotIn("sources-retired", events)
            self.assertEqual(1, len(calls.invocations))
            self.assertEqual(2, len(carrier.requests))
            retained_body = self.queue.next_pending(ORIGIN, PROVIDER).body

            self.assertIn("selected_points=128", json.loads(retained_body)["failure_message"])
            self.assertEqual(1, len(self.queue.inventory(ORIGIN, PROVIDER)))
        finally:
            sources.retirement_failure = None
            await controller.settle_for_shutdown()

        self.assertTrue(controller.shutdown_ready)
        self.assertEqual((), self.claims.live_owners())
        self.assertEqual(retained_body, self.queue.next_pending(ORIGIN, PROVIDER).body)
        self.assertEqual(1, len(calls.invocations))
        self.assertEqual(2, len(carrier.requests))
        self.assertEqual(1, events.count("sources-retired"))
        await self._next_job_succeeds_after_interpretation_failure()

    async def _next_job_succeeds_after_interpretation_failure(self):
        self.assertEqual(self.queue.status(ORIGIN, PROVIDER, ATTEMPT)["operation"], TerminalOperation.FAIL.value)
        row = self.queue.next_pending(ORIGIN, PROVIDER)
        document = json.loads(row.body)

        self.assertEqual(document["failure_code"], FailureCode.INTERPRETATION_FAILED.value)
        graph = document["failure_diagnostic"]
        root = graph["nodes"][graph["root"]]

        self.assertEqual(root["error_type"], "InterpretationFailed")
        self.assertIn(root["occurrence"], document["failure_message"])

        second_facts = FeedInputFacts(
            "job:second",
            FACTS.input_schema_id,
            FACTS.input_fingerprint,
            FACTS.input_byte_length,
        )

        second_attempt = "execution_attempt:sha256:" + "c" * 64
        (second, *_) = fixtures.SdkSessionTests.make_session(self, PreparationResult(None), fixtures.report(), job_ref=second_facts.job_ref)
        completed = self.controller(second, facts=second_facts, attempt=second_attempt)

        await completed.run(self.pending(second_facts))
        self.assertTrue(completed.shutdown_ready)
        self.assertEqual(self.claims.live_owners(), ())
        await self.delivery.retire()
        await self.inbox.close()
        self.queue.close()
        reopened = DeliveryQueue(self.root / "queue", limits=self.limits)

        try:
            items = {item["execution_attempt_ref"]: item["operation"] for item in reopened.inventory(ORIGIN, PROVIDER)}

            self.assertEqual(
                items,
                {
                    ATTEMPT: TerminalOperation.FAIL.value,
                    second_attempt: TerminalOperation.COMPLETE.value,
                },
            )
        finally:
            reopened.close()

        return document

    async def test_interpreter_cleanup_failure_holds_claim_until_original_owner_settles(self):
        (science, calls, _, carrier, _) = fixtures.SdkSessionTests.make_session(
            self,
            turns=[
                [
                    call(
                        "report_interpretation_problem",
                        {"explanation": "No supported source selection was established."},
                        "report",
                    )
                ]
            ],
        )

        cleanup = OSError("Original interpreter cleanup failure")
        carrier.retirement_confirmed = False
        retire = AsyncMock(side_effect=cleanup)
        carrier.retire = retire
        controller = self.controller(science)

        try:
            with self.assertRaises(ControllerFailed) as caught:
                await controller.run(self.pending(FACTS))

            retained = caught.exception.cause.cause

            self.assertIsInstance(retained, BaseExceptionGroup)

            self.assertTrue(
                any(
                    (original is cleanup)
                    for member in retained.exceptions
                    if isinstance(member, ConversationRetirementFailed)
                    for (_, original) in member.failures
                )
            )

            self.assertGreater(retire.await_count, 0)
            self.assertEqual(calls.invocations, [])
            self.assertEqual(len(carrier.requests), 1)
            self.assertFalse(controller.shutdown_ready)
            self.assertIn(controller, self.claims.live_owners())
            self.assertIsNone(self.queue.next_pending(ORIGIN, PROVIDER))
        finally:

            async def recover_carrier():
                carrier.retirement_confirmed = True

            retire.side_effect = recover_carrier

            with self.assertRaises(ControllerFailed) as held:
                await controller.settle()
            self.assertIs(held.exception, caught.exception)

        self.assertTrue(controller.work_settled)
        self.assertTrue(carrier.retirement_confirmed)
        self.assertIn(controller, self.claims.live_owners())
        self.assertEqual(calls.invocations, [])
        self.assertEqual(len(carrier.requests), 1)
        self.assertIsNone(self.queue.next_pending(ORIGIN, PROVIDER))

    async def test_malformed_scientific_result_keeps_claim_without_terminal_handoff(self):
        (science, *_) = fixtures.SdkSessionTests.make_session(self, PreparationResult(None), {'outcome': 'unexpected'})
        controller = self.controller(science)
        pending = self.pending(FACTS)

        with self.assertRaises(ControllerFailed) as caught:
            await controller.run(pending)

        self.assertIs(type(caught.exception.cause.cause), AnalysisOutcomeUnresolved)
        self.assertIs(controller.require_held_failure(pending, caught.exception), caught.exception)
        self.assertIn(controller, self.claims.live_owners())
        self.assertIsNone(self.queue.next_pending(ORIGIN, PROVIDER))
