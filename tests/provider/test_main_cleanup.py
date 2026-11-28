"""A late lifetime-close failure cannot replace an independent runtime failure."""

from pathlib import Path
import os
import ssl
import asyncio
import errno
import json
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from provider_core.lifetime import ProviderLifetime
from provider_core.api import ApiFailure
from provider_core.diagnostics import DiagnosticOutputRefused
from provider_core.api_config import ApiSettings, HttpsSettings
from provider_core.adapters.nmr.v1.signing import SigningIdentity
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from secs_inference.provider import main
from nmr_input.errors import InputArgumentsError
from secs_inference.provider.config import ExecutionConfig, HelloPolicy, ProviderConfig
from secs_inference.provider.worker_protocol import ScientificWorkerFailed, _document, encode, failure_response, scientific_worker_failure


class MainCleanupTests(unittest.IsolatedAsyncioTestCase):
    def test_invalid_argument_diagnostics_expose_only_code_owned_constraints(self):
        from provider_core.diagnostics import failure_evidence
        from secs_inference.provider.interpreter import _decode_action
        base = {"representation_id": "PRIVATE_MARKER", "formula": "C2H6O",
                "formula_evidence": {"kind": "job_specification", "quote": "C2H6O"},
                "processing": "as_stored", "explanation": "PRIVATE_MARKER"}
        cases = [
            (None, "must be an object"),
            ({"kind": "PRIVATE_MARKER"}, "kind must be"),
            ({"kind": "job_specification", "PRIVATE_MARKER": "secret"}, "exactly kind and quote"),
            ({"kind": "job_specification", "quote": 1}, "quote must be text"),
            ({"kind": "job_specification", "quote": ""}, "1 to 512"),
            ({"kind": "job_specification", "quote": "\n"}, "control characters"),
            ({"kind": "representations", "PRIVATE_MARKER": "secret"}, "exactly kind and representation_ids"),
            ({"kind": "representations", "representation_ids": "PRIVATE_MARKER"}, "must be a list"),
            ({"kind": "representations", "representation_ids": []}, "1 to 16"),
            ({"kind": "representations", "representation_ids": [None]}, "nonempty text"),
            ({"kind": "representations", "representation_ids": ["PRIVATE_MARKER", "PRIVATE_MARKER"]}, "must be unique"),
        ]
        for evidence, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(InputArgumentsError) as caught:
                    _decode_action("select_representation", base | {"formula_evidence": evidence})
                rendered = json.dumps(failure_evidence(caught.exception, secrets=(), describe_owner=main._diagnostic_details))
                self.assertIn(expected, rendered)
                self.assertNotIn("PRIVATE_MARKER", rendered)
        with self.assertRaises(InputArgumentsError) as caught:
            _decode_action("PRIVATE_MARKER", base)
        rendered = json.dumps(failure_evidence(caught.exception, secrets=(), describe_owner=main._diagnostic_details))
        self.assertNotIn("PRIVATE_MARKER", rendered)
        for name, arguments in (
            ("select_representation", base | {"PRIVATE_MARKER": "secret"}),
            ("select_representation", base | {"formula": "PRIVATE_MARKER" * 5000}),
            ("inspect_source", {"source": {"PRIVATE_MARKER": "secret"}}),
            ("inspect_source", {"source": {"upload_ref": "PRIVATE_MARKER\ud800", "member": None}}),
        ):
            with self.subTest(name=name):
                with self.assertRaises(InputArgumentsError) as caught:
                    _decode_action(name, arguments)
                rendered = json.dumps(failure_evidence(caught.exception, secrets=(), describe_owner=main._diagnostic_details))
                self.assertNotIn("PRIVATE_MARKER", rendered)

    def test_upload_store_uses_api_proxy_only_for_the_same_origin(self):
        settings = ApiSettings(SigningIdentity("https://api.test", "credential:fixture", Ed25519PrivateKey.generate()),
                               HttpsSettings(ssl.create_default_context(), 30, 10, "/route/proxy.sock"), "dev-local")
        same = main._upload_store_settings(ExecutionConfig("https://api.test"), settings)
        external = main._upload_store_settings(ExecutionConfig("https://store.test"), settings)
        self.assertEqual(same.proxy_socket, "/route/proxy.sock")
        self.assertIsNone(external.proxy_socket)
        self.assertEqual(same.exchange_seconds, 1800)
        self.assertEqual(same.retirement_seconds, 10)

    def test_framed_scientific_failure_cannot_copy_nested_private_text_to_operator_output(self):
        marker = "PRIVATE_SYNTHETIC_SCIENTIFIC_INPUT"
        original = RuntimeError(marker)
        original.__cause__ = OSError(errno.EIO, marker)
        original.add_note(marker)
        received = _document(encode(failure_response(original))[4:])
        failure = scientific_worker_failure(received)
        with (patch.object(main, "run_provider", new=AsyncMock(side_effect=failure)),
              patch.object(main, "write_stderr") as output):
            self.assertEqual(main.main(), 1)
        emitted = output.call_args.args[0]
        self.assertNotIn(marker.encode(), emitted)
        scientific = json.loads(emitted)["failure"]["scientific_worker"]
        self.assertEqual(scientific["diagnostic_ref"], failure.diagnostic.occurrence)
        self.assertIn("RuntimeError", scientific["message"])
        self.assertIn("OSError", scientific["message"])

    def test_late_scientific_failure_keeps_structural_child_evidence_in_fatal_output(self):
        original = RuntimeError("private scientific input")
        original.__cause__ = OSError(errno.EIO, "private scientific path")
        captured = scientific_worker_failure(failure_response(original)).diagnostic
        failure = BaseExceptionGroup("provider interrupted with retained observations", [
            asyncio.CancelledError("private scientific cancellation"),
            ExceptionGroup("Attempt retirement", [ScientificWorkerFailed(captured)]),
        ])
        with (patch.object(main, "run_provider", new=AsyncMock(side_effect=failure)),
              patch.object(main, "write_stderr") as output):
            self.assertEqual(main.main(), 1)
        emitted = output.call_args.args[0]
        document = json.loads(emitted)
        group = document["failure"]["relationships"][1]["failure"]
        scientific = group["relationships"][0]["failure"]["scientific_worker"]
        self.assertIn("RuntimeError", scientific["message"])
        self.assertIn("OSError", scientific["message"])
        self.assertEqual(scientific["diagnostic_ref"], captured.occurrence)
        self.assertIs(failure.exceptions[1].exceptions[0].diagnostic, captured)
        self.assertNotIn(b"private scientific", emitted)

    def test_unicode_constructor_text_is_withheld_from_fatal_worker_output(self):
        for kind, content in ((UnicodeDecodeError, b"private"), (UnicodeEncodeError, "private")):
            with self.subTest(kind=kind.__name__):
                original = kind("PRIVATE-CODEC", content, 1, 3, "PRIVATE-REASON")
                failure = scientific_worker_failure(failure_response(original))
                with (patch.object(main, "run_provider", new=AsyncMock(side_effect=failure)),
                      patch.object(main, "write_stderr") as output):
                    self.assertEqual(main.main(), 1)
                emitted = output.call_args.args[0]
                self.assertNotIn(b"PRIVATE-CODEC", emitted)
                self.assertNotIn(b"PRIVATE-REASON", emitted)
                scientific = json.loads(emitted)["failure"]["scientific_worker"]
                self.assertEqual(scientific["diagnostic_ref"], failure.diagnostic.occurrence)
                self.assertIn(kind.__name__, scientific["message"])
                self.assertIn("['start', 1]", scientific["message"])
                self.assertIn("['end', 3]", scientific["message"])

    def test_contained_background_exit_is_nonzero_without_a_private_traceback(self):
        for code in (0, None, "private fixture detail"):
            with self.subTest(code=code):
                script = (
                    "from secs_inference.provider import main\n"
                    "async def fail():\n"
                    f"    raise BaseExceptionGroup('contained exit', [SystemExit({code!r})])\n"
                    "main.run_provider = fail\n"
                    "raise SystemExit(main.main())\n"
                )
                result = subprocess.run([sys.executable, "-c", script], capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertIn(b'"exception_type": "SystemExit"', result.stderr)
                self.assertNotIn(b"private fixture detail", result.stderr)
                self.assertNotIn(b"Traceback", result.stderr)

    def test_reporting_failure_retains_original_uncertainty_and_error_objects(self):
        primary = ApiFailure("complete Execution Attempt", "the reply was not confirmed")
        primary.request_method = "POST"
        primary.request_target = b"/provider/v1/execution-attempts/complete"
        primary.attempt_mutation_may_have_committed = True
        for reporting in (DiagnosticOutputRefused("fixture output refusal"), KeyboardInterrupt(),
                          SystemExit(0), asyncio.CancelledError()):
            with self.subTest(reporting=type(reporting).__name__):
                with (patch.object(main, "run_provider", new=AsyncMock(side_effect=primary)),
                      patch.object(main, "write_stderr", side_effect=reporting)):
                    try:
                        main.main()
                    except BaseException as caught:
                        observed = caught
                    else:
                        self.fail("failed diagnostic output returned without its failure exit")
                self.assertIs(type(observed), SystemExit)
                self.assertEqual(observed.code, 1)
                self.assertIsInstance(observed.__cause__, BaseExceptionGroup)
                self.assertEqual(len(observed.__cause__.exceptions), 2)
                self.assertIs(observed.__cause__.exceptions[0], primary)
                self.assertIs(observed.__cause__.exceptions[1], reporting)
                self.assertTrue(primary.attempt_mutation_may_have_committed)
                self.assertEqual(primary.request_target, b"/provider/v1/execution-attempts/complete")

    def test_partial_fatal_write_does_not_add_a_raw_private_traceback(self):
        script = """from secs_inference.provider import main
from provider_core import diagnostics
async def fail():
    raise RuntimeError("private-primary-payload")
original_write = diagnostics.os.write
def partial(descriptor, content):
    return original_write(descriptor, content[:37])
main.run_provider = fail
diagnostics.os.write = partial
raise SystemExit(main.main())
"""
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(b"private-primary-payload" in result.stderr, "primary payload escaped after output failure")
        self.assertFalse(b"Traceback" in result.stderr, "CLI emitted an uncontrolled traceback")
        self.assertEqual(len(result.stderr), 37)

    async def test_lifetime_close_and_runtime_failures_both_reach_process_owner(self):
        runtime_failure = BaseExceptionGroup("contained exit", [SystemExit("private fixture detail")])
        close_failure = OSError("fixture lifetime close failure")
        notice_failure = SystemExit("fixture fallback interruption")
        hello, discovery = SimpleNamespace(retire=AsyncMock()), SimpleNamespace(retire=AsyncMock())
        settings = ApiSettings(SigningIdentity("https://api.test", "credential:fixture", Ed25519PrivateKey.generate()),
                               HttpsSettings(ssl.create_default_context(), 1, 1), "dev-local")
        close = ProviderLifetime.close
        def failing_close(lifetime):
            close(lifetime)
            raise close_failure
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = ProviderConfig("fixture", 1234, {}, 1, 1, 5, HelloPolicy("SECS", "fixture", 10, 1))
            grants = SimpleNamespace(proxy_socket=Path("/route/proxy.sock"))
            with (
                patch.object(main, "LIFETIME_DIRECTORY", root),
                patch.dict(os.environ, {"SECS_API_PROXY_SOCKET": "/route/proxy.sock"}),
                patch.object(main, "read_startup_file", return_value=b"fixture"),
                patch.object(main, "decode_provider_config", return_value=config),
                patch.object(main, "SharedGrants", return_value=grants),
                patch.object(main, "api_settings_with_material", return_value=(settings, "provider:fixture", object())),
                patch.object(main, "ProviderAPI", side_effect=(hello, discovery)),
                patch.object(main, "publish_hello_until_stopped", side_effect=runtime_failure),
                patch.object(main, "_report_idle_exit_diagnostic", side_effect=notice_failure),
                patch.object(ProviderLifetime, "close", autospec=True, side_effect=failing_close),
            ):
                with self.assertRaises(BaseExceptionGroup) as caught:
                    await main.run_provider(root / "provider.toml")
            self.assertEqual(caught.exception.exceptions, (runtime_failure, notice_failure, close_failure))
            hello.retire.assert_awaited_once()
            discovery.retire.assert_awaited_once()
