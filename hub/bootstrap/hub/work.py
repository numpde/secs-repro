"""Own dated operation records, output suggestions, retention and checkout leases."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, NoReturn

if TYPE_CHECKING:
    from collections.abc import Iterator

RUN_NAME = re.compile(r'[0-9]{8}-[0-9]{6}-[0-9]{6}_[a-z][a-z0-9-]*(\.in-progress|\.failed)?')
MAXIMUM_IID_RECEIPT_BYTES = 80


class NoRetainedOutput(LookupError):  # ruffer: ignore[ruff-N818] -- Published lookup signal.
    """The requested scope has no success; retained records were read intact."""


class RetainedRun(NamedTuple):
    """One admitted run and its optional published result."""

    run_directory: Path
    request_facts: dict[str, Any]
    output_facts: dict[str, Any] | None
    completed_at: datetime | None


@contextmanager
def run_lock(checkout_root: Path) -> Iterator[Path]:
    """Serialize run publication, selection and retention for one checkout."""
    run_parent = checkout_root / 'tmp'

    run_parent.mkdir(mode=0o755, exist_ok=True)
    lock_descriptor = os.open(run_parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    try:
        parent_metadata = os.fstat(lock_descriptor)

        if not ((parent_metadata.st_uid == os.getuid()) and (not (parent_metadata.st_mode & 0o022))):
            raise ValueError(f'Cannot coordinate runs in {run_parent=}: only the operator may replace its run directories')

        fcntl.flock(lock_descriptor, fcntl.LOCK_EX)
        yield run_parent
    finally:
        os.close(lock_descriptor)


def write_record(record_path: Path, record_value: object) -> None:
    """Atomically replace JSON and clean this write's temporary on failure."""

    with tempfile.NamedTemporaryFile(
        mode='w',
        dir=record_path.parent,
        prefix=f'.{record_path.name}.',
        suffix='.pending',
        delete=False,
    ) as record_stream:
        temporary_path = Path(record_stream.name)

        try:
            os.fchmod(record_stream.fileno(), 0o600)
            json.dump(record_value, record_stream, sort_keys=True)
            record_stream.write('\n')
            record_stream.flush()
            os.fsync(record_stream.fileno())
            temporary_path.replace(record_path)
        except BaseException:
            temporary_path.unlink(missing_ok=True)
            raise


def read_record(record_path: Path) -> Any:  # ruffer: ignore[ruff-ANN401] -- Producers own JSON schemas.
    """Read operator-owned JSON; its producing operation owns content and size."""

    record_descriptor = os.open(record_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)

    with os.fdopen(record_descriptor) as record_stream:
        record_metadata = os.fstat(record_stream.fileno())

        if not (stat.S_ISREG(record_metadata.st_mode) and (record_metadata.st_uid == os.getuid())):
            raise ValueError(f'Cannot read run record {record_path=}: it must be an operator-owned regular file')

        return json.load(record_stream)


def _read_run_request(*, run_parent: Path, run_directory: Path) -> dict[str, Any]:
    """Admit one owned run directory and its captured request."""

    if not ((run_directory.parent == run_parent) and (RUN_NAME.fullmatch(run_directory.name) is not None)):
        raise ValueError(f'Cannot inspect run {run_directory=}: select a recognized run in this checkout')

    for (owned_directory, directory_role) in (
        (run_directory, 'run'),
        (run_directory / 'inputs', 'inputs'),
        (run_directory / 'logs', 'logs'),
    ):
        directory_metadata = owned_directory.lstat()

        if not (
            stat.S_ISDIR(directory_metadata.st_mode) and
            (directory_metadata.st_uid == os.getuid()) and
            (not (directory_metadata.st_mode & 0o022))
        ):
            raise ValueError(f'Cannot inspect run {run_directory=}: {directory_role} must be a real operator-owned directory')

    request_facts = read_record(run_directory / 'inputs/request.json')

    if not (type(request_facts) is dict):
        raise ValueError(f'Cannot inspect run {run_directory=}: its request must be a JSON object')

    output_name = request_facts.get('output')

    if not ((type(output_name) is str) and (Path(output_name).name == output_name) and output_name.endswith('.json')):
        raise ValueError(f'Cannot inspect run {run_directory=}: its output must name a local JSON file')

    dependency_names = request_facts.get('dependencies')

    if not (
        (type(dependency_names) is list) and
        all(
            (type(dependency_name) is str)
            for dependency_name in dependency_names
        )
    ):
        raise ValueError(f'Cannot inspect run {run_directory=}: dependency references must be directory names')

    return request_facts


