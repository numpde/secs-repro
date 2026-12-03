"""Project checked container membership and retirement into deployment decisions."""

import argparse
import json
import os
import re
from pathlib import Path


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
