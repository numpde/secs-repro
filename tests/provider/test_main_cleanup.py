"""Keep SECS configuration and CLI exit policy over shared lifecycle owners."""

import asyncio
import json
import ssl
import subprocess
import sys
import tempfile
import tomllib
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from provider_core.api import ApiFailure
from provider_core.api_config import ApiSettings, HttpsSettings
from provider_core.adapters.nmr.v1.signing import SigningIdentity
from provider_core.diagnostics import DiagnosticOutputRefused
from provider_core.diagnostic_reporting import ReportingSettings
from nmr_input.errors import InputArgumentsError
from nmr_diagnostics import DiagnosticError, Sensitivity, sensitivity
from secs_inference.provider import main
from secs_inference.provider.config import decode_provider_config


class MainBoundaryTests(unittest.TestCase):
    def startup(self, *, reporting=None, secrets=()):
        return main.Startup(
            config=SimpleNamespace(reporting=ReportingSettings() if reporting is None else reporting),
            clients=None,
            mock_index=False,
            mock_runner=False,
            interpreter_settings=SimpleNamespace(diagnostic_secrets=secrets),
            store_http=None,
        )

    def test_invalid_argument_diagnostics_expose_only_code_owned_constraints(self):
        from provider_core.diagnostics import failure_evidence
        from secs_inference.provider.interpreter import _decode_action

        base = {
            "representation_id": "PRIVATE_MARKER",
            "formula": "C2H6O",
            "formula_evidence": {"kind": "job_specification", "quote": "C2H6O"},
            "processing": "as_stored",
            "explanation": "PRIVATE_MARKER",
        }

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

        for (evidence, expected) in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(InputArgumentsError) as caught:
                    _decode_action("select_representation", base | {"formula_evidence": evidence})

                rendered = json.dumps(failure_evidence(caught.exception, secrets=()))

                self.assertIn(expected, rendered)
                self.assertNotIn("PRIVATE_MARKER", rendered)

        with self.assertRaises(InputArgumentsError) as caught:
            _decode_action("PRIVATE_MARKER", base)

        rendered = json.dumps(failure_evidence(caught.exception, secrets=()))

        self.assertNotIn("PRIVATE_MARKER", rendered)

        for (name, arguments) in (
            ("select_representation", base | {"PRIVATE_MARKER": "secret"}),
            ("select_representation", base | {"formula": "PRIVATE_MARKER" * 5000}),
            ("inspect_source", {"source": {"PRIVATE_MARKER": "secret"}}),
            ("inspect_source", {"source": {"upload_ref": "PRIVATE_MARKER\ud800", "member": None}}),
        ):
            with self.subTest(name=name):
                with self.assertRaises(InputArgumentsError) as caught:
                    _decode_action(name, arguments)

                rendered = json.dumps(failure_evidence(caught.exception, secrets=()))

                self.assertNotIn("PRIVATE_MARKER", rendered)

    def test_upload_store_uses_api_proxy_only_for_the_same_origin(self):
        settings = ApiSettings(
            SigningIdentity("https://api.test", "credential:fixture", Ed25519PrivateKey.generate()),
            HttpsSettings(ssl.create_default_context(), 30, 10, "/route/proxy.sock"),
            "dev-local",
        )

        example = Path(__file__).resolve().parents[2] / 'config/provider.toml.example'
        execution = decode_provider_config(example.read_bytes()).execution
        same = main._upload_store_settings(replace(execution, upload_store_origin="https://api.test"), settings)
        external = main._upload_store_settings(replace(execution, upload_store_origin="https://store.test"), settings)

        self.assertEqual(same.proxy_socket, "/route/proxy.sock")
        self.assertIsNone(external.proxy_socket)
        self.assertEqual(same.exchange_seconds, 1800)
        self.assertEqual(same.retirement_seconds, 10)

    def test_contained_background_exit_is_nonzero_without_a_private_traceback(self):
        for code in (0, None, "private fixture detail"):
            with self.subTest(code=code):
                script = (
                    f"from secs_inference.provider import main\n"
                    f"from types import SimpleNamespace\n"
                    f"from provider_core.diagnostic_reporting import ReportingSettings\n"
                    f"main.capture_startup = lambda _: SimpleNamespace(config=SimpleNamespace(reporting=ReportingSettings()), interpreter_settings=None)\n"
                    f"async def fail(startup, *, load_reporting):\n"
                    f"    raise BaseExceptionGroup('contained exit', [SystemExit({code!r})])\n"
                    f"main.run_provider = fail\n"
                    f"raise SystemExit(main.main())\n"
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

        for reporting in (DiagnosticOutputRefused("fixture output refusal"), asyncio.CancelledError()):
            with self.subTest(reporting=type(reporting).__name__):
                with (
                    patch.object(main, "capture_startup", return_value=self.startup()),
                    patch.object(main, "run_provider", new=AsyncMock(side_effect=primary)),
                    patch.object(main, "write_stderr", side_effect=reporting),
                ):
                    try:
                        main.main([])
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

    def test_cli_failure_reuses_admitted_policy_and_known_secrets_without_rereading(self):
        for external_allowed in (False, True):
            with self.subTest(external_allowed=external_allowed):
                reporting = ReportingSettings.from_config(
                    {
                        "logging": {"level": "ERROR", "namespaces": {"provider_core": "WARNING"}},
                        "diagnostics": {
                            "operator": ["public", "external"] if external_allowed else ["public"],
                            "job": [],
                            "model": [],
                        },
                    }
                )

                key = "known-interpreter-key-canary"
                startup = self.startup(reporting=reporting, secrets=(key,))
                detail = "untrusted-cli-cause-canary"

                with sensitivity(Sensitivity.EXTERNAL, independent=True):
                    cause = DiagnosticError(t"Native driver failed: {detail=}; {key=}.")

                with (
                    patch.object(main, "capture_startup", return_value=startup) as capture,
                    patch.object(main, "run_provider", new=AsyncMock(side_effect=cause)) as run,
                    patch.object(main, "configure_logging") as configure,
                    patch.object(main, "write_stderr") as write,
                    patch.object(main, "failure_evidence", wraps=main.failure_evidence) as evidence,
                    patch.object(
                        ReportingSettings,
                        "load",
                        side_effect=AssertionError("attempt policy reloaded")
                    ) as reporting_loader_mock,
                ):
                    self.assertEqual(main.main([]), 1)

                capture.assert_called_once_with(main.CONFIG_PATH)
                run.assert_awaited_once()
                self.assertIs(run.await_args.args[0], startup)
                self.assertIs(run.await_args.kwargs["load_reporting"].func, reporting_loader_mock)
                self.assertEqual(run.await_args.kwargs["load_reporting"].args, (main.CONFIG_PATH,))
                reporting_loader_mock.assert_not_called()
                configure.assert_called_once_with("ERROR", namespaces=reporting.logging_namespaces)
                self.assertIs(evidence.call_args.kwargs["reporting"], reporting)
                self.assertEqual(evidence.call_args.kwargs["secrets"], (key,))
                content = write.call_args.args[0]

                self.assertNotIn(key.encode(), content)
                self.assertEqual(b"untrusted-cli-cause-canary" in content, external_allowed)
                self.assertEqual(json.loads(content)["reporting_policy"], "configured")

    def test_cli_before_startup_uses_identified_public_emergency_without_default_reload(self):
        cause = OSError("unadmitted-startup-detail-canary")

        with (
            patch.object(main, "capture_startup", side_effect=cause) as capture,
            patch.object(main, "configure_logging") as configure,
            patch.object(main, "write_stderr") as write,
            patch.object(main, "failure_evidence", wraps=main.failure_evidence) as evidence,
            patch.object(main, "run_provider", new=AsyncMock()) as run,
            patch.object(ReportingSettings, "load", side_effect=AssertionError("policy reloaded")),
        ):
            self.assertEqual(main.main([]), 1)

        capture.assert_called_once_with(main.CONFIG_PATH)
        run.assert_not_awaited()
        reporting = evidence.call_args.kwargs["reporting"]

        self.assertEqual(reporting, ReportingSettings.emergency())
        configure.assert_called_once_with("ERROR", namespaces=())
        content = write.call_args.args[0]

        self.assertNotIn(b"unadmitted-startup-detail-canary", content)
        self.assertEqual(json.loads(content)["reporting_policy"], "emergency_public")

    def test_selected_config_reporting_loader_rereads_for_each_attempt(self) -> None:
        """A Job loads changed reporting policy without changing the startup snapshot."""
        example_config_path = Path(__file__).resolve().parents[2] / "config/provider.toml.example"
        example_config = example_config_path.read_text()

        with tempfile.TemporaryDirectory(prefix="secs-attempt-reporting-") as reporting_directory:
            config_path = Path(reporting_directory) / "provider.toml"

            config_path.write_text(example_config)
            config_path.chmod(0o600)
            admitted_startup = self.startup(reporting=ReportingSettings.from_config(tomllib.loads(example_config)))

            with (
                patch.object(main, "capture_startup", return_value=admitted_startup) as capture_startup_call,
                patch.object(main, "run_provider", new=AsyncMock()) as run_provider_call,
                patch.object(main, "configure_logging"),
            ):
                self.assertEqual(0, main.main(["--config", str(config_path)]))

            capture_startup_call.assert_called_once_with(config_path)
            run_provider_call.assert_awaited_once()
            load_reporting = run_provider_call.await_args.kwargs["load_reporting"]
            first_attempt = load_reporting()

            self.assertNotIn(Sensitivity.EXTERNAL, first_attempt.diagnostic_categories.job_categories)

            config_path.write_text(
                config_path
                .read_text()
                .replace(
                    'job = ["public", "input"]',
                    'job = ["public", "input", "external"]',
                )
            )

            second_attempt = load_reporting()

            self.assertIsNot(first_attempt, second_attempt)
            self.assertIn(Sensitivity.EXTERNAL, second_attempt.diagnostic_categories.job_categories)

            self.assertNotIn(
                Sensitivity.EXTERNAL,
                admitted_startup.config.reporting.diagnostic_categories.job_categories
            )

            config_path.write_text(
                config_path
                .read_text()
                .replace(
                    'job = ["public", "input", "external"]',
                    'job = ["public", "secret"]',
                )
            )

            with self.assertRaises(ValueError):
                load_reporting()

    def test_recovery_windows_follow_transport_bounds_and_poll_pacing(self):
        from secs_inference.provider.main import _api_recovery_policies

        (standard_observation, standard_condition) = _api_recovery_policies(
            exchange_seconds=30,
            retirement_seconds=10,
            poll_seconds=5,
        )

        self.assertEqual((standard_observation.gap_seconds, standard_condition.window_seconds), (80, 90))

        (shorter_observation, shorter_condition) = _api_recovery_policies(
            exchange_seconds=8,
            retirement_seconds=3,
            poll_seconds=2,
        )

        self.assertEqual((shorter_observation.gap_seconds, shorter_condition.window_seconds), (23, 27))