def _completed_result(
    run_directory: Path,
    output_name: str,
) -> tuple[dict[str, Any], str, datetime] | None:
    """Recognize only a fully written outer completion record."""

    try:
        output_facts = read_record(run_directory / output_name)
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return None

    if type(output_facts) is not dict:
        return None

    completion_outcome = output_facts.get('outcome')
    completed_text = output_facts.get('completed_at')

    if (completion_outcome not in ('success', 'failure')) or (type(completed_text) is not str):
        return None

    try:
        completed_at = datetime.fromisoformat(completed_text)
    except ValueError:
        return None

    if completed_at.utcoffset() != timedelta(0):
        return None

    return (output_facts, completion_outcome, completed_at)


def _terminal_directory(*, run_parent: Path, run_directory: Path, completion_outcome: str) -> Path:
    """Admit a terminal path without replacing an existing directory."""
    terminal_name = run_directory.name.removesuffix('.in-progress')

    if completion_outcome == 'failure':
        terminal_name += '.failed'

    terminal_directory = run_parent / terminal_name

    terminal_name_available = not (terminal_directory.exists() or terminal_directory.is_symlink())

    if not terminal_name_available:
        raise FileExistsError(f'Cannot publish run {terminal_name=}: its terminal directory already exists')

    return terminal_directory


def _admit_snapshot_requests(run_parent: Path) -> tuple[dict[str, dict[str, Any]], set[str]]:
    requests_by_name = {}
    referenced_run_names = set()

    for run_directory in sorted(run_parent.iterdir()):
        if RUN_NAME.fullmatch(run_directory.name) is None:
            continue  # Older layouts are outside this owner's deletion authority.

        request_facts = _read_run_request(run_parent=run_parent, run_directory=run_directory)
        requests_by_name[run_directory.name] = request_facts

        referenced_run_names.update(request_facts['dependencies'])

    return (requests_by_name, referenced_run_names)


def _snapshot_run(
    run_parent: Path,
    run_name: str,
    request_facts: dict[str, Any],
    referenced_run_names: set[str],
) -> RetainedRun:
    run_directory = run_parent / run_name
    output_name = request_facts['output']

    if run_name.endswith('.in-progress'):
        completion_record = _completed_result(run_directory, output_name)

        if completion_record is None:
            return RetainedRun(run_directory, request_facts, None, None)

        (output_facts, completion_outcome, completed_at) = completion_record

        if run_name in referenced_run_names:
            return RetainedRun(run_directory, request_facts, output_facts, completed_at)

        terminal_directory = _terminal_directory(
            run_parent=run_parent,
            run_directory=run_directory,
            completion_outcome=completion_outcome,
        )

        run_directory.rename(terminal_directory)

        return RetainedRun(terminal_directory, request_facts, output_facts, completed_at)

    output_facts = read_record(run_directory / output_name)
    completed_at = datetime.fromisoformat(output_facts['completed_at'])

    if not (completed_at.utcoffset() == timedelta(0)):
        raise ValueError(f'Cannot inspect run {run_directory=}: completion time must be UTC')

    expected_outcome = 'failure' if run_name.endswith('.failed') else 'success'

    if not (output_facts['outcome'] == expected_outcome):
        raise ValueError(f'Cannot inspect run {run_directory=}: directory state contradicts its output')

    return RetainedRun(run_directory, request_facts, output_facts, completed_at)


def _retain_run_dependencies(
    runs_by_name: dict[str, RetainedRun],
    retained_run_names: set[str],
) -> set[str]:
    dependency_frontier = list(retained_run_names)

    while dependency_frontier:
        run_name = dependency_frontier.pop()

        for dependency_name in runs_by_name[run_name].request_facts['dependencies']:
            if not (dependency_name in runs_by_name):
                raise ValueError(f'Cannot clean runs: {run_name=} requires missing run {dependency_name=}')

            if dependency_name not in retained_run_names:
                retained_run_names.add(dependency_name)
                dependency_frontier.append(dependency_name)

    return retained_run_names


