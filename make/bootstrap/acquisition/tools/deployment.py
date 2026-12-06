"""Project checked container membership and retirement into deployment decisions."""

import argparse
from contextlib import ExitStack
import json
import os
import re
import stat
from pathlib import Path, PurePosixPath
from typing import Any


def write_argv(path, arguments):
    """Write literal argv as NUL-separated bytes; the caller never evaluates text."""
    destination = Path(path)

    if not all((isinstance(value, str) and ("\0" not in value)) for value in arguments):
        raise ValueError("Deployment plan contains a non-text argument")

    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)

    with os.fdopen(descriptor, "wb") as stream:
        for value in arguments:
            stream.write(os.fsencode(value) + b"\0")


def inventory(root, project, inspect_path, output):
    root = str(Path(root).resolve(strict=True))

    # Docker emits one narrowly formatted JSON object per container. This file
    # intentionally excludes Config.Env and all other application secrets.
    containers = [json.loads(line) for line in Path(inspect_path).read_text().splitlines() if line]

    providers = []

    for container in containers:
        if (container["working_dir"] != root) or (container["project"] != project):
            raise ValueError(f"Cannot change deployment: container {container['id']} belongs to another checkout or project")

        if container["service"] == "provider":
            providers.append(container["id"])

    if len(providers) > 1:
        raise ValueError("Cannot change deployment: more than one provider is present")

    if containers and (not providers):
        raise RuntimeError("Cannot change deployment: workers remain but the provider is absent, so SDK retirement is unconfirmed; inspect the retained services")

    write_argv(output, providers)


def require_stopped(path):
    state = json.loads(Path(path).read_text())

    if (state["Running"] is not False) or (state["ExitCode"] != 0):
        raise RuntimeError(f"Provider retirement is unconfirmed: {state['Running']=}, {state['ExitCode']=}")


def _service_file_binding(rendered, role, container_path):
    """Map one container file to its unique, declared read-only host source.

    This only projects rendered Compose grants. It does not inspect host files,
    follow links, or grant access outside an existing configuration or bind.
    """
    context = f'Cannot resolve configuration for {role=}, {container_path=}'

    def absolute_path(value, description):
        if not isinstance(value, str):
            raise ValueError(f'{context}: {description} must be an absolute canonical path')

        parsed = PurePosixPath(value)

        if (
            not value.startswith('/') or
            value.startswith('//') or
            (str(parsed) != value) or
            ('..' in parsed.parts) or
            ('\\' in value) or
            any(
                ((ord(character) < 32) or (ord(character) == 127))
                for character in value
            )
        ):
            raise ValueError(f'{context}: {description} must be an absolute canonical path')

        return parsed

    requested = absolute_path(container_path, 'container path')

    try:
        service = rendered['services'][role]
    except (KeyError, TypeError) as cause:
        raise ValueError(f'{context}: the selected service is absent or malformed') from cause

    candidates = []

    for binding in service.get('configs', []):
        target = PurePosixPath(binding['target'])

        if target != requested:
            if target in requested.parents:
                raise ValueError(f'{context}: a configuration file covers a parent of the requested path')

            continue

        try:
            definition = rendered['configs'][binding['source']]
        except (KeyError, TypeError) as cause:
            raise ValueError(f'{context}: the configuration must name a file-backed definition') from cause

        if 'file' not in definition:
            raise ValueError(f'{context}: the configuration must be an ordinary file-backed grant')

        candidates.append((Path(absolute_path(definition['file'], 'configuration source')), None))

    for binding in service.get('volumes', []):
        target = PurePosixPath(binding['target'])

        if (target != requested) and (target not in requested.parents):
            continue

        if (binding.get('type') != 'bind') or (binding.get('read_only') is not True):
            raise ValueError(f'{context}: the covering mount must be an ordinary read-only host bind')

        source = absolute_path(binding.get('source'), 'bind source')

        suffix = requested.relative_to(target) if requested != target else None

        candidates.append((Path(source), suffix))

    for binding in service.get('secrets', []):
        target = PurePosixPath(binding['target'])

        if (target == requested) or (target in requested.parents):
            raise ValueError(f'{context}: secret grants are not configuration sources')

    temporary_mounts = service.get('tmpfs', [])

    for binding in temporary_mounts:
        target = PurePosixPath(binding.split(':', 1)[0])

        if (target == requested) or (target in requested.parents):
            raise ValueError(f'{context}: a temporary mount covers the requested file')

    if len(candidates) != 1:
        raise ValueError(f'{context}: expected one host source, found {len(candidates)}')

    return candidates[0]


