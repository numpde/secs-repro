"""Decode fixed deployment facts for hello and optional Job execution."""

from __future__ import annotations

from collections.abc import Set
from dataclasses import dataclass
import math
from pathlib import Path
import re
import tomllib

from provider_core.configuration import ConfigurationSnapshot
from provider_core.service_admission import ServiceAdmissionSettings
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.job_service import JobServicePolicy
from provider_core.policy_defaults import policy_default

from secs_inference.provider.configuration_error import ConfigurationError


SCHEMA_ID = "secs.provider.config.v6"
CONFIG_PATH = Path("/run/config/provider/provider.toml")


def mock_flags(environment):
    """Admit the same explicit execution mode in startup and preflight."""
    index = environment.get("SECS_MOCK_INDEX", "0")
    runner = environment.get("SECS_MOCK_RUNNER", "0")

    if (index not in ("0", "1")) or (runner not in ("0", "1")) or (index == runner == "1"):
        raise ConfigurationError("Cannot start SECS: mock index and mock runner must be 0 or 1 and cannot both be selected")

    return (index == "1", runner == "1")


def source_capacity(raw, environment):
    """Project this image's actual Upload policy for deployment admission."""
    config = decode_provider_config(raw)
    (_, mock_runner) = mock_flags(environment)

    if (config.execution is None) or mock_runner:
        return None

    # One native/parser working allowance in addition to retained Uploads and
    # the reader-owned staging bound; this is capacity policy, not reserved RAM.
    return {"service": "worker", "retained_bytes": config.execution.max_total_bytes, "working_bytes": 64 * 1024 * 1024}


@dataclass(frozen=True, slots=True)
class ExecutionConfig:
    """Execution is enabled by this table, never by finding ambient credentials."""

    upload_store_origin: str
    work_seconds: float
    worker_startup_seconds: float
    poll_seconds: float
    max_upload_bytes: int
    max_total_bytes: int
    upload_requests: int
    upload_recovery_attempts: int
    upload_retry_initial_seconds: float
    upload_retry_max_seconds: float
    upload_store_use_private_ca: bool
    control_exchange_seconds: float = policy_default("process_host", "control_exchange_seconds")

    def __post_init__(self):
        for name in ("upload_store_use_private_ca",):
            if type(getattr(self, name)) is not bool:
                raise ConfigurationError(t"Execution setting {name=} must be a boolean")

        for name in (
            "work_seconds",
            "worker_startup_seconds",
            "poll_seconds",
            "control_exchange_seconds",
            "upload_retry_initial_seconds",
            "upload_retry_max_seconds",
        ):
            _require_positive_seconds(getattr(self, name), "execution " + name)

        for name in ("max_upload_bytes", "max_total_bytes", "upload_requests", "upload_recovery_attempts"):
            if (type(getattr(self, name)) is not int) or (getattr(self, name) <= 0):
                raise ConfigurationError(t"Execution setting {name=} must be a positive integer")

        if self.upload_retry_initial_seconds > self.upload_retry_max_seconds:
            raise ConfigurationError(t"Upload recovery {self.upload_retry_initial_seconds=} must not exceed {self.upload_retry_max_seconds=}")


@dataclass(frozen=True, slots=True)
class HelloPolicy:
    """Configured provider presentation and publication cadence."""

    display_name: str
    provider_description: str
    publication_interval_seconds: float
    retry_initial_seconds: float

    def __post_init__(self) -> None:
        _require_positive_seconds(
            self.publication_interval_seconds,
            "hello publication interval",
        )

        _require_positive_seconds(
            self.retry_initial_seconds,
            "hello initial retry delay",
        )


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    """The execution table is absent for an explicitly hello-only deployment."""

    shared_project: str
    shared_gid: int
    api: dict
    delivery_exchange_seconds: float
    delivery_retry_initial_seconds: float
    delivery_retry_max_seconds: float
    hello: HelloPolicy
    reporting: ReportingSettings
    execution: ExecutionConfig | None = None
    interpreter: dict | None = None
    admission: ServiceAdmissionSettings | None = None
    job_policy: JobServicePolicy | None = None


def decode_provider_config(raw: bytes) -> ProviderConfig:
    """Decode one closed TOML document; endpoint owners admit their URLs."""

    if (type(raw) is not bytes) or (len(raw) > 65_536):
        raise ConfigurationError("Cannot load provider configuration: supply a TOML file of at most 65536 bytes")

    try:
        captured = ConfigurationSnapshot.from_toml(raw)
    except (UnicodeError, tomllib.TOMLDecodeError) as error:
        raise ConfigurationError("Provider config is not valid TOML") from error

    return provider_config_from_document(captured.document)


def load_provider_config(source) -> ProviderConfig:
    """Acquire the deployment once before constructing SECS resources."""

    try:
        captured = ConfigurationSnapshot.load(source)
    except (UnicodeError, tomllib.TOMLDecodeError) as error:
        raise ConfigurationError("Provider config is not valid TOML") from error

    return provider_config_from_document(captured.document)