def allocate_run(
    checkout_root: Path,
    operation_name: str,  # ruffer: ignore[same-type-keyword-only] -- Published positional API.
    request_facts: dict[str, Any],
    output_name: str,  # ruffer: ignore[same-type-keyword-only] -- Published positional API.
) -> Path:
    """Capture the request in an owner-only run before any operation effects."""

    if not (
        (re.fullmatch(r'[a-z][a-z0-9-]*', operation_name) is not None) and
        (Path(output_name).name == output_name) and
        output_name.endswith('.json')
    ):
        raise ValueError('Cannot begin a run: select a hyphenated operation name and a local JSON output filename')

    with run_lock(checkout_root) as run_parent:
        run_name = datetime.now(UTC).strftime('%Y%m%d-%H%M%S-%f_') + operation_name

        for state_suffix in ('', '.in-progress', '.failed'):
            existing_run = run_parent / (run_name + state_suffix)
            run_name_available = not (existing_run.exists() or existing_run.is_symlink())

            if not run_name_available:
                raise FileExistsError(f'Cannot begin run {run_name=}: that timestamp is already allocated')

        run_directory = run_parent / (run_name + '.in-progress')
        captured_request = request_facts | {'operation': operation_name, 'output': output_name}

        with tempfile.TemporaryDirectory(prefix='.run-stage-', dir=run_parent) as staging_directory:
            staged_run = Path(staging_directory)

            (staged_run / 'inputs').mkdir(mode=0o755)
            (staged_run / 'logs').mkdir(mode=0o700)
            write_record(staged_run / 'inputs/request.json', captured_request)
            staged_run.rename(run_directory)

    return run_directory


def complete_run(
    checkout_root: Path,  # ruffer: ignore[same-type-keyword-only] -- Published positional API.
    run_directory: Path,  # ruffer: ignore[same-type-keyword-only] -- Published positional API.
    output_facts: dict[str, Any] | None,
    completion_outcome: str,
) -> Path:
    """Publish the terminal effects established by the owning command."""

    if not (completion_outcome in ('success', 'failure')):
        raise ValueError('Cannot publish a run without an established success or failure outcome')

    with run_lock(checkout_root) as run_parent:
        if not run_directory.name.endswith('.in-progress'):
            raise ValueError(f'Cannot publish run {run_directory=}: select this checkout\'s unfinished run')

        request_facts = _read_run_request(run_parent=run_parent, run_directory=run_directory)
        output_name = request_facts['output']

        terminal_directory = _terminal_directory(
            run_parent=run_parent,
            run_directory=run_directory,
            completion_outcome=completion_outcome,
        )

        if output_facts is None:
            if request_facts['operation'] == 'build':  # ruffer: ignore[expected-condition-guard] -- IID owner.
                raise ValueError('Cannot complete an image build from JSON alone: publish its builder IID receipt')

            output_facts = read_record(run_directory / output_name)

        completion_record = output_facts | {
            'outcome': completion_outcome,
            'completed_at': datetime.now(UTC).isoformat(),
        }

        write_record(run_directory / output_name, completion_record)
        run_directory.rename(terminal_directory)

    try:
        clean_runs(checkout_root)
    except BaseException as cleanup_failure:
        cleanup_failure.add_note(f"Run outcome is published at {terminal_directory}; retention cleanup failed.")
        raise

    return terminal_directory


def read_image_id(receipt_path: Path) -> str:
    """Admit one exact builder IID for publication and image-retirement protection."""
    receipt_descriptor = os.open(receipt_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)

    with os.fdopen(receipt_descriptor, 'rb') as receipt_stream:
        receipt_metadata = os.fstat(receipt_stream.fileno())

        if not (
            stat.S_ISREG(receipt_metadata.st_mode) and
            (receipt_metadata.st_uid == os.getuid()) and
            (receipt_metadata.st_size <= MAXIMUM_IID_RECEIPT_BYTES)
        ):
            raise ValueError(f'Cannot read image ID: {receipt_path=} must be a bounded operator-owned IID receipt')

        image_id_bytes = receipt_stream.read(MAXIMUM_IID_RECEIPT_BYTES + 1)

    if not (re.fullmatch(rb'sha256:[0-9a-f]{64}\n?', image_id_bytes) is not None):
        raise ValueError(f'Cannot read image ID: {receipt_path=} must contain one image ID with at most one terminating newline')

    return image_id_bytes.removesuffix(b'\n').decode('ascii')


