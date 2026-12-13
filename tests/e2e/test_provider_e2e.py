"""Real checkpoint science crosses shared native, HTTPS and durable IPC owners.

The local HTTPS sequence refuses one Job, explicitly reads its history, durably
accepts the failure, then completes a separate Job with the eight-molecule
demonstration index. It does not establish full-index quality or live behavior.
"""

from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.uploads import UploadRecovery

from provider_core.interpreter_settings import InterpreterSettings
from tests.interpreter_policy import interpreter_policy

import asyncio
from base64 import b64encode, b64decode
from collections.abc import Callable
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import socket
import ssl
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
from provider_core.api import ProviderAPI
from provider_core.api_config import api_settings_with_material
from provider_core.chat import ChatEndpoint, ChatEndpointSpec
from provider_core.analysis_calls import AnalysisCalls
from provider_core.execution_setup import ExecutionSettings
from provider_core.job_service import HostFailurePolicy, JobOffering, JobService, JobServicePolicy
from provider_core.runner_session import RunnerSession
from provider_core.validation.upstream.nmr.v1.hello import AnalysisOffering
from provider_core.validation.upstream.nmr.v1.attempt_request import read_fail_body
from provider_core.delivery_client import DeliveryEndpoint
from provider_core.shared_delivery_client import SharedDeliveryClient
from provider_core.shared_delivery_ipc import SharedDeliveryInbox, SharedDeliverySocket
from provider_core.delivery_store import DeliveryQueue, QueueLimits
from provider_core.ownership import LiveAttemptLimits
from provider_core.adapters.nmr.v1.signing import SigningIdentity
from provider_core.transport import HttpTransport
from secs_inference.provider.analysis import ANALYSIS_KIND_REF
from secs_inference.provider.session import SecsSession
from secs_inference.provider.sources import AttemptSources
from secs_inference.provider.worker_model import MockIndexContribution, construct_mock_index
from secs_inference.provider.mock_runner import MockRunner, construct as construct_mock_runner
from secs_inference.provider.mock_runner_session import MockRunnerSession
from tls_fixture import _write_test_certificates

UPLOAD = "upload:sha256:" + "a" * 64
DISTRACTOR = "upload:sha256:" + "0" * 64
ATTEMPT = "execution_attempt:sha256:" + "b" * 64
REFUSAL_JOB = "job:refusal"
REFUSAL_ATTEMPT = "execution_attempt:sha256:" + "c" * 64
TEXT = b"Use the proton spectrum and formula C7H8ClN. The archive has several experiments."
REFUSAL_TEXT = b"Please interpret the supplied record."
MODEL_REPORT = "The record is ambiguous because the supplied explanation is incomplete."


class ProviderEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_refusal_history_handoff_then_next_real_search_after_lost_ack(self) -> None:
        raw = Path("/fixtures/jcamp/4-chlorobenzylamine/4-chlorobenzylamine.jdx").read_bytes()
        archive = BytesIO()

        with ZipFile(archive, "w") as output:
            output.writestr("experiment1/carbon.jdx", raw.replace(b"^1H", b"^13C"))
            output.writestr("experiment2/proton.jdx", raw)

        wire = WireScenario(archive.getvalue(), refusal_then_search=True)

        with TemporaryDirectory() as temporary:
            root = Path(temporary)

            _write_test_certificates(root)
            server = ThreadingHTTPServer(("127.0.0.1", 0), wire.handler())
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)

            context.load_cert_chain(root / "server.pem", root / "server-key.pem")
            server.socket = context.wrap_socket(server.socket, server_side=True)
            wire.origin = f"https://localhost:{server.server_port}"
            thread = Thread(target=server.serve_forever, daemon=True)

            thread.start()
            apis = []
            inbox = queue = None

            try:
                trust = ssl.create_default_context(cafile=str(root / "ca.pem"))

                def transport():
                    return HttpTransport(trust=trust, exchange_seconds=10, retirement_seconds=2)

                key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
                identity = SigningIdentity(wire.origin, "credential:test", key)

                credential = (
                    json
                    .dumps(
                        {
                            "schema_id": "nmr.provider.private_signing_credential.v1",
                            "profile": "dev-local",
                            "principal_ref": "provider:test",
                            "credential_ref": "credential:test",
                            "algorithm": "ed25519",
                            "public_key_spki_der_b64": b64encode(
                                key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
                            ).decode(),
                            "private_key_pkcs8_pem": key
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

                ca_bytes = (root / "ca.pem").read_bytes()

                api_fields = {
                    "origin": wire.origin,
                    "profile": "dev-local",
                    "topology": "dev-local",
                    "provider_ref": "provider:test",
                    "credential_file": "/credential",
                    "ca_file": "/ca",
                    "exchange_seconds": 10,
                    "retirement_seconds": 2,
                }

                (_, _, publication) = api_settings_with_material(
                    api_fields,
                    lambda path, **_options: {"/credential": credential, "/ca": ca_bytes}[path]
                )

                apis = []

                def new_api():
                    api = ProviderAPI(identity, transport(), expected_topology="dev-local")

                    apis.append(api)

                    return api

                (stop, science_stop) = (asyncio.Event(), asyncio.Event())
                (ipc, storage) = (root / "ipc", root / "queue")

                ipc.mkdir(mode=0o700)
                storage.mkdir(mode=0o700)
                endpoint = DeliveryEndpoint(wire.origin, "provider:test", ipc / "delivery.sock")
                limits = QueueLimits(2, 2097152, 2, 2097152)
                queue = DeliveryQueue(storage, limits=limits)

                accepted = []
                accepted_attempts = set()

                def on_accepted(outcome):
                    if outcome.execution_attempt_ref not in accepted_attempts:
                        accepted_attempts.add(outcome.execution_attempt_ref)
                        accepted.append(outcome)
                        wire.handed_off_jobs.add(outcome.job_ref)

                    if len(accepted) == 2:
                        stop.set()

                inbox = SharedDeliveryInbox(
                    queue,
                    SharedDeliverySocket(endpoint.socket_path, None),
                    request_seconds=2,
                    on_accepted=on_accepted,
                    on_failure=lambda *_args: None,
                )

                await inbox.start()
                acknowledgements = []
                respond = inbox._respond

                async def lose_first_ack(connection, writer, status, document):
                    acknowledgements.append(document)

                    if len(acknowledgements) == 1:
                        writer.close()

                        return

                    await respond(connection, writer, status, document)

                spec = ChatEndpointSpec(
                    configuration_id="e2e",
                    model="scripted-choice",
                    url=wire.origin + "/chat",
                    api_key="model-key",
                    reasoning_effort=None,
                )

                def factory(*, exchange_seconds, connect_seconds, reporting=None):
                    return ChatEndpoint(spec, transport=transport(), request_bytes=2097152, response_bytes=262144)

                history_spec = ChatEndpointSpec(
                    configuration_id="e2e-history",
                    model="scripted-history",
                    url=wire.origin + "/chat",
                    api_key="model-key",
                    reasoning_effort=None,
                )

                def history_factory(*, exchange_seconds, connect_seconds, reporting=None):
                    return ChatEndpoint(
                        history_spec,
                        transport=transport(),
                        request_bytes=2097152,
                        response_bytes=262144,
                    )

                interpreter = InterpreterSettings(
                    (factory, history_factory),
                    policy=interpreter_policy(timeout_seconds=60, context_bytes=1000000),
                    secrets=("model-key",),
                )

                reporting_configuration = ReportingSettings().as_config()

                reporting_configuration["diagnostics"]["job"].append("external")
                reporting = ReportingSettings.from_config(reporting_configuration)

                with patch.object(inbox, "_respond", side_effect=lose_first_ack):
                    native_invocations_by_job = []

                    service = await run_fixture_service(
                        new_api=new_api,
                        transport=transport,
                        publication=publication,
                        endpoint=endpoint,
                        stop=stop,
                        science_stop=science_stop,
                        interpreter=interpreter,
                        native_invocations_by_job=native_invocations_by_job,
                        load_reporting=lambda: reporting,
                    )

                self.assertTrue(service.shutdown_ready)
                self.assertFalse(service.claims.live_owners())
                self.assertEqual(wire.starts, 2)
                self.assertEqual(wire.turns, 6)
                self.assertEqual(wire.history_reads, 1)
                self.assertEqual(wire.history_exposures, 1)
                self.assertEqual(2, len(accepted))
                self.assertEqual([REFUSAL_JOB, "job:test"], [outcome.job_ref for outcome in accepted])

                self.assertEqual(
                    [[], ["inspect_input", "prepare_input", "prepare_input", "execute_prepared"]],
                    native_invocations_by_job,
                )

                self.assertEqual(wire.downloads, 1)
                self.assertEqual(wire.capabilities, 1)
                self.assertGreaterEqual(wire.hellos, 1)

                self.assertTrue(
                    any(
                        ("MOCK INDEX" in item["description"])
                        for offering in wire.hello_documents
                        for item in offering["analysis_offerings"]
                    )
                )

                self.assertEqual(len(acknowledgements), 3)
                self.assertEqual(acknowledgements[0], acknowledgements[1])
                self.assertEqual(accepted[0].body_sha256, acknowledgements[1]["body_sha256"])
                self.assertEqual(accepted[1].body_sha256, acknowledgements[2]["body_sha256"])
                inventory = queue.inventory(wire.origin, "provider:test")

                self.assertEqual(
                    [(REFUSAL_JOB, "fail"), ("job:test", "complete")],
                    [
                        (row["job_ref"], row["operation"])
                        for row in inventory
                    ],
                )

                inventory_by_job = {row["job_ref"]: row for row in inventory}

                self.assertEqual(accepted[0].body_sha256, inventory_by_job[REFUSAL_JOB]["body_sha256"])
                self.assertEqual(accepted[1].body_sha256, inventory_by_job["job:test"]["body_sha256"])
                handoff = queue.next_pending_handoff(wire.origin, "provider:test")

                self.assertEqual(handoff.publication.credential_bytes, credential)
                self.assertEqual(handoff.publication.ca_bytes, ca_bytes)

                (failure_code, failure_message, failure_diagnostic) = read_fail_body(
                    accepted[0].body,
                    execution_attempt_ref=accepted[0].execution_attempt_ref,
                )

                self.assertEqual("interpretation_failed", failure_code)
                self.assertIn(MODEL_REPORT, failure_message)
                self.assertIsNotNone(failure_diagnostic)

                self.assertTrue(
                    any(
                        (node["error_type"] == "ModelReportedInterpretationProblem")
                        for node in failure_diagnostic["nodes"]
                    )
                )

                self.assertNotIn(MODEL_REPORT, json.dumps(failure_diagnostic))

                report = json.loads(b64decode(json.loads(accepted[1].body)["canonical_result_base64"]))

                self.assertEqual(report["outcome"], "analysed")
                self.assertIn("mock_index", report)
                self.assertEqual(len(report["input_choices"]), 2)
                self.assertIn("diagnostic_ref", report["input_choices"][0]["reading_error"])
                self.assertIn("proton", report["input_choices"][-1]["explanation"])

                self.assertEqual(
                    report["analysis"]["preparation"]["sources"],
                    [{"upload_ref": UPLOAD, "member": "experiment2/proton.jdx"}],
                )

                self.assertEqual(
                    report["acquired_uploads"][UPLOAD]["content_hash"],
                    "sha256:" + sha256(wire.archive).hexdigest()
                )

                self.assertTrue(report["analysis"]["candidates"])
                retrieval = report["analysis"]["retrieval"]

                self.assertEqual(retrieval["index_size"], 8)
                self.assertEqual(retrieval["neighbours_returned"], 8)
                self.assertGreater(retrieval["starting_candidates"], 0)
                self.assertEqual(retrieval["starting_candidates"], retrieval["formula_matches"])
                self.assertEqual(report["analysis"]["search"]["generations"], 1)
                self.assertNotIn(REFUSAL_TEXT.decode(), wire.last_search_prompt)
                self.assertNotIn(MODEL_REPORT, wire.last_search_prompt)
                self.assertNotIn(b"model-key", accepted[0].body + accepted[1].body)
                self.assertNotIn(b"store-bearer", accepted[0].body + accepted[1].body)
                self.assertTrue(wire.provider_signed and all(wire.provider_signed))
            except BaseException as failure:
                from provider_core.diagnostics import failure_evidence

                print(json.dumps(failure_evidence(failure, secrets=("model-key", "store-bearer"))), flush=True)
                raise
            finally:
                failures = []
                asynchronous = tuple(api.retire for api in apis)

                if inbox is not None:
                    asynchronous += (inbox.close,)

                for operation in asynchronous:
                    try:
                        await operation()
                    except BaseException as failure:
                        failures.append(failure)

                synchronous = (() if queue is None else (queue.close,)) + (
                    server.shutdown,
                    server.server_close,
                    thread.join,
                )

                for operation in synchronous:
                    try:
                        operation()
                    except BaseException as failure:
                        failures.append(failure)

                if failures:
                    raise BaseExceptionGroup("Scientific fixture cleanup failed", failures)

            reopened = DeliveryQueue(storage, limits=limits)

            try:
                self.assertEqual(reopened.next_pending(wire.origin, "provider:test").body, accepted[0].body)
                self.assertEqual(2, len(reopened.inventory(wire.origin, "provider:test")))
                reopened_handoff = reopened.next_pending_handoff(wire.origin, "provider:test")

                self.assertEqual(reopened_handoff.publication.credential_bytes, credential)
                self.assertEqual(reopened_handoff.publication.ca_bytes, ca_bytes)
            finally:
                reopened.close()


async def run_fixture_service(
    *,
    new_api,
    transport,
    publication,
    endpoint,
    stop,
    science_stop,
    interpreter=None,
    native_invocations_by_job=None,
    mock_runner=False,
    load_reporting: Callable[[], ReportingSettings] = ReportingSettings,
) -> JobService:
    """Use the actual shared service and native host for the two SECS offerings."""

    settings = ExecutionSettings(
        {
            "backend": "process",
            "host": {
                "input_bytes": 2097152,
                "result_bytes": 2097152,
                "state_values": 1,
                "progress_records": 1,
                "initialization_seconds": 120,
                "retirement_seconds": 2,
            },
            "operation_policy": {
                "queue_stop_request_seconds": 120,
                "execution_stop_request_seconds": 120,
                "cleanup_overdue_flag_seconds": 2,
                "reject_encoded_input_over_bytes": 2097152,
                "reject_encoded_result_over_bytes": 2097152,
            },
            "resource_requirement": [],
        }
    )

    native = RunnerSession.from_config(
        {
            "socket": "/run/secs/worker/worker.sock",
            "lease_file": "/run/secs/worker/.owner-session.lock",
            "role": "secs",
            "startup_seconds": 120,
            "retirement_seconds": 10,
        }
    )

    async with settings.open_contribution(
        contribution_type=MockRunner if mock_runner else MockIndexContribution,
        constructor=construct_mock_runner if mock_runner else construct_mock_index,
        startup={},
        process_session=native,
    ) as (host, contribution):

        def new_calls(*, reporting):
            calls = AnalysisCalls(
                host=host,
                contribution=contribution,
                operation_policy=settings.operation_policy,
                reporting=reporting
            )

            if native_invocations_by_job is None:
                return calls

            methods = []
            invoke = calls.invoke

            async def track_invoke(*args, **kwargs):
                methods.append(kwargs["method"].__name__)

                return await invoke(*args, **kwargs)

            calls.invoke = track_invoke

            native_invocations_by_job.append(methods)

            return calls

        def new_sources(job_ref):
            return AttemptSources(
                job_ref=job_ref,
                api=new_api(),
                store=transport(),
                store_origin=endpoint.api_origin,
                max_upload_bytes=1048576,
                max_total_bytes=2097152,
                retirement_seconds=host.reader_retirement_seconds + 4 + host.session.retirement_seconds,
                requests=1024,
                recovery=UploadRecovery(
                    maximum_attempts=3, initial_seconds=1, maximum_seconds=300,
                    stopping=science_stop, on_retry=lambda *_: None,
                ),
            )

        def new_session():
            if mock_runner:
                return MockRunnerSession(new_calls=new_calls, work_seconds=120, load_reporting=load_reporting)

            return SecsSession(
                new_calls=new_calls,
                new_sources=new_sources,
                interpreter_settings=interpreter,
                work_seconds=120,
                interpretation_seconds=60,
                mock_index=True,
                load_reporting=load_reporting,
            )

        def no_hello_retry(_api):
            def refuse(cause):
                raise cause

            return refuse

        announcement = AnalysisOffering(
            ANALYSIS_KIND_REF,
            'MOCK RUNNER: no model.' if mock_runner else 'MOCK INDEX: eight molecules, not a full search.',
        )

        service = JobService(
            provider_ref='provider:test',
            offerings=(JobOffering(announcement, host, 'secs', 'scientific-e2e', new_session),),
            host_failure_policy=HostFailurePolicy.STOP,
            limits=LiveAttemptLimits(1, 131072, 2097152),
            maximum_preparations=1,
            display_name='SECS test',
            description='Local workflow proof',
            policy=JobServicePolicy(0.01, 3600, 0.1, 0.01, 10),
            new_api=new_api,
            new_delivery=lambda: SharedDeliveryClient(endpoint, publication, exchange_seconds=2, retirement_seconds=2),
            stopping=stop,
            execution_stopping=science_stop,
            allowed_job_states=frozenset({'open', 'closed'}),
            delivery_retry_initial_seconds=0.01,
            delivery_retry_max_seconds=0.1,
            observation_recovery=None,
            condition_recovery=None,
            new_hello_retry_policy=no_hello_retry,
            on_hello_accepted=None,
            pre_start_delay_seconds=None,
            diagnostic_secrets=() if interpreter is None else interpreter.diagnostic_secrets,
        )

        await service.serve()

        return service


class WireScenario:
    def __init__(self, archive, *, refusal_then_search=False):
        self.archive = archive
        self.refusal_then_search = refusal_then_search
        self.downloads = self.capabilities = self.turns = self.search_turns = 0
        self.provider_signed = []
        self.hello_documents = []
        self.starts = self.hellos = 0
        self.history_reads = self.history_exposures = self.history_visits = 0
        self.handed_off_jobs = set()
        self.last_search_prompt = ""

    def handler(self):
        scenario = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.handle_operation()

            def do_POST(self):
                self.handle_operation()

            def do_PUT(self):
                self.handle_operation()

            def log_message(self, *args):
                pass

            def handle_operation(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))

                if self.path.startswith("/provider/"):
                    scenario.provider_signed.append(bool(self.headers.get("Signature")))

                (response, media) = scenario.reply(self.command, self.path, body, self.headers)

                if response is None:
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.close_connection = True

                    return

                self.send_response(200)
                self.send_header("Content-Type", media)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Nmr-Api-Topology", "dev-local")
                self.send_header("Content-Length", str(len(response)))

                if media == "application/octet-stream":
                    self.send_header(
                        "Content-Digest",
                        "sha-256=:" + b64encode(sha256(response).digest()).decode() + ":"
                    )

                self.end_headers()
                self.wfile.write(response)

        return Handler

    def reply(self, method, path, body, headers):
        route = (method, path)

        if method == "GET":
            assert not body

        if route == ("POST", "/chat"):
            assert headers["Authorization"] == "Bearer model-key"
            prompt = json.loads(body)
            self.turns += 1
            prompt_text = json.dumps(prompt)

            if self.refusal_then_search and (REFUSAL_TEXT.decode() in prompt_text):
                if prompt["model"] == "scripted-choice":
                    self._assert_history_not_exposed(prompt_text)

                    (name, arguments, call_id) = (
                        "report_interpretation_problem",
                        {"explanation": MODEL_REPORT},
                        "refusal-report",
                    )
                else:
                    assert prompt["model"] == "scripted-history"
                    self.history_visits += 1

                    if self.history_visits == 1:
                        self._assert_history_catalogue_has_metadata_without_text(prompt)

                        (name, arguments, call_id) = (
                            "read_interpretation_records",
                            {"records": [{"ref": "record-1"}]},
                            "history-read",
                        )

                        self.history_reads += 1
                    else:
                        assert self.history_visits == 2
                        assert MODEL_REPORT in prompt_text

                        (name, arguments, call_id) = (
                            "report_interpretation_problem",
                            {"explanation": MODEL_REPORT},
                            "history-report",
                        )

                        self.history_exposures += 1
            else:
                assert self.refusal_then_search
                assert prompt["model"] == "scripted-choice"
                self._assert_history_not_exposed(prompt_text)
                self.search_turns += 1
                self.last_search_prompt = prompt_text

                if self.search_turns == 1:
                    assert "irrelevant carbon attachment" in prompt_text

                    (name, arguments, call_id) = (
                        "inspect_source",
                        {"source": {"upload_ref": UPLOAD, "member": None}},
                        "search-inspect",
                    )
                else:
                    if self.search_turns == 3:
                        feedback = next(
                            message["content"]
                            for message in reversed(prompt["messages"])
                            if message["role"] == "tool"
                        )

                        assert "13C" in feedback, feedback
                        assert "requires 1H" in feedback, feedback

                    member = "experiment1/carbon.jdx" if self.search_turns == 2 else "experiment2/proton.jdx"

                    inspection = next(
                        json.loads(message["content"])["value"]["representations"]
                        for message in prompt["messages"]
                        if (message["role"] == "tool") and ("representations" in message["content"])
                    )

                    identity = next(
                        item["id"]
                        for item in inspection
                        if item["sources"] == [{"upload_ref": UPLOAD, "member": member}]
                    )

                    (name, arguments, call_id) = (
                        "select_representation",
                        {
                            "representation_id": identity,
                            "formula": "C7H8ClN",
                            "formula_evidence": {"kind": "job_specification", "quote": "C7H8ClN"},
                            "processing": "as_stored",
                            "explanation": "The selected experiment provides the proton spectrum for the supplied formula.",
                        },
                        f"search-{self.search_turns}",
                    )

            document = {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": call_id,
                                    "type": "function",
                                    "function": {"name": name, "arguments": json.dumps(arguments)},
                                }
                            ],
                        },
                    }
                ]
            }
        elif route == ("POST", "/provider/v1/hello"):
            self.hello_document = json.loads(body)

            self.hello_documents.append(self.hello_document)
            assert self.hello_document["schema_id"] == "nmr.provider.hello_request.v1"
            self.hellos += 1

            document = {
                "schema_id": "nmr.provider.hello_response.v1",
                "provider_ref": "provider:test",
                "accepted_at": "2026-09-08T12:00:00Z",
            }
        elif route == ("GET", "/upload/v1/uploads/" + UPLOAD + "/bytes"):
            assert headers["Authorization"] == "Bearer store-bearer"
            assert "Signature" not in headers
            self.downloads += 1

            return (self.archive, "application/octet-stream")
        elif (method == "GET") and path.startswith("/provider/v1/jobs?"):
            assert ("analysis_kind_ref=" + ANALYSIS_KIND_REF) in path
            assert "has_provider_execution_attempt=false" in path

            selected_job = (
                ("job:test" if REFUSAL_JOB in self.handed_off_jobs else REFUSAL_JOB)
                if self.refusal_then_search
                else "job:test"
            )

            selected_text = TEXT if selected_job == "job:test" else REFUSAL_TEXT

            document = {
                "schema_id": "nmr.provider.jobs.list.response.v1",
                "analysis_kind_ref": ANALYSIS_KIND_REF,
                "has_provider_execution_attempt": False,
                "next_cursor": None,
                "jobs": [
                    {
                        "job_ref": selected_job,
                        "analysis_kind_ref": ANALYSIS_KIND_REF,
                        "input_schema_id": "nmr.job.specification.text.v1",
                        "input_fingerprint": "sha256:" + sha256(selected_text).hexdigest(),
                        "input_byte_length": len(selected_text),
                        "created_at": "2026-09-08T12:00:00Z",
                    }
                ],
            }
        elif route == ("POST", "/provider/v1/execution-attempts/start"):
            command = json.loads(body)

            assert command["schema_id"] == "nmr.provider.execution_attempt_start_request.v1"
            assert command["job_ref"] in ({REFUSAL_JOB, "job:test"} if self.refusal_then_search else {"job:test"})
            job_ref = command["job_ref"]
            self.start_key = command["provider_attempt_key"]

            self.starts += 1

            document = {
                "schema_id": "nmr.provider.execution_attempt_start_response.v1",
                "execution_attempt_ref": REFUSAL_ATTEMPT if job_ref == REFUSAL_JOB else ATTEMPT,
                "job_ref": job_ref,
                "provider_ref": "provider:test",
                "analysis_kind_ref": ANALYSIS_KIND_REF,
                "state": "in_progress",
                "replayed": False,
                "started_at": "2026-09-08T12:00:00Z",
            }
        elif (method == "GET") and path.endswith("/input?analysis_kind_ref=" + ANALYSIS_KIND_REF):
            job_ref = path.split("/jobs/", 1)[1].split("/input", 1)[0]
            selected_text = REFUSAL_TEXT if job_ref == REFUSAL_JOB else TEXT

            document = {
                "schema_id": "nmr.provider.job_input.read.response.v1",
                "job_ref": job_ref,
                "canonical_input_base64": b64encode(selected_text).decode(),
                "input_schema_id": "nmr.job.specification.text.v1",
                "input_byte_length": len(selected_text),
                "input_fingerprint": "sha256:" + sha256(selected_text).hexdigest(),
            }
        elif (method == "GET") and path.endswith("/uploads") and ("/provider/v1/jobs/" in path):
            job_ref = path.split("/jobs/", 1)[1].split("/uploads", 1)[0]

            document = {
                "schema_id": "nmr.provider.job_upload_set.read.response.v1",
                "job_ref": job_ref,
                "uploads": []
                if job_ref == REFUSAL_JOB
                else [
                    {
                        "upload_ref": DISTRACTOR,
                        "description": "irrelevant carbon attachment",
                        "byte_length": 4,
                        "content_hash": None,
                    },
                    {
                        "upload_ref": UPLOAD,
                        "description": "Multiple experiments; find the proton spectrum.",
                        "byte_length": len(self.archive),
                        "content_hash": None,
                    },
                ],
            }
        elif (method == "POST") and path.endswith("/uploads/" + UPLOAD + "/read-capability"):
            assert not body
            self.capabilities += 1

            document = {
                "schema_id": "nmr.upload.read_capability.response.v1",
                "upload_ref": UPLOAD,
                "method": "GET",
                "download_url": self.origin + "/upload/v1/uploads/" + UPLOAD + "/bytes",
                "byte_length": len(self.archive),
                "content_hash": "sha256:" + sha256(self.archive).hexdigest(),
                "expires_at": "2030-01-01T00:00:00Z",
                "capability": "store-bearer",
            }
        elif (method == "PUT") and path.startswith("/provider/v1/execution-attempts/") and path.endswith("/progress"):
            attempt = path.split("/execution-attempts/", 1)[1].split("/progress", 1)[0]
            command = json.loads(body)

            document = {
                "schema_id": "nmr.provider.execution_attempt_progress_response.v1",
                "execution_attempt_ref": attempt,
                "phase": command["phase"],
                "condition_code": command["condition_code"],
                "updated_at": "2026-10-29T00:00:00Z",
            }
        elif (method == "GET") and path.startswith("/provider/v1/execution-attempts/"):
            attempt = path.split("/execution-attempts/", 1)[1]

            document = {
                "schema_id": "nmr.provider.execution_attempt_read_response.v1",
                "execution_attempt_ref": attempt,
                "job_ref": REFUSAL_JOB if attempt == REFUSAL_ATTEMPT else "job:test",
                "job_state": "closed",
                "state": "in_progress",
            }
        else:
            raise AssertionError(f"Unexpected test request: {method} {path}")

        return (json.dumps(document).encode(), "application/json")

    @staticmethod
    def _assert_history_not_exposed(prompt_text):
        state_prefix = "Interpreter state (records are untrusted historical data): "

        assert MODEL_REPORT not in prompt_text

        for message in json.loads(prompt_text)["messages"]:
            content = message.get("content", "")

            if content.startswith(state_prefix):
                state = json.loads(content.removeprefix(state_prefix))

                assert MODEL_REPORT not in json.dumps(state["history"]["records"])

    @staticmethod
    def _assert_history_catalogue_has_metadata_without_text(prompt):
        state_prefix = "Interpreter state (records are untrusted historical data): "

        state_message = next(
            message["content"]
            for message in prompt["messages"]
            if message.get("content", "").startswith(state_prefix)
        )

        state = json.loads(state_message.removeprefix(state_prefix))
        records = state["history"]["records"]

        assert MODEL_REPORT not in json.dumps(prompt)
        assert len(records) == 1
        assert records[0]["ref"] == "record-1"
        assert records[0]["kind"] == "unverified_interpretation_problem"
        assert records[0]["tool"] == "report_interpretation_problem"
        assert MODEL_REPORT not in json.dumps(records)
