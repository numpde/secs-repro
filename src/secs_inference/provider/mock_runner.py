"""Expose the explicitly model-less offering through the ordinary SDK host."""

import provider_core.scientific as sdk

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
    return MockRunner()