def publish_images(
    checkout_root: Path,  # ruffer: ignore[same-type-keyword-only] -- Published positional API.
    run_directory: Path,  # ruffer: ignore[same-type-keyword-only] -- Published positional API.
    receipt_path: Path,  # ruffer: ignore[same-type-keyword-only] -- Published positional API.
    tag_names: list[str] | None,
) -> None:
    """Record the builder's IID receipt and original tags, never mutable tag lookup."""
    request_facts = read_record(run_directory / 'inputs/request.json')

    if not ((request_facts['operation'], request_facts['output']) == ('build', 'images.json')):
        raise ValueError('Cannot publish image run: select a build run declaring images.json')

    inputs_directory = run_directory / 'inputs'

    if not receipt_path.resolve(strict=True).is_relative_to(inputs_directory):
        raise ValueError(f'Cannot publish image run: its IID receipt must belong to {inputs_directory=}')

    if not (tag_names is not None):
        raise ValueError('Cannot publish image run without its original tags')

    image_id = read_image_id(receipt_path)

    complete_run(
        checkout_root,
        run_directory,
        {
            'images': [
                {'id': image_id, 'tag': tag_name}
                for tag_name in (tag_names or [None])
            ],
        },
        'success',
    )


def run_snapshot(run_parent: Path) -> tuple[dict[str, RetainedRun], set[str]]:
    """Admit runs and derive selection and retention under the caller's lock."""
    runs_by_name: dict[str, RetainedRun] = {}
    latest_success_by_scope: dict[tuple[Any, Any, Any], tuple[datetime, str]] = {}
    retained_run_names: set[str] = set()
    (requests_by_name, referenced_run_names) = _admit_snapshot_requests(run_parent)

    for (run_name, request_facts) in requests_by_name.items():
        retained_run = _snapshot_run(
            run_parent,
            run_name,
            request_facts,
            referenced_run_names,
        )

        retained_run_name = retained_run.run_directory.name
        runs_by_name[retained_run_name] = retained_run

        if retained_run_name.endswith('.in-progress'):
            retained_run_names.add(retained_run_name)

        if (retained_run.output_facts is not None) and (retained_run.output_facts['outcome'] == 'success'):
            run_scope = (
                retained_run.request_facts['operation'],
                retained_run.request_facts['engine'],
                retained_run.request_facts['profile'],
            )

            latest_candidate = (retained_run.completed_at, retained_run_name)

            if (run_scope not in latest_success_by_scope) or (latest_candidate > latest_success_by_scope[run_scope]):
                latest_success_by_scope[run_scope] = latest_candidate

    retained_run_names.update(run_name for (_completed_at, run_name) in latest_success_by_scope.values())

    return (runs_by_name, _retain_run_dependencies(runs_by_name, retained_run_names))


def require_settled_engine_runs(
    checkout_root: Path,
    engine_endpoint: str,
    *,
    retirement_run: Path | None = None,
) -> None:
    """Require terminal engine effects while holding the checkout image lease.

    An unfinished run can outlive its client and may still own engine resources.
    Neither an absent IID nor a readable one establishes retirement.
    A retirement lane excludes its own newly allocated record, not other work.
    """

    with run_lock(checkout_root) as run_parent:
        (runs_by_name, _retained_run_names) = run_snapshot(run_parent)

        for retained_run in runs_by_name.values():
            if not (
                (retained_run.run_directory == retirement_run) or
                (retained_run.request_facts['engine'] not in (None, engine_endpoint)) or
                (retained_run.output_facts is not None)
            ):
                raise RuntimeError(f'Cannot retire images on {engine_endpoint!r}: {retained_run.run_directory} is unfinished')


def successful_requests(checkout_root: Path) -> list[dict[str, Any]]:
    """Suggest requests from successfully completed operations in completion order."""

    with run_lock(checkout_root) as run_parent:
        (runs_by_name, _retained_run_names) = run_snapshot(run_parent)

        successful_runs = [
            retained_run
            for retained_run in runs_by_name.values()
            if
            (
                (retained_run.output_facts is not None) and
                (retained_run.output_facts['outcome'] == 'success') and
                (retained_run.request_facts['operation'] in ('build', 'prepare', 'lock', 'acquire', 'check'))
            )
        ]

        return [
            retained_run.request_facts
            for retained_run in sorted(
                successful_runs,
                key=lambda retained_run: (retained_run.completed_at, retained_run.run_directory.name),
                reverse=True,
            )
        ]