def resolve_service_file(rendered, role, container_path):
    """Project the unique host path without inspecting or following host files."""
    (source, suffix) = _service_file_binding(rendered, role, container_path)

    return source / suffix if suffix is not None else source


def read_service_file(rendered, role, container_path, *, maximum_bytes):
    """Capture one bounded regular file inside its declared directory grant.

    A directory bind grants its own relative namespace. Keep its descriptor
    while opening suffix directories without links; a host symlink must not
    redirect capture outside the container's granted view.
    """
    context = f'Cannot capture configuration for {role=}, {container_path=}'

    if (type(maximum_bytes) is not int) or (maximum_bytes < 1):
        raise ValueError(f'{context}: maximum_bytes must be a positive integer')

    (source, suffix) = _service_file_binding(rendered, role, container_path)

    try:
        with ExitStack() as directories:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK

            if suffix is None:
                descriptor = os.open(source, flags)
            else:
                directory = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

                directories.callback(os.close, directory)

                for part in suffix.parts[:-1]:
                    directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)

                    directories.callback(os.close, directory)

                descriptor = os.open(suffix.name, flags, dir_fd=directory)

            with os.fdopen(descriptor, 'rb') as stream:
                metadata = os.fstat(stream.fileno())

                if not stat.S_ISREG(metadata.st_mode):
                    raise ValueError(f'{context}: the selected source is not a regular file')

                if metadata.st_size > maximum_bytes:
                    raise ValueError(f'{context}: source size {metadata.st_size} exceeds {maximum_bytes}')

                contents = stream.read(maximum_bytes + 1)

                if (len(contents) != metadata.st_size) or (len(contents) > maximum_bytes):
                    raise ValueError(f'{context}: source size changed or exceeds {maximum_bytes}')

                return contents
    except OSError as cause:
        raise ValueError(f'{context}: the selected source could not be read and closed') from cause


