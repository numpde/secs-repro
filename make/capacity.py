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
from secs_inference.provider.config import source_capacity
request = json.load(sys.stdin)
print(json.dumps(source_capacity(request['configuration'].encode('utf-8'), request['environment'])))
'''

NATIVE_CAPACITY_CHECK = '''import json, sys
from secs_inference.provider.worker_model import source_staging_bytes
from provider_core.deployment_capacity import require_source_capacity
from provider_core.deployment_errors import SourceCapacityRejected
from provider_core.diagnostics import failure_evidence, write_stderr
request = json.load(sys.stdin)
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

    launcher = command[:command.index('--')] if '--' in command else command
    positions = [index for index, word in enumerate(launcher) if word == option]

    if not (len(positions) == 1 and positions[0] + 1 < len(launcher)):
        raise ValueError(f'Cannot resolve preflight argument {option=}: {len(positions)=}, {len(launcher)=}.')

    return launcher[positions[0] + 1]


def _probe(runtime, image, program, payload):
    """Run a selected image without deployment mounts, credentials or networking."""
    command = runtime.docker + [
        'run', '--rm', '-i', '--pull', 'never', '--network', 'none', '--read-only',
        '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
        '--pids-limit', '32', '--cpus', '1', '--memory', '256m',
        '--tmpfs', '/tmp:rw,nosuid,nodev,noexec,size=16m',
        '--env', 'PROVIDER_CORE_IN_CONTAINER=1',  # machine-string: Docker requires the exact NAME=VALUE environment assignment.
        '--env', 'PYTHONDONTWRITEBYTECODE=1',  # machine-string: Docker requires the exact NAME=VALUE environment assignment.
        '--env', 'OPENBLAS_NUM_THREADS=1',  # machine-string: Docker requires the exact NAME=VALUE environment assignment.
        '--env', 'OMP_NUM_THREADS=1',  # machine-string: Docker requires the exact NAME=VALUE environment assignment.
        '--env', 'MKL_NUM_THREADS=1',  # machine-string: Docker requires the exact NAME=VALUE environment assignment.
        '--entrypoint', 'python', image, '-B', '-c', program,
    ]
    completed = runtime.run(command, input=payload, capture_output=True, text=True)

    return json.loads(completed.stdout)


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

    launcher = arguments[:arguments.index('--')]

    if not ('--source-cache' in launcher):
        raise ValueError('Source capacity preflight requires --source-cache on the selected runner')

    return _argument(arguments, '--scratch')


def check(runtime, rendered):
    """Require an explicit application declaration before any stop or startup.

    None is the application's positive declaration that it stages no Uploads.
    Missing hooks, malformed projections, unavailable images and failed probes
    propagate; none of them authorizes skipping the storage check.
    """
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
    projection = _probe(runtime, provider['image'], APPLICATION_PROJECTION,
                        json.dumps({'configuration': contents.decode('utf-8'), 'environment': markers}))

    if projection is None:
        return

    if not (isinstance(projection, dict) and set(projection) == {'service', 'retained_bytes', 'working_bytes'}):
        raise ValueError('Application source capacity declaration must select a service and retained/working byte counts')

    source = rendered['services'][projection['service']]
    scratch_path = _scratch_path(source)
    admitted = _probe(runtime, source['image'], NATIVE_CAPACITY_CHECK, json.dumps({
        'service': source,
        'scratch_path': scratch_path,
        'retained_bytes': projection['retained_bytes'],
        'working_bytes': projection['working_bytes'],
    }))

    if not (admitted is True):
        raise ValueError('Native source capacity probe did not confirm admission')