def recent_profiles(checkout_root: Path) -> list[str]:
    """Suggest distinct profiles from the operator's successful runs."""

    return list(dict.fromkeys(request_facts['profile'] for request_facts in successful_requests(checkout_root)))


def recent_wheelhouses(checkout_root: Path) -> list[str]:
    """Suggest only cache paths captured by successful operations, never secrets."""

    return list(
        dict.fromkeys(
            request_facts['wheelhouse']
            for request_facts in successful_requests(checkout_root)
            if 'wheelhouse' in request_facts
        )
    )[:5]


@contextmanager
def selected_output(
    repository_root: Path,
    operation_name: str,  # ruffer: ignore[same-type-keyword-only] -- Published positional API.
    engine_endpoint: str | None,
    profile_name: str,  # ruffer: ignore[same-type-keyword-only] -- Published positional API.
) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Keep the selected output protected until its consumer finishes copying."""

    with run_lock(repository_root) as run_parent:
        (runs_by_name, _retained_run_names) = run_snapshot(run_parent)

        successful_runs = [
            retained_run
            for retained_run in runs_by_name.values()
            if
            (
                (retained_run.output_facts is not None) and
                (retained_run.output_facts['outcome'] == 'success') and
                (
                    (
                        retained_run.request_facts['operation'],
                        retained_run.request_facts['engine'],
                        retained_run.request_facts['profile'],
                    )
                    == (operation_name, engine_endpoint, profile_name)
                )
            )
        ]

        if not successful_runs:
            raise NoRetainedOutput(f'Cannot select {operation_name=} output for {profile_name=} on {engine_endpoint=}: no successful retained run exists')

        selected_run = max(
            successful_runs,
            key=lambda retained_run: (retained_run.completed_at, retained_run.run_directory.name),
        )

        yield (selected_run.run_directory / selected_run.request_facts['output'], selected_run.output_facts)


def latest_output(
    checkout_root: Path,
    operation_name: str,  # ruffer: ignore[same-type-keyword-only] -- Published positional API.
    engine_endpoint: str,  # ruffer: ignore[same-type-keyword-only] -- Published positional API.
    profile_name: str,  # ruffer: ignore[same-type-keyword-only] -- Published positional API.
) -> tuple[Path, dict[str, Any]]:
    """Read the newest completed output's facts while cleanup is excluded."""

    with selected_output(checkout_root, operation_name, engine_endpoint, profile_name) as selected_result:
        return selected_result


def clean_runs(
    checkout_root: Path,
    *,
    now: datetime | None = None,  # ruffer: ignore[generic-variable] -- Published now= keyword.
) -> None:
    """Bound completed payloads; preserve current, unfinished and required runs."""
    now = datetime.now(UTC) if now is None else now

    if not (now.utcoffset() == timedelta(0)):
        raise ValueError('Cannot clean runs: retention requires an explicit UTC time')

    with run_lock(checkout_root) as run_parent:
        (runs_by_name, retained_run_names) = run_snapshot(run_parent)

        for (run_name, retained_run) in runs_by_name.items():
            if run_name in retained_run_names:
                continue

            retention_age = now - retained_run.completed_at

            if retention_age >= timedelta(days=30):
                shutil.rmtree(retained_run.run_directory)
            elif retention_age >= timedelta(days=7):
                for input_path in (retained_run.run_directory / 'inputs').iterdir():
                    if input_path.name != 'request.json':
                        if input_path.is_dir() and not input_path.is_symlink():
                            shutil.rmtree(input_path)
                        else:
                            input_path.unlink()