def service_probe(
    rendered: dict[str, Any],
    role: str,
    image: dict[str, Any],
    prefix: str | Path,
    application: list[str] | tuple[str, ...],
    mounts: list[dict[str, Any]],
    *,
    entrypoint: str | None = None,
    environment_overrides: dict[str, str] | None = None,
    include_devices: bool = False,
    readonly_mounts: bool = True,
) -> None:
    """Project one declared offline worker, with read-only configuration defaults.

    The adapter selects the role, command and retained Compose volume bindings.
    All selected service configs/secrets remain file grants. Runtime network and
    orchestration are intentionally absent: the acquisition owner supplies an
    isolated one-off worker. Named volumes must be external, pre-inspected by
    the shell owner and mounted without image-to-volume population.
    Scientific suites opt into their declared writable mounts/device requests;
    these grants are never inferred for configuration-only preflight.
    """
    service = rendered['services'][role]

    supported = {
        'image',
        'user',
        'command',
        'working_dir',
        'entrypoint',
        'init',
        'read_only',
        'cap_drop',
        'security_opt',
        'pids_limit',
        'cpus',
        'mem_limit',
        'memswap_limit',
        'shm_size',
        'ipc',
        'cgroup',
        'tmpfs',
        'group_add',
        'environment',
        'volumes',
        'configs',
        'secrets',
        'platform',
        'depends_on',
        'logging',
        'network_mode',
        'networks',
        'pull_policy',
        'stop_grace_period',
        'stop_signal',
        'restart',
        'labels',
        'healthcheck',
        'profiles',
        'stdin_open',
        'deploy',
    }

    unsupported = service.keys() - supported

    if unsupported:
        raise ValueError(f'Cannot project {role=} configuration probe: unrepresented settings {sorted(unsupported)=}')

    if not isinstance(application, (list, tuple)):
        raise TypeError('Configuration probe application must be a literal argument list')

    user = service.get('user') or image['user']

    if not isinstance(user, str) or (re.fullmatch(r'[0-9]+:[0-9]+', user) is None):
        raise ValueError(f'Cannot project {role=} configuration probe: select a numeric UID:GID')

    grants = []

    if 'deploy' in service:
        # Scientific suites explicitly retain device reservations. Configuration
        # probes do not silently acquire GPUs merely because a live role uses one.
        deployment_resources = service['deploy']

        if not (
            (include_devices) and
            (set(deployment_resources) == {'resources'}) and
            (set(deployment_resources['resources']) == {'reservations'}) and
            (set(deployment_resources['resources']['reservations']) == {'devices'})
        ):
            raise ValueError(f'Cannot project {role}: deployment resources require explicit scientific device admission')

        for device_request in deployment_resources['resources']['reservations']['devices']:
            if not (
                (set(device_request) == {'driver', 'device_ids', 'capabilities'}) and
                (device_request['driver'] == 'nvidia') and
                (device_request['capabilities'] == ['gpu']) and
                (device_request['device_ids'])
            ):
                raise ValueError(f'Cannot project {role}: declare explicit NVIDIA GPU device IDs and gpu capability')

            device_identifiers = device_request['device_ids']

            if not all(
                (isinstance(device_identifier, str) and re.fullmatch(r'[A-Za-z0-9_./-]+', device_identifier))
                for device_identifier in device_identifiers
            ):
                raise ValueError(f'Cannot project {role}: GPU device identifiers contain unsupported characters')

            grants.extend(['--gpus', '"device=' + ','.join(device_identifiers) + '"'])

    for (key, option) in (('init', '--init'), ('read_only', '--read-only')):
        if service.get(key):
            grants.append(option)

    for (key, option) in (
        ('cap_drop', '--cap-drop'),
        ('security_opt', '--security-opt'),
        ('tmpfs', '--tmpfs'),
        ('group_add', '--group-add'),
    ):
        for value in service.get(key, []):
            grants.extend([option, str(value)])

    for (key, option) in (
        ('pids_limit', '--pids-limit'),
        ('cpus', '--cpus'),
        ('mem_limit', '--memory'),
        ('memswap_limit', '--memory-swap'),
        ('shm_size', '--shm-size'),
        ('ipc', '--ipc'),
        ('cgroup', '--cgroupns'),
        ('platform', '--platform'),
        ('working_dir', '--workdir'),
    ):
        if key in service:
            grants.extend([option, str(service[key])])

    environment = service.get('environment', {}) | (environment_overrides or {})

    for (name, value) in environment.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise ValueError(f'Cannot project {role=} configuration probe: environment entries must be resolved strings')

        grants.extend(['--env', f'{name}={value}'])

    volumes = []

    for binding in mounts:
        if binding not in service.get('volumes', []):
            raise ValueError(f'Cannot project {role=} configuration probe: selected mount is not declared by that service')

        if readonly_mounts and (binding.get('read_only') is not True):
            raise ValueError(f'Cannot project {role=} configuration probe: selected mounts must be read-only')

        kind = binding['type']

        if kind == 'bind':
            if (
                (binding.keys() - {'type', 'source', 'target', 'read_only', 'bind'}) or
                (
                    set(binding.get('bind', {})) - {'create_host_path'}
                )
            ):
                raise ValueError(f'Cannot project {role=} configuration probe: unrepresented bind options')

            grants.extend(
                _probe_mount('bind', binding['source'], binding['target'], readonly=binding.get('read_only', False))
            )
        elif kind == 'volume':
            if (
                (binding.keys() - {'type', 'source', 'target', 'read_only', 'volume'}) or
                (
                    set(binding.get('volume', {})) - {'nocopy'}
                )
            ):
                raise ValueError(f'Cannot project {role=} configuration probe: unrepresented volume options')

            volume = rendered['volumes'][binding['source']]

            if volume.get('external') is not True:
                raise ValueError(f'Cannot project {role=} configuration probe: selected named volume must be externally provisioned')

            name = volume['name']

            grants.extend(_probe_mount('volume', name, binding['target'], readonly=binding.get('read_only', False)))
            volumes.append(name)
        else:
            raise ValueError(f'Cannot project {role=} configuration probe: unsupported mount {kind=}')

    for field in ('configs', 'secrets'):
        for binding in service.get(field, []):
            if binding.keys() - {'source', 'target'}:
                raise ValueError(f'Cannot project {role=} configuration probe: unrepresented {field=} binding options')

            definition = rendered[field][binding['source']]

            if (definition.keys() - {'name', 'file'}) or ('file' not in definition):
                raise ValueError(f'Cannot project {role=} configuration probe: {field=} must resolve to files')

            grants.extend(_probe_mount('bind', definition['file'], binding['target']))

    application_arguments = list(application)

    if entrypoint is not None:
        if not isinstance(entrypoint, str) or (not entrypoint):
            raise ValueError('Configuration probe entrypoint override must name one executable')

        grants.extend(['--entrypoint', entrypoint])
    elif service.get('entrypoint') is not None:
        selected_entrypoint = service['entrypoint']

        if not isinstance(selected_entrypoint, list):
            raise ValueError(f'Cannot project {role=} configuration probe: entrypoint must be a literal list')

        if selected_entrypoint:
            grants.extend(['--entrypoint', selected_entrypoint[0]])
            application_arguments = selected_entrypoint[1:] + application_arguments
        else:
            grants.extend(['--entrypoint', ''])

    prefix = Path(prefix)

    write_argv(prefix.with_suffix('.image'), [image['id']])
    write_argv(prefix.with_suffix('.options'), ['--container-user', user])
    write_argv(prefix.with_suffix('.grants'), grants)
    write_argv(prefix.with_suffix('.application'), application_arguments)
    write_argv(prefix.with_suffix('.volumes'), list(dict.fromkeys(volumes)))


