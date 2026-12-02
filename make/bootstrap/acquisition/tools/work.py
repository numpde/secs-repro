"""Own dated operation records, output suggestions, retention and checkout leases."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta

RUN_NAME = re.compile(r'[0-9]{8}-[0-9]{6}-[0-9]{6}_[a-z][a-z0-9-]*(\.in-progress|\.failed)?')


class NoRetainedOutput(LookupError):
    """The requested scope has no success; retained records were read intact."""


@contextmanager
def run_lock(root):
    parent = root / 'tmp'
    parent.mkdir(mode=0o755, exist_ok=True)
    descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        metadata = os.fstat(descriptor)
        if metadata.st_uid != os.getuid() or metadata.st_mode & 0o022:
            raise ValueError(f'Cannot coordinate runs in {parent=}: only the operator may replace its run directories')
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield parent
    finally:
        os.close(descriptor)


def write_record(path, value):
    temporary = path.with_suffix(path.suffix + '.pending')
    with temporary.open('x') as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(value, stream, sort_keys=True)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def read_record(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor) as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_size > 65536:
            raise ValueError(f'Cannot read run record {path=}: it must be a bounded operator-owned regular file')
        return json.load(stream)


def allocate_run(root, operation, request, output):
    """Capture the request before effects; the existing operation owns retirement."""
    if re.fullmatch(r'[a-z][a-z0-9-]*', operation) is None or Path(output).name != output or not output.endswith('.json'):
        raise ValueError('Cannot begin a run: select a hyphenated operation name and a local JSON output filename')
    with run_lock(root) as parent:
        name = datetime.now(UTC).strftime('%Y%m%d-%H%M%S-%f_') + operation
        for suffix in ('', '.in-progress', '.failed'):
            existing = parent / (name + suffix)
            if existing.exists() or existing.is_symlink():
                raise FileExistsError(f'Cannot begin run {name=}: that timestamp is already allocated')
        directory = parent / (name + '.in-progress')
        directory.mkdir(mode=0o755)
        (directory / 'inputs').mkdir(mode=0o755)
        (directory / 'logs').mkdir(mode=0o700)
        write_record(directory / 'inputs/request.json', request | {'operation': operation, 'output': output})
    return directory


def complete_run(root, directory, facts, outcome):
    """The caller must establish terminal effects before requesting publication."""
    if outcome not in ('success', 'failure'):
        raise ValueError('Cannot publish a run without an established success or failure outcome')
    with run_lock(root) as parent:
        if directory.parent != parent or RUN_NAME.fullmatch(directory.name) is None or not directory.name.endswith('.in-progress'):
            raise ValueError(f'Cannot publish run {directory=}: select this checkout\'s unfinished run')
        for path in (directory, directory / 'inputs'):
            metadata = path.lstat()
            if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o022:
                raise ValueError(f'Cannot publish run {directory=}: its directories must be operator-controlled')
        request = read_record(directory / 'inputs/request.json')
        output = request['output']
        if Path(output).name != output or not output.endswith('.json'):
            raise ValueError(f'Cannot publish run {directory=}: its output must name a local JSON file')
        if facts is None:
            if request['operation'] == 'build':
                raise ValueError('Cannot complete an image build from JSON alone: publish its builder IID receipt')
            facts = read_record(directory / output)
        write_record(directory / output, facts | {'outcome': outcome, 'completed_at': datetime.now(UTC).isoformat()})
        name = directory.name.removesuffix('.in-progress') + ('.failed' if outcome == 'failure' else '')
        target = parent / name
        if target.exists() or target.is_symlink():
            raise FileExistsError(f'Cannot publish run {name=}: its terminal directory already exists')
        directory.rename(target)
    clean_runs(root)


@contextmanager
def retained_run(root, operation, request, output):
    """Publish only after the owning command returns with its real output."""
    directory = allocate_run(root, operation, request, output)
    # Exceptions retain the unfinished directory: a client error alone cannot
    # establish whether the engine has finished consuming these inputs.
    yield directory
    complete_run(root, directory, read_record(directory / output), 'success')


def read_image_id(receipt):
    """Admit one exact builder IID for publication and image-retirement protection."""
    descriptor = os.open(receipt, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_size > 80:
            raise ValueError(f'Cannot read image ID: {receipt=} must be a bounded operator-owned IID receipt')
        raw = stream.read(81)
    if re.fullmatch(rb'sha256:[0-9a-f]{64}\n?', raw) is None:
        raise ValueError(f'Cannot read image ID: {receipt=} must contain one image ID with at most one terminating newline')
    return raw.removesuffix(b'\n').decode('ascii')


def publish_images(root, directory, receipt, tags):
    """Record the builder's IID receipt and original tags, never mutable tag lookup."""
    request = read_record(directory / 'inputs/request.json')
    if (request['operation'], request['output']) != ('build', 'images.json'):
        raise ValueError('Cannot publish image run: select a build run declaring images.json')
    inputs_directory = directory / 'inputs'
    if not receipt.resolve(strict=True).is_relative_to(inputs_directory):
        raise ValueError(f'Cannot publish image run: its IID receipt must belong to {inputs_directory=}')
    if tags is None:
        raise ValueError('Cannot publish image run without its original tags')
    identity = read_image_id(receipt)
    complete_run(root, directory, {'images': [{'id': identity, 'tag': tag} for tag in (tags or [None])]}, 'success')


