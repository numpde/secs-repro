"""Own dated operation records, output suggestions, retention and checkout leases."""

from contextlib import contextmanager
from collections.abc import Iterator
from typing import Any, NoReturn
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

        if (metadata.st_uid != os.getuid()) or (metadata.st_mode & 0o022):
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


def read_record(path: Path) -> Any:
    """Read operator-owned JSON; its producing operation owns content and size."""

    record_fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)

    with os.fdopen(record_fd) as record_file:
        record_metadata = os.fstat(record_file.fileno())

        if not (stat.S_ISREG(record_metadata.st_mode) and (record_metadata.st_uid == os.getuid())):
            raise ValueError(f'Cannot read run record {path=}: it must be an operator-owned regular file')

        return json.load(record_file)


def allocate_run(root, operation, request, output):
    """Capture the request before effects; the existing operation owns retirement."""

    if (
        (re.fullmatch(r'[a-z][a-z0-9-]*', operation) is None) or
        (Path(output).name != output) or
        not output.endswith('.json')
    ):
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


def complete_run(root: Path, directory: Path, facts: dict[str, Any] | None, outcome: str) -> Path:
    """The caller must establish terminal effects before requesting publication."""

    if outcome not in ('success', 'failure'):
        raise ValueError('Cannot publish a run without an established success or failure outcome')

    with run_lock(root) as parent:
        if (
            (directory.parent != parent) or
            (RUN_NAME.fullmatch(directory.name) is None) or
            not directory.name.endswith('.in-progress')
        ):
            raise ValueError(f'Cannot publish run {directory=}: select this checkout\'s unfinished run')

        for path in (directory, directory / 'inputs'):
            metadata = path.lstat()

            if not stat.S_ISDIR(metadata.st_mode) or (metadata.st_uid != os.getuid()) or (metadata.st_mode & 0o022):
                raise ValueError(f'Cannot publish run {directory=}: its directories must be operator-controlled')

        request = read_record(directory / 'inputs/request.json')
        output = request['output']

        if (Path(output).name != output) or not output.endswith('.json'):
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

    try:
        clean_runs(root)
    except BaseException as cleanup_failure:
        cleanup_failure.add_note(f"Run outcome is published at {target}; retention cleanup failed.")
        raise

    return target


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

        if not stat.S_ISREG(metadata.st_mode) or (metadata.st_uid != os.getuid()) or (metadata.st_size > 80):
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

        if not stat.S_ISDIR(metadata.st_mode) or (metadata.st_uid != os.getuid()) or (metadata.st_mode & 0o022):
            raise ValueError(f'Cannot inspect run {directory=}: it must be a real operator-owned directory')

        for child in ('inputs', 'logs'):
            metadata = (directory / child).lstat()

            if not stat.S_ISDIR(metadata.st_mode) or (metadata.st_uid != os.getuid()) or (metadata.st_mode & 0o022):
                raise ValueError(f'Cannot inspect run {directory=}: {child=} must be a real operator-owned directory')

        request = read_record(directory / 'inputs/request.json')
        output = request['output']

        if (Path(output).name != output) or not output.endswith('.json'):
            raise ValueError(f'Cannot inspect run {directory=}: its output must name a local JSON file')

        dependencies = request['dependencies']

        if (type(dependencies) is not list) or any((type(name) is not str) for name in dependencies):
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

                if (scope not in latest) or (candidate > latest[scope]):
                    latest[scope] = candidate

        entries[directory.name] = (directory, request, facts, completed)

    protected.update(name for (_completed, name) in latest.values())
    pending = list(protected)

    while pending:
        name = pending.pop()

        for dependency in entries[name][1]['dependencies']:
            if dependency not in entries:
                raise ValueError(f'Cannot clean runs: {name=} requires missing run {dependency=}')

            if dependency not in protected:
                protected.add(dependency)
                pending.append(dependency)

    return (entries, protected)


def require_settled_engine_runs(root: Path, engine: str, *, retirement_run: Path | None = None) -> None:
    """The caller holds the checkout image lease; native owners settle runs.

    An unfinished run can outlive its client and may still own engine resources.
    Neither an absent IID nor a readable one establishes retirement.
    A retirement lane excludes its own newly allocated record, not other work.
    """

    with run_lock(root) as parent:
        (entries, _protected) = run_snapshot(parent)

        for (directory, request, facts, _completed) in entries.values():
            if (directory != retirement_run) and (request['engine'] in (None, engine)) and (facts is None):
                raise RuntimeError(f'Cannot retire images on {engine!r}: {directory} is unfinished')


def successful_requests(root):
    with run_lock(root) as parent:
        (entries, _protected) = run_snapshot(parent)

        successes = [
            entry
            for entry in entries.values()
            if
            (entry[2] is not None) and
            (entry[2]['outcome'] == 'success') and
            (entry[1]['operation'] in ('build', 'prepare', 'lock', 'acquire', 'check'))
        ]

        return [
            request
            for (_directory, request, _facts, _completed) in sorted(
                successes,
                key=lambda entry: (entry[3], entry[0].name),
                reverse=True
            )
        ]


