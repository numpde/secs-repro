"""SECS grants exactly the API files selected by its provider configuration."""

from pathlib import Path
from dataclasses import fields
from copy import deepcopy
import unittest

from nmr_diagnostics import Sensitivity
from provider_core.job_service import JobServicePolicy
from provider_core.policy_defaults import policy_default

from secs_inference.provider.config import decode_provider_config, provider_config_from_document
from provider_core.configuration import ConfigurationSnapshot
from secs_inference.provider.configuration_error import ConfigurationError


class SharedConfigTests(unittest.TestCase):
    def test_execution_allowances_require_the_captured_table(self):
        raw = (Path(__file__).resolve().parents[2] / 'config/provider.toml.example').read_bytes()
        captured = ConfigurationSnapshot.from_toml(raw).document

        for setting_name in captured['execution']:
            if setting_name == 'host':
                continue

            missing = deepcopy(captured)

            del missing['execution'][setting_name]

            with self.subTest(setting_name=setting_name), self.assertRaises(ConfigurationError):
                provider_config_from_document(missing)

    def test_execution_preserves_independent_configuration_owners(self):
        raw = (Path(__file__).resolve().parents[2] / 'config/provider.toml.example').read_bytes()
        hello_only = decode_provider_config(raw.split(b'[execution]', 1)[0])
        execution_enabled = decode_provider_config(raw)
        execution_fields = {'execution', 'interpreter', 'admission', 'job_policy'}

        for owner in fields(hello_only):
            if owner.name not in execution_fields:
                with self.subTest(owner=owner.name):
                    self.assertEqual(getattr(hello_only, owner.name), getattr(execution_enabled, owner.name))

    def test_execution_and_service_policies_are_captured_from_toml(self):
        raw = (Path(__file__).resolve().parents[2] / "config/provider.toml.example").read_bytes()

        raw = (
            raw
            .replace(b"control_exchange_seconds = 2.0", b"control_exchange_seconds = 0.375")
            .replace(b"maximum_terminal_bytes = 131072", b"maximum_terminal_bytes = 262144")
            .replace(b"start_window_seconds = 90", b"start_window_seconds = 45")
            .replace(b"start_maximum_replays = 1", b"start_maximum_replays = 0")
            .replace(b"discovery_page_size = 50", b"discovery_page_size = 25")
            .replace(b"end_model_visit_after_turns = 12", b"end_model_visit_after_turns = 5")
            .replace(b"request_bytes = 2097152", b"request_bytes = 1048576")
        )

        config = decode_provider_config(raw)

        self.assertEqual(config.execution.control_exchange_seconds, 0.375)
        self.assertEqual(config.admission.maximum_terminal_bytes, 262144)
        self.assertIsInstance(config.job_policy, JobServicePolicy)
        self.assertEqual(config.job_policy.start_window_seconds, 45)
        self.assertEqual(config.job_policy.start_maximum_replays, 0)
        self.assertEqual(config.job_policy.discovery_page_size, 25)
        self.assertEqual(config.interpreter['policy']['end_model_visit_after_turns'], 5)
        self.assertEqual(config.interpreter['transport']['request_bytes'], 1048576)

    def test_example_uses_installed_credential_and_local_shared_grant(self):
        raw = (Path(__file__).resolve().parents[2] / "config/provider.toml.example").read_bytes()
        config = decode_provider_config(raw)

        self.assertEqual(config.api["credential_file"], "/run/secrets/provider/provider.signing.private.json")
        self.assertEqual(config.shared_project, "replace-me")
        self.assertEqual(config.shared_gid, 1)
        self.assertEqual(config.delivery_retry_max_seconds, 30)
        self.assertEqual(config.reporting.logging_level_name, "INFO")

        self.assertEqual(
            config.reporting.diagnostic_categories.job_categories,
            frozenset({Sensitivity.PUBLIC, Sensitivity.INPUT})
        )

    def test_omitted_execution_host_uses_the_installed_sdk_control_clock(self):
        raw = (Path(__file__).resolve().parents[2] / "config/provider.toml.example").read_bytes()

        raw = raw.replace(b"[execution.host]\n"
            b"control_exchange_seconds = 2.0\n",
            b"")

        config = decode_provider_config(raw)

        self.assertEqual(
            config.execution.control_exchange_seconds,
            policy_default("process_host", "control_exchange_seconds"),
        )

    def test_reporting_tables_are_required_and_sdk_owns_category_admission(self):
        raw = (Path(__file__).resolve().parents[2] / "config/provider.toml.example").read_bytes()

        for section in (b"logging", b"diagnostics"):
            with self.subTest(section=section), self.assertRaises(ConfigurationError):
                decode_provider_config(raw.replace(b"[" + section + b"]", b"[unrecognized]"))

        with self.assertRaises(ValueError):
            decode_provider_config(raw.replace(b'job = ["public", "input"]', b'job = ["secret"]'))

        config = decode_provider_config(raw.replace(b'job = ["public", "input"]', b'job = ["external"]'))

        self.assertEqual(config.reporting.diagnostic_categories.job_categories, frozenset({Sensitivity.EXTERNAL}))

    def test_shared_project_and_gid_are_validated(self):
        raw = (Path(__file__).resolve().parents[2] / "config/provider.toml.example").read_bytes()

        with self.assertRaisesRegex(ConfigurationError, "Shared project"):
            decode_provider_config(raw.replace(b'project = "replace-me"', b'project = "../shared"'))

        with self.assertRaisesRegex(ConfigurationError, "Shared gid"):
            decode_provider_config(raw.replace(b"gid = 1", b"gid = 0"))

    def test_ungranted_credential_and_ca_paths_are_rejected(self):
        raw = (Path(__file__).resolve().parents[2] / "config/provider.toml.example").read_bytes()
        credential = b'/run/secrets/provider/provider.signing.private.json'

        with self.assertRaisesRegex(ConfigurationError, "installed provider credential"):
            decode_provider_config(raw.replace(credential, b'/private/elsewhere.json'))

        with self.assertRaisesRegex(ConfigurationError, "ca_file"):
            decode_provider_config(
                raw.replace(b'# ca_file = "/run/config/provider/api-ca.crt"', b'ca_file = "/private/elsewhere.crt"')
            )