def run_snapshot(parent):
    """Admit the owned run family before deriving selection or deletion rights."""
    entries = {}
    latest = {}
    protected = set()
    for directory in sorted(parent.iterdir()):
        if RUN_NAME.fullmatch(directory.name) is None:
            continue  # Older layouts are outside this owner's deletion authority.
        metadata = directory.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o022:
            raise ValueError(f'Cannot inspect run {directory=}: it must be a real operator-owned directory')
        for child in ('inputs', 'logs'):
            metadata = (directory / child).lstat()
            if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o022:
                raise ValueError(f'Cannot inspect run {directory=}: {child=} must be a real operator-owned directory')
        request = read_record(directory / 'inputs/request.json')
        output = request['output']
        if Path(output).name != output or not output.endswith('.json'):
            raise ValueError(f'Cannot inspect run {directory=}: its output must name a local JSON file')
        dependencies = request['dependencies']
        if type(dependencies) is not list or any(type(name) is not str for name in dependencies):
            raise ValueError(f'Cannot inspect run {directory=}: dependency references must be directory names')
        completed = None
        facts = None
        if directory.name.endswith('.in-progress'):
            protected.add(directory.name)
        else:
            facts = read_record(directory / output)
            completed = datetime.fromisoformat(facts['completed_at'])
            if completed.utcoffset() != timedelta(0):
                raise ValueError(f'Cannot inspect run {directory=}: completion time must be UTC')
            expected = 'failure' if directory.name.endswith('.failed') else 'success'
            if facts['outcome'] != expected:
                raise ValueError(f'Cannot inspect run {directory=}: directory state contradicts its output')
            if expected == 'success':
                scope = (request['operation'], request['engine'], request['profile'])
                candidate = (completed, directory.name)
                if scope not in latest or candidate > latest[scope]:
                    latest[scope] = candidate
        entries[directory.name] = (directory, request, facts, completed)
    protected.update(name for _completed, name in latest.values())
    pending = list(protected)
    while pending:
        name = pending.pop()
        for dependency in entries[name][1]['dependencies']:
            if dependency not in entries:
                raise ValueError(f'Cannot clean runs: {name=} requires missing run {dependency=}')
            if dependency not in protected:
                protected.add(dependency)
                pending.append(dependency)
    return entries, protected