def _launcher_option(*, launcher_arguments: object, option: str) -> str:
    """Read a launcher option without mistaking scientific child arguments for it."""

    if not (
        isinstance(launcher_arguments, list) and
        all(
            isinstance(launcher_argument, str)
            for launcher_argument in launcher_arguments
        )
    ):
        raise ValueError('Capacity preflight requires a literal Compose argument list')

    launcher = (
        launcher_arguments[: launcher_arguments.index('--')] if '--' in launcher_arguments else launcher_arguments
    )

    option_positions = [
        argument_index
        for (argument_index, launcher_argument) in enumerate(launcher)
        if launcher_argument == option
    ]

    if not ((len(option_positions) == 1) and ((option_positions[0] + 1) < len(launcher))):
        raise ValueError(f'Cannot prepare capacity preflight: launcher must supply {option} exactly once with its value')

    return launcher[option_positions[0] + 1]


def capacity_projection_request(
    rendered_deployment: dict[str, Any],
    *,
    environment_names: tuple[str, ...] = ()
) -> tuple[str, bytes]:
    """Capture provider policy and only the domain's declared environment markers.

    Resolve the existing read-only config grant, capture its bounded bytes, then
    pass those bytes to the installed application. The application owns Upload
    policy; this host helper neither parses that policy nor reserves capacity.
    """
    provider_service = rendered_deployment['services']['provider']
    container_path = _launcher_option(launcher_arguments=provider_service['command'], option='--config')
    configuration_bytes = read_service_file(rendered_deployment, 'provider', container_path, maximum_bytes=1048576)
    provider_environment = provider_service.get('environment', {})

    capacity_request = {
        'configuration': configuration_bytes.decode('utf-8'),
        'environment': {
            environment_name: provider_environment[environment_name]
            for environment_name in environment_names
            if environment_name in provider_environment
        },
    }

    return (provider_service['image'], json.dumps(capacity_request).encode('utf-8'))


def capacity_native_request(
    rendered_deployment: dict[str, Any],
    capacity_projection: object
) -> tuple[str, bytes] | None:
    """Bind application allowances to the selected runner's actual scratch grant.

    Only the application's explicit null means no source duty. Otherwise use
    its selected service and inspect launcher arguments before the child split;
    the installed SDK remains the sole capacity arithmetic owner.
    """

    if capacity_projection is None:
        return None

    if not (
        isinstance(capacity_projection, dict) and
        (set(capacity_projection) == {'service', 'retained_bytes', 'working_bytes'})
    ):
        raise ValueError('Application source capacity must select a service and retained/working byte counts')

    source_service = rendered_deployment['services'][capacity_projection['service']]
    runner_entrypoint = source_service.get('entrypoint') or []
    runner_command = source_service['command']

    if not (isinstance(runner_entrypoint, list) and isinstance(runner_command, list)):
        raise ValueError('Source capacity preflight requires literal runner entrypoint and command lists')

    launcher_arguments = runner_entrypoint + runner_command

    if not (
        all(
            isinstance(launcher_argument, str)
            for launcher_argument in launcher_arguments
        ) and
        ('--' in launcher_arguments)
    ):
        raise ValueError('Source capacity preflight requires the explicit runner/child -- separator')

    launcher = launcher_arguments[: launcher_arguments.index('--')]

    if not ('--source-cache' in launcher):
        raise ValueError('Source capacity preflight requires --source-cache on the selected runner')

    capacity_request = {
        'service': source_service,
        'scratch_path': _launcher_option(launcher_arguments=launcher_arguments, option='--scratch'),
        'retained_bytes': capacity_projection['retained_bytes'],
        'working_bytes': capacity_projection['working_bytes'],
    }

    return (source_service['image'], json.dumps(capacity_request).encode('utf-8'))


