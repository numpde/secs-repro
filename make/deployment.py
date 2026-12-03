"""Pure, bounded planning helpers for a direct Bash deployment owner."""

import argparse
import json
from pathlib import Path
import re

from make.bootstrap.acquisition.tools.deployment import service_probe, write_argv
from make.capacity import APPLICATION_PROJECTION, NATIVE_CAPACITY_CHECK, native_request, projection_request

def compose_argv(root, deployment):
    root = Path(root).resolve(strict=True)
    directory = root / 'deployments' / deployment
    if re.fullmatch(r'[a-z0-9][a-z0-9_-]*', deployment) is None or not directory.is_dir():
        raise ValueError(f'Cannot select {deployment=}: choose an existing deployment')
    return ['compose', '--project-directory', str(root), '--env-file', '/dev/null',
            '-f', str(root / 'compose/provider.yaml'),
            '-f', str(directory / 'compose.yaml'), '-f', str(directory / 'provider.yaml')]


def capacity_probe(prefix, request, program):
    """Grant the offline probe its one captured request, never the checkout."""
    prefix = Path(prefix)

    if request is None:
        write_argv(prefix.with_suffix('.image'), [])
        write_argv(prefix.with_suffix('.volumes'), [])

        return

    (image, contents) = request
    request_path = prefix.with_suffix('.json')

    with request_path.open('xb') as stream:
        stream.write(contents)

    write_argv(prefix.with_suffix('.image'), [image])
    write_argv(prefix.with_suffix('.options'), [])
    write_argv(prefix.with_suffix('.volumes'), [])

    write_argv(
        prefix.with_suffix('.grants'),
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
            '--mount',
            f'type=bind,src={request_path},dst=/request.json,readonly',
            '--entrypoint',
            'python',
        ],
    )

    write_argv(prefix.with_suffix('.application'), ['-B', '-c', program, '/request.json'])


def selected_roles(rendered):
    return ('provider', *rendered['services']['provider'].get('depends_on', {}))


def config_probes(rendered_path, image_facts_path, output):
    rendered = json.loads(Path(rendered_path).read_text())
    roles = selected_roles(rendered)
    facts = [json.loads(line) for line in Path(image_facts_path).read_text().splitlines()]
    if len(facts) != len(roles):
        raise ValueError('Cannot prepare configuration probes: selected image inspection is incomplete')
    images = dict(zip(roles, facts, strict=True))
    provider = rendered['services']['provider']
    mounts = [mount for mount in provider.get('volumes', []) if mount['type'] == 'bind']
    service_probe(rendered, 'provider', images['provider'], output / 'provider',
                  [*provider['command'], '--check-config'], mounts)
    if 'worker' in rendered['services']:
        worker = rendered['services']['worker']
        mounts = [mount for mount in worker.get('volumes', []) if mount['type'] == 'bind']
        environment = provider.get('environment', {})
        markers = {name: environment[name] for name in ('SECS_MOCK_INDEX', 'SECS_MOCK_RUNNER') if name in environment}
        service_probe(rendered, 'worker', images['worker'], output / 'worker',
                      ['-I', '-c', 'from secs_inference.provider.worker_model import check_configuration; check_configuration()'],
                      mounts, entrypoint='python', environment_overrides=markers)


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    compose = commands.add_parser("compose-argv")

    compose.add_argument("root")
    compose.add_argument("deployment")
    compose.add_argument("output")
    for action in ('projection', 'native', 'images'):
        phase = commands.add_parser(action)

        phase.add_argument('rendered', type=Path)
        phase.add_argument('output', type=Path)

        if action == 'native':
            phase.add_argument('projection', type=Path)

    config = commands.add_parser('config-probe')

    config.add_argument('rendered', type=Path)
    config.add_argument('image_facts', type=Path)
    config.add_argument('output', type=Path)
    check = commands.add_parser('require-capacity')

    check.add_argument('result', type=Path)
    args = parser.parse_args()

    if args.action == "compose-argv":
        write_argv(
            args.output,
            compose_argv(args.root, args.deployment),
        )
    elif args.action == 'require-capacity':
        if json.loads(args.result.read_text()) is not True:
            raise ValueError('Native source capacity probe did not confirm admission')
    elif args.action == 'config-probe':
        config_probes(args.rendered, args.image_facts, args.output)
    else:
        rendered = json.loads(args.rendered.read_text())

        if args.action == 'projection':
            capacity_probe(args.output, projection_request(rendered), APPLICATION_PROJECTION)
        elif args.action == 'native':
            capacity_probe(
                args.output,
                native_request(rendered, json.loads(args.projection.read_text())),
                NATIVE_CAPACITY_CHECK
            )
        else:
            write_argv(
                args.output,
                [
                    rendered['services'][role]['image']
                    for role in selected_roles(rendered)
                ],
            )


if __name__ == "__main__":
    main()