def require_settled_engine_runs(root, engine):
    """The caller holds the checkout image lease; native owners settle runs.

    An unfinished run can outlive its client and may still own engine resources.
    Neither an absent IID nor a readable one establishes retirement.
    """
    with run_lock(root) as parent:
        entries, _protected = run_snapshot(parent)
        for directory, request, facts, _completed in entries.values():
            if request['engine'] in (None, engine) and facts is None:
                raise RuntimeError(
                    f'Cannot retire images on {engine=}: operation {directory=} is unfinished; '
                    'the original operation owner must establish settlement before image cleanup'
                )


def successful_requests(root):
    with run_lock(root) as parent:
        entries, _protected = run_snapshot(parent)
        successes = [entry for entry in entries.values() if entry[2] is not None and entry[2]['outcome'] == 'success'
                     and entry[1]['operation'] in ('build', 'prepare', 'lock', 'acquire', 'check')]
        return [request for _directory, request, _facts, _completed in
                sorted(successes, key=lambda entry: (entry[3], entry[0].name), reverse=True)]


def recent_profiles(root):
    return list(dict.fromkeys(request['profile'] for request in successful_requests(root)))


def recent_wheelhouses(root):
    """Suggest only cache paths captured by successful operations, never secrets."""
    return list(dict.fromkeys(request['wheelhouse'] for request in successful_requests(root)
                              if 'wheelhouse' in request))[:5]


def latest_output(root, operation, engine, profile):
    """Read the newest completed output in one scope while cleanup is excluded."""
    with run_lock(root) as parent:
        entries, _protected = run_snapshot(parent)
        candidates = [entry for entry in entries.values()
                      if entry[2] is not None and entry[2]['outcome'] == 'success'
                      and (entry[1]['operation'], entry[1]['engine'], entry[1]['profile']) == (operation, engine, profile)]
        if not candidates:
            raise NoRetainedOutput(f'Cannot select {operation=} output for {profile=} on {engine=}: no successful retained run exists')
        directory, request, facts, _completed = max(candidates, key=lambda entry: (entry[3], entry[0].name))
        return directory / request['output'], facts


def clean_runs(root, *, now=None):
    """Bound completed payloads; preserve current, unfinished and required runs."""
    now = datetime.now(UTC) if now is None else now
    if now.utcoffset() != timedelta(0):
        raise ValueError('Cannot clean runs: retention requires an explicit UTC time')
    with run_lock(root) as parent:
        entries, protected = run_snapshot(parent)
        for directory, _request, _facts, completed in entries.values():
            if completed is not None and completed > now:
                raise ValueError(f'Cannot clean run {directory=}: its completion time is in the future')
        for name, (directory, _request, _facts, completed) in entries.items():
            if name in protected:
                continue
            age = now - completed
            if age >= timedelta(days=30):
                shutil.rmtree(directory)
            elif age >= timedelta(days=7):
                for path in (directory / 'inputs').iterdir():
                    if path.name != 'request.json':
                        if path.is_dir() and not path.is_symlink():
                            shutil.rmtree(path)
                        else:
                            path.unlink()


def timer_units(root):
    """Bind the daily filesystem owner to this exact checkout, without an engine."""
    identity = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:20]
    stem = 'provider-tmp-' + identity

    def quoted(value):
        if any(ord(character) < 32 for character in value):
            raise ValueError('Cannot schedule cleanup: unit arguments must not contain control characters')
        return '"' + value.replace('%', '%%').replace('\\', '\\\\').replace('"', '\\"').replace('$', '$$') + '"'

    command = quoted(sys.executable) + ' -B ' + quoted(str(Path(__file__).resolve())) + ' --root ' + quoted(str(root.resolve())) + ' clean'
    service = '[Unit]\nDescription=Clean completed provider runs\n[Service]\nType=oneshot\nExecStart=' + command + '\n'
    timer = '[Unit]\nDescription=Daily provider run cleanup\n[Timer]\nOnCalendar=daily\nPersistent=true\nUnit=' + stem + '.service\n[Install]\nWantedBy=timers.target\n'
    return {stem + '.service': service, stem + '.timer': timer}