def timer_units(repository_root: Path) -> dict[str, str]:
    """Bind the daily filesystem owner to this exact checkout, without an engine."""
    checkout_root = repository_root.resolve()
    checkout_identity = hashlib.sha256(str(checkout_root).encode()).hexdigest()[:20]
    unit_stem = 'provider-tmp-' + checkout_identity

    def quote_systemd_argument(unit_argument: str) -> str:
        if not all((ord(unit_character) >= ord(' ')) for unit_character in unit_argument):
            raise ValueError('Cannot schedule cleanup: unit arguments must not contain control characters')

        return '"' + unit_argument.replace('%', '%%').replace('\\', '\\\\').replace('"', '\\"').replace('$', '$$') + '"'

    # The job follows the checkout's pin, rather than keeping an old installed
    # path alive forever. Bind the user's actual data home as part of this job's
    # context, even when the service manager has a different login environment.
    command_arguments = (
        '/usr/bin/env',
        'XDG_DATA_HOME=' + (os.environ.get('XDG_DATA_HOME') or str(Path.home() / '.local/share')),
        '/bin/bash',
        str(checkout_root / 'hub/bootstrap/acquisition_tool/maintain_source.sh'),
        'exec',
        '--root',
        str(checkout_root),
        '--',
        '/bin/bash',
        '-eu',
        '-o',
        'pipefail',
        '-c',
        'exec python3 -I -S -B "$HUB_RELEASE_ROOT/hub/work.py" --root "$HUB_CHECKOUT_ROOT" clean',
    )

    command_line = ' '.join(quote_systemd_argument(unit_argument) for unit_argument in command_arguments)

    service_unit = (
        ('[Unit]\n'
            'Description=Clean completed provider runs\n'
            '[Service]\n'
            'Type=oneshot\n'
            'ExecStart=') + command_line + '\n'
    )

    timer_unit = (
        ('[Unit]\n'
            'Description=Daily provider run cleanup\n'
            '[Timer]\n'
            'OnCalendar=daily\n'
            'Persistent=true\n'
            'Unit=')
        + unit_stem
        + ('.service\n'
            '[Install]\n'
            'WantedBy=timers.target\n')
    )

    return {unit_stem + '.service': service_unit, unit_stem + '.timer': timer_unit}


PRIVATE_DIRECTORY_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
GROUP_OTHER_WRITE_BITS = 0o022
MAXIMUM_PROCESS_EXIT_STATUS = 255


def install_timer(repository_root: Path) -> None:
    """Install this checkout's daily cleanup timer without replacing other units."""
    user_unit_directory = Path.home()

    for directory_name in ('.config', 'systemd', 'user'):
        user_unit_directory /= directory_name

        user_unit_directory.mkdir(mode=PRIVATE_DIRECTORY_MODE, exist_ok=True)
        directory_metadata = user_unit_directory.lstat()

        if not (
            stat.S_ISDIR(directory_metadata.st_mode) and
            (directory_metadata.st_uid == os.getuid()) and
            (not (directory_metadata.st_mode & GROUP_OTHER_WRITE_BITS))
        ):
            raise ValueError(f'Cannot install cleanup timer: {user_unit_directory=} must be a real operator-owned directory')

    unit_contents = timer_units(repository_root)

    for (unit_name, expected_contents) in unit_contents.items():
        unit_path = user_unit_directory / unit_name

        if unit_path.exists() or unit_path.is_symlink():
            unit_metadata = unit_path.lstat()

            if not (
                stat.S_ISREG(unit_metadata.st_mode) and
                (unit_metadata.st_uid == os.getuid()) and
                (not (unit_metadata.st_mode & GROUP_OTHER_WRITE_BITS)) and
                (unit_path.read_text() == expected_contents)
            ):
                raise FileExistsError(f'Cannot install cleanup timer: {unit_path=} is not an operator-controlled copy of the reviewed unit')

    for (unit_name, expected_contents) in unit_contents.items():
        unit_path = user_unit_directory / unit_name

        if not unit_path.exists():
            with unit_path.open('x') as unit_file:
                os.fchmod(unit_file.fileno(), PRIVATE_FILE_MODE)
                unit_file.write(expected_contents)

    subprocess.run(
        ['systemctl', '--user', 'daemon-reload'],  # ruffer: ignore[ruff-S607] -- Operator PATH.
        check=True,
    )

    timer_name = next(unit_name for unit_name in unit_contents if unit_name.endswith('.timer'))

    subprocess.run(  # ruffer: ignore[ruff-S603] -- Reviewed unit name.
        ['systemctl', '--user', 'enable', '--now', timer_name],  # ruffer: ignore[ruff-S607] -- Operator PATH.
        check=True,
    )