def provider_config_from_document(document) -> ProviderConfig:
    _require_fields(
        "top level",
        document,
        {"shared", "api", "delivery", "hello", "schema_id", "logging", "diagnostics"},
        {"execution", "interpreter", "service"},
    )

    if document["schema_id"] != SCHEMA_ID:
        raise ConfigurationError(t"Cannot load provider configuration: schema_id must be {SCHEMA_ID!r}")

    reporting = ReportingSettings.from_config({"logging": document["logging"], "diagnostics": document["diagnostics"]})

    shared = _require_table(document, "shared", {"project", "gid"})
    (shared_project, shared_gid) = (shared["project"], shared["gid"])

    if (type(shared_project) is not str) or (re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,48}", shared_project) is None):
        raise ConfigurationError("Shared project must be a lowercase project name of at most 49 characters")

    if (type(shared_gid) is not int) or (not (1 <= shared_gid <= 4294967294)):
        raise ConfigurationError("Shared gid must be a nonzero group ID below 4294967295")

    api = document["api"]

    if type(api) is not dict:
        raise ConfigurationError("Provider config [api] must be a table")

    if api.get("credential_file") != "/run/secrets/provider/provider.signing.private.json":
        raise ConfigurationError("API credential_file must select the installed provider credential")

    ca = api.get("ca_file")

    if (
        (ca is not None) and
        (
            (type(ca) is not str) or (str(Path(ca)) != ca) or (Path(ca).parent != Path("/run/config/provider"))
        )
    ):
        raise ConfigurationError("API ca_file must select a file in /run/config/provider")

    delivery = _require_table(document, "delivery", {"exchange_seconds", "retry_initial_seconds", "retry_max_seconds"})

    for (key, value) in delivery.items():
        _require_positive_seconds(value, "delivery " + key)

    if delivery["retry_initial_seconds"] > delivery["retry_max_seconds"]:
        raise ConfigurationError("Delivery initial retry delay cannot exceed its maximum")

    hello = _require_table(
        document,
        "hello",
        {
            "display_name",
            "provider_description",
            "publication_interval_seconds",
            "retry_initial_seconds",
        },
    )

    hello_policy = HelloPolicy(
        display_name=hello["display_name"],
        provider_description=hello["provider_description"],
        publication_interval_seconds=hello["publication_interval_seconds"],
        retry_initial_seconds=hello["retry_initial_seconds"],
    )

    execution = None
    interpreter = None
    admission = None
    job_policy = None

    if "execution" in document:
        if "service" not in document:
            raise ConfigurationError("Cannot enable SECS execution without [service] admission settings")

        service = _require_table(
            document,
            "service",
            {"maximum_preparations", "limits", "policy"},
            {"maximum_terminal_bytes"},
        )

        admission = ServiceAdmissionSettings.from_config(service)
        job_policy_table = service["policy"]

        if type(job_policy_table) is not dict:
            raise ConfigurationError("Provider config table service.policy must be a table")

        job_policy = JobServicePolicy(**job_policy_table)
        required = set(ExecutionConfig.__dataclass_fields__) - {"control_exchange_seconds"}

        execution_table = dict(
            _require_table(
                document,
                "execution",
                required,
                {"host"},
            )
        )

        host = execution_table.pop("host", {})

        host = _require_table(
            document={"execution.host": host},
            name="execution.host",
            required=set(),
            optional={"control_exchange_seconds"},
        )

        execution_table.update(host)
        execution = ExecutionConfig(**execution_table)

        if "interpreter" not in document:
            raise ConfigurationError("Execution requires captured interpreter settings")

        interpreter = _require_table(document, "interpreter", {"directory", "policy", "transport"})

        directory = interpreter["directory"]

        if (type(directory) is not str) or not Path(directory).is_absolute():
            raise ConfigurationError("Interpreter directory requires an explicit absolute container path")

        for table_name in ("policy", "transport"):
            if type(interpreter[table_name]) is not dict:
                raise ConfigurationError(t"Interpreter {table_name=} must be a TOML table")

        if "proxy_socket" in interpreter["transport"]:
            raise ConfigurationError("Interpreter proxy_socket is supplied by the shared route")
    elif ("interpreter" in document) or ("service" in document):
        raise ConfigurationError("Interpreter and service admission settings require execution to be enabled")

    return ProviderConfig(
        shared_project=shared_project,
        shared_gid=shared_gid,
        api=api,
        delivery_exchange_seconds=delivery["exchange_seconds"],
        delivery_retry_initial_seconds=delivery["retry_initial_seconds"],
        delivery_retry_max_seconds=delivery["retry_max_seconds"],
        hello=hello_policy,
        reporting=reporting,
        interpreter=interpreter,
        execution=execution,
        admission=admission,
        job_policy=job_policy,
    )


def _require_table(
    document: dict[str, object],
    name: str,
    required: Set[str],
    optional: Set[str] = frozenset(),
) -> dict[str, object]:
    value = document[name]

    if type(value) is not dict:
        raise ConfigurationError(t"Provider config table {name=} must be a table")

    _require_fields(name, value, required, optional)

    return value


def _require_fields(
    name: str,
    value: dict[str, object],
    required: Set[str],
    optional: Set[str] = frozenset(),
) -> None:
    actual = set(value)

    if (not (required <= actual)) or (actual - required - optional):
        message = t"Cannot load provider config {name=}:"
        missing_fields = tuple(sorted(required - actual))

        if missing_fields:
            message += t" missing required fields {missing_fields=}."

        unrecognized_field_count = len(actual - required - optional)

        if unrecognized_field_count:
            # Only known field names are safe to print: a mistyped TOML key
            # could itself be a pasted credential or other private value.
            allowed_fields = tuple(sorted(required | optional))

            message += t" {unrecognized_field_count=} fields are unrecognized; allowed fields are {allowed_fields=}."

        raise ConfigurationError(message)


def _require_positive_seconds(value: object, name: str) -> None:
    if (type(value) not in {int, float}) or not math.isfinite(value) or (value <= 0):
        raise ConfigurationError(t"Configuration setting {name=} must be positive finite seconds")