def install_timer(root):
    directory = Path.home()
    for name in ('.config', 'systemd', 'user'):
        directory /= name
        directory.mkdir(mode=0o700, exist_ok=True)
        metadata = directory.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o022:
            raise ValueError(f'Cannot install cleanup timer: {directory=} must be a real operator-owned directory')
    units = timer_units(root)
    for name, content in units.items():
        path = directory / name
        if path.exists() or path.is_symlink():
            metadata = path.lstat()
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o022 or path.read_text() != content:
                raise FileExistsError(f'Cannot install cleanup timer: {path=} is not an operator-controlled copy of the reviewed unit')
    for name, content in units.items():
        path = directory / name
        if not path.exists():
            with path.open('x') as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(content)
    subprocess.run(['systemctl', '--user', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', '--user', 'enable', '--now', next(name for name in units if name.endswith('.timer'))], check=True)


@contextmanager
def checkout_image_lease(root: Path, *, exclusive: bool):
    """Keep build publication apart from deployment, using the existing root inode."""
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("Cannot change checkout images or services: another build or deployment is active; retry after it finishes") from error
        yield
    finally:
        os.close(descriptor)


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    commands = parser.add_subparsers(dest='action', required=True)
    for action in ('profiles', 'wheelhouses', 'clean', 'timer-install'):
        commands.add_parser(action)
    begin = commands.add_parser('begin')
    begin.add_argument('--operation', required=True)
    begin.add_argument('--profile', required=True)
    begin.add_argument('--engine', required=True)
    begin.add_argument('--output', required=True)
    begin.add_argument('--revision', required=True)
    begin.add_argument('--wheelhouse')
    output = commands.add_parser('output')
    output.add_argument('--operation', required=True)
    output.add_argument('--engine', required=True)
    output.add_argument('--profile', required=True)
    publish = commands.add_parser('publish')
    publish.add_argument('directory', type=Path)
    publish.add_argument('--image-id-file', type=Path, required=True)
    tags = publish.add_mutually_exclusive_group(required=True)
    tags.add_argument('--tag', action='append')
    tags.add_argument('--untagged', action='store_true')
    completion = commands.add_parser('complete')
    completion.add_argument('directory', type=Path)
    failure = commands.add_parser('fail')
    failure.add_argument('directory', type=Path)
    failure.add_argument('--exit-status', type=int, required=True)
    args = parser.parse_args()
    action = args.action
    root = args.root.resolve(strict=True)
    if action == 'profiles':
        for profile in recent_profiles(root):
            print(profile)
    elif action == 'wheelhouses':
        for wheelhouse in recent_wheelhouses(root):
            print(wheelhouse)
    elif action == 'clean':
        clean_runs(root)
    elif action == 'timer-install':
        install_timer(root)
    elif action == 'begin':
        if re.fullmatch(r'[0-9a-f]{40}', args.revision) is None:
            raise ValueError('Cannot begin a run: revision must be the owner\'s captured 40-digit Git commit ID')
        request = {'profile': args.profile, 'engine': args.engine, 'revision': args.revision, 'dependencies': []}
        if args.wheelhouse is not None:
            request['wheelhouse'] = args.wheelhouse
        print(allocate_run(root, args.operation, request, args.output))
    elif action == 'output':
        path, _facts = latest_output(root, args.operation, args.engine, args.profile)
        print(path)
    elif action == 'publish':
        publish_images(root, args.directory, args.image_id_file, [] if args.untagged else args.tag)
    elif action == 'complete':
        complete_run(root, args.directory, None, 'success')
    else:
        if not 1 <= args.exit_status <= 255:
            raise ValueError('Cannot publish a failed run: exit status must be between 1 and 255')
        complete_run(root, args.directory, {'exit_status': args.exit_status}, 'failure')
