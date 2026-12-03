"""Check source storage in the selected images before changing a deployment.

The host only resolves rendered bindings and moves bounded input between two
offline probes. The application owns Upload policy, the native reader owns its
parser allowance, and the SDK checks those facts against Compose capacity.
"""

import json
from pathlib import Path


# Bound preflight transport independently of the application's startup reader.
MAXIMUM_CONFIGURATION_BYTES = 1048576

APPLICATION_PROJECTION = '''import json, sys
from pathlib import Path
from secs_inference.provider.config import source_capacity
request = json.loads(Path(sys.argv[1]).read_text())
print(json.dumps(source_capacity(request['configuration'].encode('utf-8'), request['environment'])))
'''

NATIVE_CAPACITY_CHECK = '''import json, sys
from pathlib import Path
from secs_inference.provider.worker_model import source_staging_bytes
from provider_core.deployment_capacity import require_source_capacity
from provider_core.deployment_errors import SourceCapacityRejected
from provider_core.diagnostics import failure_evidence, write_stderr
request = json.loads(Path(sys.argv[1]).read_text())
try:
    require_source_capacity(
        request['service'],
        scratch_path=request['scratch_path'],
        retained_bytes=request['retained_bytes'],
        staging_bytes=source_staging_bytes(),
        working_bytes=request['working_bytes'],
    )
except SourceCapacityRejected as error:
    write_stderr(json.dumps({
        'operation': 'check source deployment capacity',
        'failure': failure_evidence(error, secrets=()),
    }).encode())
    raise SystemExit(2) from None
print('true')
'''


def _argument(command, option):
    """Resolve one literal launcher option, excluding the scientific child argv."""

    if not (isinstance(command, list) and all(isinstance(word, str) for word in command)):
        raise ValueError('Capacity preflight requires a literal Compose command list')

    launcher = command[: command.index('--')] if '--' in command else command
    positions = [index for (index, word) in enumerate(launcher) if word == option]

    if not ((len(positions) == 1) and ((positions[0] + 1) < len(launcher))):
        raise ValueError(f'Cannot resolve preflight argument {option=}: {len(positions)=}, {len(launcher)=}.')

    return launcher[positions[0] + 1]


def _scratch_path(service):
    """Bind the allowance to an explicitly enabled runner, before its child argv."""
    command = service['command']
    entrypoint = service.get('entrypoint') or []

    if not (isinstance(command, list) and all(isinstance(word, str) for word in command)):
        raise ValueError('Source capacity preflight requires a literal runner command')

    if not (isinstance(entrypoint, list) and all(isinstance(word, str) for word in entrypoint)):
        raise ValueError('Source capacity preflight requires a literal runner entrypoint')

    arguments = entrypoint + command

    if not ('--' in arguments):
        raise ValueError('Source capacity preflight requires the explicit runner/child -- separator')

    launcher = arguments[: arguments.index('--')]

    if not ('--source-cache' in launcher):
        raise ValueError('Source capacity preflight requires --source-cache on the selected runner')

    return _argument(arguments, '--scratch')


def projection_request(rendered):
    """Capture bounded configuration for the selected application's offline probe."""
    provider = rendered['services']['provider']
    container_path = _argument(provider['command'], '--config')
    bindings = [binding for binding in provider.get('configs', ()) if binding.get('target') == container_path]

    if not (len(bindings) == 1):
        raise ValueError('Capacity preflight requires one rendered provider configuration binding')

    configuration = Path(rendered['configs'][bindings[0]['source']]['file'])

    with configuration.open('rb') as stream:
        contents = stream.read(MAXIMUM_CONFIGURATION_BYTES + 1)

    if not (len(contents) <= MAXIMUM_CONFIGURATION_BYTES):
        raise ValueError(f'Provider configuration exceeds the preflight transport limit: {len(contents)=}, {MAXIMUM_CONFIGURATION_BYTES=}.')

    environment = provider.get('environment', {})
    markers = {name: environment[name] for name in ('SECS_MOCK_INDEX', 'SECS_MOCK_RUNNER') if name in environment}
    request = {'configuration': contents.decode('utf-8'), 'environment': markers}
    return provider['image'], json.dumps(request).encode('utf-8')


def native_request(rendered, projection):
    """Bind the application's source allowance to its actual selected runner.

    Only an explicit null declaration skips the native capacity check. Failed
    probes and malformed declarations never authorize service replacement.
    """
    if projection is None:
        return

    if not (isinstance(projection, dict) and (set(projection) == {'service', 'retained_bytes', 'working_bytes'})):
        raise ValueError('Application source capacity declaration must select a service and retained/working byte counts')

    source = rendered['services'][projection['service']]
    scratch_path = _scratch_path(source)

    request = {
        'service': source,
        'scratch_path': scratch_path,
        'retained_bytes': projection['retained_bytes'],
        'working_bytes': projection['working_bytes'],
    }
    return source['image'], json.dumps(request).encode('utf-8')