@contextmanager
def directory_lease(directory_path: Path, *, exclusive: bool, blocking: bool = False) -> Iterator[int]:
    """Hold this directory's inode until its caller and borrowed resources finish.

    Short installation commits wait on their common parent. Live borrowers and
    removal use nonblocking leaf leases so a conflicting operation refuses.
    """
    lease_fd = os.open(directory_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    try:
        try:
            lock_mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            lock_operation = lock_mode if blocking else lock_mode | fcntl.LOCK_NB

            fcntl.flock(lease_fd, lock_operation)
        except BlockingIOError as contention:
            raise RuntimeError(
                f'Cannot lock directory {directory_path}: another operation holds a conflicting lease; retry after it finishes.'
            ) from contention

        opened_metadata = os.fstat(lease_fd)
        current_metadata = directory_path.stat(follow_symlinks=False)

        if not ((opened_metadata.st_dev, opened_metadata.st_ino) == (current_metadata.st_dev, current_metadata.st_ino)):
            raise RuntimeError(f'Cannot lock directory {directory_path}: its pathname changed while acquiring the lease.')

        yield lease_fd
    finally:
        os.close(lease_fd)


def exec_resource_lease(
    *,
    engine_endpoint: str,
    resource_name: str,
    command: list[str],  # ruffer: ignore[generic-variable] -- Public recipe keyword.
) -> NoReturn:
    """Run a resource recipe under the same-user, cross-checkout exclusive lease.

    Copy Peak's checkpoint lease admission, then exec rather than supervising a
    child: the Bash operation retains this descriptor through its own cleanup.
    Domain code still owns the resource name, eligibility and recovery policy.
    """
    operator_uid = os.getuid()

    if operator_uid == 0:
        runtime_directory = Path('/run/nmr-provider-tools')

        runtime_directory.mkdir(mode=PRIVATE_DIRECTORY_MODE, exist_ok=True)
    else:
        runtime_directory = Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{operator_uid}'))

    runtime_metadata = runtime_directory.lstat()

    if not (
        (runtime_directory == runtime_directory.resolve(strict=True)) and
        stat.S_ISDIR(runtime_metadata.st_mode) and
        (runtime_metadata.st_uid == operator_uid) and
        (stat.S_IMODE(runtime_metadata.st_mode) == PRIVATE_DIRECTORY_MODE)
    ):
        raise ValueError(f'Cannot lease {resource_name}: runtime directory {runtime_directory} must be canonical, owned by this user and mode 0700')

    # Socket paths can alias one daemon. Preserve the donor's same-user resource
    # namespace, accepting contention between equal names on separate engines.
    resource_identity = hashlib.sha256(resource_name.encode()).hexdigest()

    lock_path = runtime_directory / f'nmr-resource-{resource_identity}.lock'
    lease_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, PRIVATE_FILE_MODE)

    try:
        lock_metadata = os.fstat(lease_fd)

        if not (
            stat.S_ISREG(lock_metadata.st_mode) and
            (lock_metadata.st_uid == operator_uid) and
            (stat.S_IMODE(lock_metadata.st_mode) == PRIVATE_FILE_MODE)
        ):
            raise ValueError(f'Cannot lease {resource_name}: {lock_path} must be a same-user regular file with mode 0600')

        try:
            fcntl.flock(lease_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as lease_contention:
            raise RuntimeError(
                f'Cannot operate on {resource_name}: another operation holds its lease on {engine_endpoint}'
            ) from lease_contention

        os.set_inheritable(
            lease_fd,
            True,  # ruffer: ignore[ruff-FBT003] -- Positional-only API.
        )

        os.execvp(  # ruffer: ignore[ruff-S606] -- Execute the operator's recipe with its lease.
            command[0],
            command,
        )
    finally:
        os.close(lease_fd)


def _parse_resource_lease(command_options: list[str]) -> NoReturn:
    """Parse and dispatch the retained resource-lease command form."""
    argument_parser = argparse.ArgumentParser(description=exec_resource_lease.__doc__)

    argument_parser.add_argument('endpoint')
    argument_parser.add_argument('resource')
    argument_parser.add_argument('command', nargs=argparse.REMAINDER)
    selected_lease = argument_parser.parse_args(command_options)
    resource_command = selected_lease.command

    if resource_command[:1] == ['--']:
        resource_command = resource_command[1:]

    if not resource_command:
        argument_parser.error('Supply the resource recipe command after --')

    exec_resource_lease(
        engine_endpoint=selected_lease.endpoint,
        resource_name=selected_lease.resource,
        command=resource_command,
    )


def _parse_cli_arguments() -> argparse.Namespace:
    """Build and parse the retained-run CLI while preserving its public flags."""
    argument_parser = argparse.ArgumentParser(description=__doc__)

    argument_parser.add_argument('--root', type=Path, required=True)
    action_parsers = argument_parser.add_subparsers(dest='action', required=True)

    for action_name in ('profiles', 'wheelhouses', 'clean', 'timer-install'):
        action_parsers.add_parser(action_name)

    begin_parser = action_parsers.add_parser('begin')

    begin_parser.add_argument('--operation', required=True)
    begin_parser.add_argument('--profile', required=True)
    begin_parser.add_argument('--engine', required=True)
    begin_parser.add_argument('--output', required=True)
    begin_parser.add_argument('--revision', required=True)
    begin_parser.add_argument('--wheelhouse')

    output_parser = action_parsers.add_parser('output')

    output_parser.add_argument('--operation', required=True)
    output_parser.add_argument('--engine', required=True)
    output_parser.add_argument('--profile', required=True)

    publish_parser = action_parsers.add_parser('publish')

    publish_parser.add_argument('directory', type=Path)
    publish_parser.add_argument('--image-id-file', type=Path, required=True)
    tag_selection = publish_parser.add_mutually_exclusive_group(required=True)

    tag_selection.add_argument('--tag', action='append')
    tag_selection.add_argument('--untagged', action='store_true')

    complete_parser = action_parsers.add_parser('complete')

    complete_parser.add_argument('directory', type=Path)
    fail_parser = action_parsers.add_parser('fail')

    fail_parser.add_argument('directory', type=Path)
    fail_parser.add_argument('--exit-status', type=int, required=True)

    return argument_parser.parse_args()


def _begin_run_from_arguments(repository_root: Path, command_options: argparse.Namespace) -> None:
    """Admit the captured revision and allocate its requested run."""

    if not (re.fullmatch(r'[0-9a-f]{40}', command_options.revision) is not None):
        raise ValueError('Cannot begin a run: revision must be the owner\'s captured 40-digit Git commit ID')

    request_payload = {
        'profile': command_options.profile,
        'engine': command_options.engine,
        'revision': command_options.revision,
        'dependencies': [],
    }

    if command_options.wheelhouse is not None:
        request_payload['wheelhouse'] = command_options.wheelhouse

    run_directory = allocate_run(repository_root, command_options.operation, request_payload, command_options.output)

    sys.stdout.write(f'{run_directory}\n')


def _complete_run_from_arguments(repository_root: Path, command_options: argparse.Namespace) -> None:
    """Publish the requested completion with its established command status."""

    if command_options.action == 'complete':
        complete_run(repository_root, command_options.directory, None, 'success')

        return

    if not (1 <= command_options.exit_status <= MAXIMUM_PROCESS_EXIT_STATUS):
        raise ValueError('Cannot publish a failed run: exit status must be between 1 and 255')

    complete_run(repository_root, command_options.directory, {'exit_status': command_options.exit_status}, 'failure')


def _dispatch_cli_action(command_options: argparse.Namespace) -> None:
    """Run one parsed retained-run command."""
    repository_root = command_options.root.resolve(strict=True)

    match command_options.action:
        case 'profiles' | 'wheelhouses':
            menu_choices = (
                recent_profiles(repository_root)
                if command_options.action == 'profiles'
                else recent_wheelhouses(repository_root)
            )

            sys.stdout.writelines(f'{menu_choice}\n' for menu_choice in menu_choices)
        case 'clean':
            clean_runs(repository_root)
        case 'timer-install':
            install_timer(repository_root)
        case 'begin':
            _begin_run_from_arguments(repository_root, command_options)
        case 'output':
            (output_path, _output_facts) = latest_output(
                repository_root,
                command_options.operation,
                command_options.engine,
                command_options.profile,
            )

            sys.stdout.write(f'{output_path}\n')
        case 'publish':
            image_tags = [] if command_options.untagged else command_options.tag

            publish_images(repository_root, command_options.directory, command_options.image_id_file, image_tags)
        case 'complete' | 'fail':
            _complete_run_from_arguments(repository_root, command_options)


def main() -> None:
    """Dispatch an explicit retained-run action or a leased resource recipe."""

    if sys.argv[1:2] == ['resource-lease']:
        _parse_resource_lease(sys.argv[2:])

        return

    _dispatch_cli_action(_parse_cli_arguments())


if __name__ == '__main__':
    main()
