"""Share the SECS mode selection with the worker without importing the API client."""

from collections.abc import Mapping

from secs_inference.provider.configuration_error import ConfigurationError


def mock_flags(environment: Mapping[str, str]) -> tuple[bool, bool]:
    """Admit the same explicit execution mode in startup and preflight."""
    mock_index = environment.get('SECS_MOCK_INDEX', '0')
    mock_runner = environment.get('SECS_MOCK_RUNNER', '0')

    if (mock_index not in ('0', '1')) or (mock_runner not in ('0', '1')) or (mock_index == mock_runner == '1'):
        raise ConfigurationError('Cannot start SECS: mock index and mock runner must be 0 or 1 and cannot both be selected')

    return (mock_index == '1', mock_runner == '1')
