"""Project checked container membership and retirement into deployment decisions."""

import argparse
from contextlib import ExitStack
import json
import os
import re
import stat
from pathlib import Path, PurePosixPath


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


def service_probe(rendered, role, image, prefix, application, mounts, *, entrypoint=None, environment_overrides=None):
    """Capture an offline configuration probe with explicit read-only data grants.

    The adapter selects the role, command and retained Compose volume bindings.
    All selected service configs/secrets remain file grants. Runtime network and
    orchestration are intentionally absent: the acquisition owner supplies an
    isolated one-off worker. Named volumes must be external, pre-inspected by
    the shell owner and mounted without image-to-volume population.
    """
    service = rendered['services'][role]

    supported = {
        'image',
        'user',
        'command',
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

        if binding.get('read_only') is not True:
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

            grants.extend(_probe_mount('bind', binding['source'], binding['target']))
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

            grants.extend(_probe_mount('volume', name, binding['target']))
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


def _probe_mount(kind, source, target):
    if not all(
        (isinstance(value, str) and value and (',' not in value) and ('\0' not in value))
        for value in (source, target)
    ):
        raise ValueError('Configuration probe mount names must be literal nonempty paths without comma or NUL')

    options = f'type={kind},src={source},dst={target},readonly'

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
