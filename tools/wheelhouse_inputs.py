"""Capture dependency declarations and map verified wheels into build contexts."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tempfile


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def capture(repository, pool, stage, profile, *, locking=False):
    pin = json.loads((repository / 'builds/wheelhouse-release.json').read_text())
    tool = stage / 'wheelhouse.pyz'
    shutil.copyfile(pool / pin['name'], tool)
    if digest(tool) != pin['sha256']:
        raise ValueError('Cannot run Wheelhouse: captured tool differs from builds/wheelhouse-release.json')
    project = stage / 'pyproject.toml'
    shutil.copyfile(repository / 'builds' / profile / 'pyproject.toml', project)
    if not locking:
        lock = stage / 'wheelhouse.lock'
        shutil.copyfile(repository / 'builds' / profile / 'wheelhouse.lock', lock)
        if json.loads(lock.read_text()).get('project-sha256') != digest(project):
            raise ValueError(f'Cannot use {profile}: its dependency declaration changed; run make wheelhouse/lock PROFILE={profile}')


def publish(stage, destination):
    lock = json.loads((stage / 'output/wheelhouse.lock').read_text())
    lock['project-sha256'] = digest(stage / 'pyproject.toml')
    target = destination / 'wheelhouse.lock'
    with tempfile.NamedTemporaryFile(mode='w', dir=destination, prefix='.wheelhouse-', delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(json.dumps(lock, indent=2, sort_keys=True) + '\n')
            output.close()
            temporary.chmod(0o644)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)


def map_artifacts(stage, role):
    checked = json.loads((stage / 'checked.json').read_text())
    entries = checked['artifact_entries']
    mapping = {'artifacts': [{'source_path': item['source_path'], 'sha256': item['sha256'],
                             'destination': '/' + role + '_wheels/' + item['filename']}
                            for item in entries]}
    (stage / 'destinations.json').write_text(json.dumps(mapping))
    manifest = []
    for item in entries:
        if Path(item['source_path']) != Path('/pool') / item['filename']:
            raise ValueError(f'Cannot export wheel outside the selected pool: {item["source_path"]}')
        manifest.append({'filename': item['filename'], 'sha256': item['sha256'],
                         'directory': role + '_wheels'})
    print(json.dumps(manifest, sort_keys=True))


def test_inputs(stage, repository):
    sources = [(repository / 'tests/input/Dockerfile', 'tests/input/Dockerfile'),
               (stage / 'provider.lock', 'requirements/provider.lock')]
    entries = [{'path': str(path), 'destination': destination, 'sha256': digest(path),
                'executable': False} for path, destination in sources]
    (stage / 'sources.json').write_text(json.dumps(entries))
    shutil.copyfile(stage / 'provider.json', stage / 'manifest.json')


def build_context(stage, pool):
    sources = json.loads((stage / 'sources.json').read_text())
    manifest = json.loads((stage / 'manifest.json').read_text())
    sources.extend({'path': str(pool / item['filename']),
                    'destination': item['directory'] + '/' + item['filename'],
                    'sha256': item['sha256'], 'executable': False} for item in manifest)
    (stage / 'context.json').write_text(json.dumps(sources, sort_keys=True))
    return hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('capture', 'publish', 'map', 'context', 'test-inputs'))
    parser.add_argument('stage', type=Path)
    parser.add_argument('--repository', type=Path)
    parser.add_argument('--pool', type=Path)
    parser.add_argument('--profile')
    parser.add_argument('--role')
    parser.add_argument('--locking', action='store_true')
    args = parser.parse_args()
    if args.action == 'capture':
        capture(args.repository, args.pool, args.stage, args.profile, locking=args.locking)
    elif args.action == 'publish':
        publish(args.stage, args.repository / 'builds' / args.profile)
    elif args.action == 'test-inputs':
        test_inputs(args.stage, args.repository)
    elif args.action == 'context':
        print(build_context(args.stage, args.pool))
    else:
        map_artifacts(args.stage, args.role)