def recent_profiles(root):
    return list(dict.fromkeys(request['profile'] for request in successful_requests(root)))


def recent_wheelhouses(root):
    """Suggest only cache paths captured by successful operations, never secrets."""

    return list(
        dict.fromkeys(
            request['wheelhouse']
            for request in successful_requests(root)
            if 'wheelhouse' in request
        )
    )[:5]


@contextmanager
def selected_output(
    repository_root: Path,
    operation_name: str,
    engine_endpoint: str | None,
    profile_name: str
) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Keep the selected output protected until its consumer finishes copying."""

    with run_lock(repository_root) as retained_parent:
        (retained_entries, _protected) = run_snapshot(retained_parent)

        successful_runs = [
            run_entry
            for run_entry in retained_entries.values()
            if
            (run_entry[2] is not None) and
            (run_entry[2]['outcome'] == 'success') and
            (
                (run_entry[1]['operation'], run_entry[1]['engine'], run_entry[1]['profile'])
                == (operation_name, engine_endpoint, profile_name)
            )
        ]

        if not successful_runs:
            raise NoRetainedOutput(f'Cannot select {operation_name=} output for {profile_name=} on {engine_endpoint=}: no successful retained run exists')

        (run_directory, run_request, output_facts, _completed) = max(
            successful_runs,
            key=lambda run_entry: (run_entry[3], run_entry[0].name)
        )

        yield (run_directory / run_request['output'], output_facts)


def latest_output(root, operation, engine, profile):
    """Read the newest completed output's facts while cleanup is excluded."""

    with selected_output(root, operation, engine, profile) as selection:
        return selection


def clean_runs(root, *, now=None):
    """Bound completed payloads; preserve current, unfinished and required runs."""
    now = datetime.now(UTC) if now is None else now

    if now.utcoffset() != timedelta(0):
        raise ValueError('Cannot clean runs: retention requires an explicit UTC time')

    with run_lock(root) as parent:
        (entries, protected) = run_snapshot(parent)

        for (name, (directory, _request, _facts, completed)) in entries.items():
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
        if any((ord(character) < 32) for character in value):
            raise ValueError('Cannot schedule cleanup: unit arguments must not contain control characters')

        return '"' + value.replace('%', '%%').replace('\\', '\\\\').replace('"', '\\"').replace('$', '$$') + '"'

    # The job follows the checkout's pin, rather than keeping an old installed
    # path alive forever. Bind the user's actual data home as part of this job's
    # context, even when the service manager has a different login environment.
    command_arguments = (
        '/usr/bin/env',
        'XDG_DATA_HOME=' + (os.environ.get('XDG_DATA_HOME') or str(Path.home() / '.local/share')),
        '/bin/bash',
        str(root.resolve() / 'hub/bootstrap/acquisition_tool/maintain_source.sh'),
        'exec',
        '--root',
        str(root.resolve()),
        '--',
        '/bin/bash',
        '-eu',
        '-o',
        'pipefail',
        '-c',
        'exec python3 -I -S -B "$HUB_RELEASE_ROOT/hub/work.py" --root "$HUB_CHECKOUT_ROOT" clean',
    )

    command = ' '.join(quoted(argument) for argument in command_arguments)

    service = (
        ('[Unit]\n'
            'Description=Clean completed provider runs\n'
            '[Service]\n'
            'Type=oneshot\n'
            'ExecStart=') + command + '\n'
    )

    timer = (
        ('[Unit]\n'
            'Description=Daily provider run cleanup\n'
            '[Timer]\n'
            'OnCalendar=daily\n'
            'Persistent=true\n'
            'Unit=')
        + stem
        + ('.service\n'
            '[Install]\n'
            'WantedBy=timers.target\n')
    )

    return {stem + '.service': service, stem + '.timer': timer}


def install_timer(root):
    directory = Path.home()

    for name in ('.config', 'systemd', 'user'):
        directory /= name

        directory.mkdir(mode=0o700, exist_ok=True)
        metadata = directory.lstat()

        if not stat.S_ISDIR(metadata.st_mode) or (metadata.st_uid != os.getuid()) or (metadata.st_mode & 0o022):
            raise ValueError(f'Cannot install cleanup timer: {directory=} must be a real operator-owned directory')

    units = timer_units(root)

    for (name, content) in units.items():
        path = directory / name

        if path.exists() or path.is_symlink():
            metadata = path.lstat()

            if (
                not stat.S_ISREG(metadata.st_mode) or
                (metadata.st_uid != os.getuid()) or
                (metadata.st_mode & 0o022) or
                (path.read_text() != content)
            ):
                raise FileExistsError(f'Cannot install cleanup timer: {path=} is not an operator-controlled copy of the reviewed unit')

    for (name, content) in units.items():
        path = directory / name

        if not path.exists():
            with path.open('x') as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(content)

    subprocess.run(['systemctl', '--user', 'daemon-reload'], check=True)

    subprocess.run(
        ['systemctl', '--user', 'enable', '--now', next(
            name
            for name in units
            if name.endswith('.timer')
        )],
        check=True
    )