def observed_service_images(
    rendered_deployment: dict[str, Any],
    *,
    references_path: Path,
    image_facts_path: Path
) -> dict[str, dict[str, Any]]:
    """Join the ordered engine inspection to the services that requested it."""
    image_references = references_path.read_bytes().decode().split('\0')
    inspected_images = [json.loads(inspection_line) for inspection_line in image_facts_path.read_text().splitlines()]

    if image_references[-1] == '':
        image_references.pop()

    images_by_reference = dict(zip(image_references, inspected_images, strict=True))

    return {
        role_name: images_by_reference[service_definition['image']]
        for (role_name, service_definition) in rendered_deployment['services'].items()
        if service_definition['image'] in images_by_reference
    }


def capacity_probe(
    probe_prefix: str | Path,
    capacity_request: tuple[str, bytes] | None,
    application_program: str
) -> None:
    """Capture one private request for the existing offline deployment probe.

    Application adapters own the request bytes and Python program; this owner
    fixes their transport grants. The shell owns execution and retirement.
    """
    probe_prefix = Path(probe_prefix)

    if capacity_request is None:
        write_argv(probe_prefix.with_suffix('.image'), [])
        write_argv(probe_prefix.with_suffix('.volumes'), [])

        return

    (image_reference, request_bytes) = capacity_request
    request_path = probe_prefix.with_suffix('.json')
    request_mount = _probe_mount('bind', str(request_path), '/request.json')
    request_descriptor = os.open(request_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)

    with os.fdopen(request_descriptor, 'wb') as request_stream:
        request_stream.write(request_bytes)

    write_argv(probe_prefix.with_suffix('.image'), [image_reference])
    write_argv(probe_prefix.with_suffix('.options'), [])
    write_argv(probe_prefix.with_suffix('.volumes'), [])

    write_argv(
        probe_prefix.with_suffix('.grants'),
        [
            '--read-only',
            '--cap-drop',
            'ALL',
            '--security-opt',
            'no-new-privileges:true',
            '--pids-limit',
            '32',
            '--cpus',
            '1',
            '--memory',
            '256m',
            '--tmpfs',
            '/tmp:rw,nosuid,nodev,noexec,size=16m',
            '--env',
            'PROVIDER_CORE_IN_CONTAINER=1',
            '--env',
            'PYTHONDONTWRITEBYTECODE=1',
            '--env',
            'OPENBLAS_NUM_THREADS=1',
            '--env',
            'OMP_NUM_THREADS=1',
            '--env',
            'MKL_NUM_THREADS=1',
            *request_mount,
            '--entrypoint',
            'python',
        ],
    )

    write_argv(probe_prefix.with_suffix('.application'), ['-B', '-c', application_program, '/request.json'])


def _probe_mount(kind, source, target, *, readonly=True):
    if not all(
        (isinstance(value, str) and value and (',' not in value) and ('\0' not in value))
        for value in (source, target)
    ):
        raise ValueError('Configuration probe mount names must be literal nonempty paths without comma or NUL')

    options = f'type={kind},src={source},dst={target}'

    if readonly:
        options += ',readonly'

    if kind == 'volume':
        options += ',volume-nocopy'

    return ['--mount', options]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    members = commands.add_parser("inventory")

    members.add_argument("root")
    members.add_argument("rendered")
    members.add_argument("inspect")
    members.add_argument("output")
    stopped = commands.add_parser("require-stopped")

    stopped.add_argument("state")
    args = parser.parse_args()

    if args.action == "inventory":
        inventory(args.root, json.loads(Path(args.rendered).read_text())["name"], args.inspect, args.output)
    else:
        require_stopped(args.state)


if __name__ == "__main__":
    main()
