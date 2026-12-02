"""Expose the explicitly model-less offering through the ordinary SDK host."""

from pathlib import Path
import tomllib

import provider_core.scientific as sdk
from provider_core.startup_file import read_startup_file
from secs_inference.provider.configuration_error import ConfigurationError

from secs_inference.provider.result_codec import ResultCodec


RESULT_SCHEMA_ID = "secs.mock_runner.result.v1"
MESSAGE = "MOCK RUNNER: no model or scientific analysis was run."


class MockRunner(sdk.Contribution):
    """Return marked deployment-check results without acquiring scientific assets."""

    @sdk.operation(result_codec=ResultCodec(RESULT_SCHEMA_ID))
    def run(self) -> dict:
        return {"schema_id": RESULT_SCHEMA_ID, "mock_runner": True, "message": MESSAGE}


def construct(*, startup: dict) -> MockRunner:
    """Construct the selected mock offering inside the SDK scientific worker."""
    raw = read_startup_file(Path("/run/config/worker/worker.toml"), maximum_bytes=65536)
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ConfigurationError("Worker configuration must be UTF-8 text with valid TOML syntax") from error
    if set(document) != {"mock_runner", "device"} or document["mock_runner"] is not True or document["device"] != "cpu":
        raise ConfigurationError("The mock runner contribution requires only its selected CPU mock settings")
    return MockRunner()