@contextmanager
def directory_lease(root: Path, *, exclusive: bool, blocking: bool = False) -> Iterator[int]:
    """Hold this directory's inode until its caller and borrowed resources finish.

    Short installation commits wait on their common parent. Live borrowers and
    removal use nonblocking leaf leases so a conflicting operation refuses.
    """
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    try:
        try:
            mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH

            fcntl.flock(descriptor, mode if blocking else mode | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(
                f"Cannot lock directory {root}: another operation holds a conflicting lease; retry after it finishes."
            ) from error

        opened = os.fstat(descriptor)
        current = root.stat(follow_symlinks=False)

        if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
            raise RuntimeError(f"Cannot lock directory {root}: its pathname changed while acquiring the lease.")

        yield descriptor
    finally:
        os.close(descriptor)


def exec_resource_lease(*, engine_endpoint: str, resource_name: str, command: list[str]) -> NoReturn:
    """Run a resource recipe under the same-user, cross-checkout exclusive lease.

    Copy Peak's checkpoint lease admission, then exec rather than supervising a
    child: the Bash operation retains this descriptor through its own cleanup.
    Domain code still owns the resource name, eligibility and recovery policy.
    """
    operator_uid = os.getuid()

    if operator_uid == 0:
        runtime_directory = Path('/run/nmr-provider-tools')

        runtime_directory.mkdir(mode=0o700, exist_ok=True)
    else:
        runtime_directory = Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{operator_uid}'))

    runtime_metadata = runtime_directory.lstat()

    if not (
        (runtime_directory == runtime_directory.resolve(strict=True)) and
        stat.S_ISDIR(runtime_metadata.st_mode) and
        (runtime_metadata.st_uid == operator_uid) and
        (stat.S_IMODE(runtime_metadata.st_mode) == 0o700)
    ):
        raise ValueError(f'Cannot lease {resource_name}: runtime directory {runtime_directory} must be canonical, owned by this user and mode 0700')

    # Socket paths can alias one daemon. Preserve the donor's same-user resource
    # namespace, accepting contention between equal names on separate engines.
    resource_identity = hashlib.sha256(resource_name.encode()).hexdigest()

    lock_path = runtime_directory / f'nmr-resource-{resource_identity}.lock'
    lease_descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)

    try:
        lease_metadata = os.fstat(lease_descriptor)

        if not (
            stat.S_ISREG(lease_metadata.st_mode) and
            (lease_metadata.st_uid == operator_uid) and
            (stat.S_IMODE(lease_metadata.st_mode) == 0o600)
        ):
            raise ValueError(f'Cannot lease {resource_name}: {lock_path} must be a same-user regular file with mode 0600')

        try:
            fcntl.flock(lease_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as lease_busy:
            raise RuntimeError(
                f'Cannot operate on {resource_name}: another operation holds its lease on {engine_endpoint}'
            ) from lease_busy

        os.set_inheritable(lease_descriptor, True)
        os.execvp(command[0], command)
    finally:
        os.close(lease_descriptor)


def main() -> None:
    """Dispatch an explicit retained-run action or a leased resource recipe."""
    import argparse

    if sys.argv[1:2] == ['resource-lease']:
        lease_arguments = argparse.ArgumentParser(description=exec_resource_lease.__doc__)

        lease_arguments.add_argument('endpoint')
        lease_arguments.add_argument('resource')
        lease_arguments.add_argument('command', nargs=argparse.REMAINDER)
        selected_lease = lease_arguments.parse_args(sys.argv[2:])
        command = selected_lease.command

        if command[:1] == ['--']:
            command = command[1:]

        if not command:
            lease_arguments.error('Supply the resource recipe command after --')

        exec_resource_lease(
            engine_endpoint=selected_lease.endpoint,
            resource_name=selected_lease.resource,
            command=command
        )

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
        (path, _facts) = latest_output(root, args.operation, args.engine, args.profile)

        print(path)
    elif action == 'publish':
        publish_images(root, args.directory, args.image_id_file, [] if args.untagged else args.tag)
    elif action == 'complete':
        complete_run(root, args.directory, None, 'success')
    else:
        if not (1 <= args.exit_status <= 255):
            raise ValueError('Cannot publish a failed run: exit status must be between 1 and 255')

        complete_run(root, args.directory, {'exit_status': args.exit_status}, 'failure')


if __name__ == '__main__':
    main()
