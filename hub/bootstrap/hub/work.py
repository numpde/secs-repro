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
import warnings
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, NoReturn

if TYPE_CHECKING:
    from collections.abc import Iterator

RUN_NAME = re.compile(r'[0-9]{8}-[0-9]{6}-[0-9]{6}_[a-z][a-z0-9-]*(\.in-progress|\.failed)?')
MAXIMUM_IID_RECEIPT_BYTES = 80
MAXIMUM_RECOVERY_OUTPUT_BYTES = 1048576


class NoRetainedOutput(LookupError):  # ruffer: ignore[ruff-N818] -- Published lookup signal.
    """The requested scope has no success; retained records were read intact."""


class RetainedRun(NamedTuple):
    """One admitted run and its optional published result."""

    run_directory: Path
    request_facts: dict[str, Any]
    output_facts: dict[str, Any] | None
    completed_at: datetime | None

    @property
    def completion_order(self) -> tuple[datetime | None, str]:
        """Order completed records by finish time with a deterministic name tie-break."""

        return (self.completed_at, self.run_directory.name)

    @property
    def successful_scope(self) -> tuple[str, str | None, str] | None:
        """Give retention and lookup the same definition of a published success."""

        if (self.output_facts is None) or (self.output_facts['outcome'] != 'success'):
            return None

        return (self.request_facts['operation'], self.request_facts['engine'], self.request_facts['profile'])

    def successful_for(self, *, operation_name: str, engine_endpoint: str | None, profile_name: str) -> bool:
        """Match a published success to its operation, engine and profile."""

        return (self.successful_scope == (operation_name, engine_endpoint, profile_name))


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


def read_record_bytes(record_path: Path) -> bytes:
    """Keep provenance checks on the same file descriptor as the read."""

    record_descriptor = os.open(record_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)

    with os.fdopen(record_descriptor, 'rb') as record_stream:
        record_metadata = os.fstat(record_stream.fileno())

        if not (stat.S_ISREG(record_metadata.st_mode) and (record_metadata.st_uid == os.getuid())):
            raise ValueError(f'Cannot read run record {record_path=}: it must be an operator-owned regular file')

        return record_stream.read()


def read_record(record_path: Path) -> Any:  # ruffer: ignore[ruff-ANN401] -- Producers own JSON schemas.
    """Read operator-owned JSON from the checked file descriptor."""

    return json.loads(read_record_bytes(record_path).decode())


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


def _preserve_abandoned_output(run_directory: Path, output_name: str) -> str | None:
    """Keep an exact partial output before replacing it with wrapper facts."""
    output_path = run_directory / output_name

    try:
        output_descriptor = os.open(output_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None

    with os.fdopen(output_descriptor, 'rb') as output_stream:
        output_metadata = os.fstat(output_stream.fileno())

        if not (
            stat.S_ISREG(output_metadata.st_mode) and
            (output_metadata.st_uid == os.getuid()) and
            (output_metadata.st_size <= MAXIMUM_RECOVERY_OUTPUT_BYTES)
        ):
            raise ValueError(f'Cannot reconcile {run_directory}: its partial output must be an operator-owned regular file of at most 1 MiB')

        original_bytes = output_stream.read(MAXIMUM_RECOVERY_OUTPUT_BYTES + 1)

    if not (len(original_bytes) <= MAXIMUM_RECOVERY_OUTPUT_BYTES):
        raise ValueError(f'Cannot reconcile {run_directory}: its partial output exceeded 1 MiB while being read')

    if _completed_result(run_directory, output_name) is not None:
        raise ValueError(f'Cannot abandon {run_directory}: it already has a terminal result; let ordinary run selection finish its publication')

    preserved_path = run_directory / 'inputs/abandoned-output.json'

    try:
        os.link(output_path, preserved_path, follow_symlinks=False)
    except FileExistsError as archive_conflict:
        preserved_descriptor = os.open(preserved_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)

        with os.fdopen(preserved_descriptor, 'rb') as preserved_stream:
            preserved_metadata = os.fstat(preserved_stream.fileno())

            if not (
                stat.S_ISREG(preserved_metadata.st_mode) and
                (preserved_metadata.st_uid == os.getuid()) and
                (preserved_stream.read(MAXIMUM_RECOVERY_OUTPUT_BYTES + 1) == original_bytes)
            ):
                raise ValueError(
                    f'Cannot reconcile {run_directory}: the existing preserved output differs from its original bytes'
                ) from archive_conflict

    return 'inputs/abandoned-output.json'


def _same_retry(original_run: Path, *, original: dict[str, Any], retry: dict[str, Any]) -> bool:
    """Retry the same deployment or a build whose image admission finished."""

    if any((original[field] != retry[field]) for field in ('operation', 'profile', 'engine')):
        return False

    if original['operation'] == 'deployment':
        return original['profile'].endswith('/up')

    if original['operation'] != 'build':
        return False

    return bool(_image_facts(original_run, original['engine'], original.get('temporary_images', [])))


def pending_retries(operation_run: Path) -> list[str]:
    """Find interrupted peers under the same rules used when closing each wrapper."""

    with run_lock(operation_run.parent.parent) as run_parent:
        (runs, _) = run_snapshot(run_parent)
        retry = runs.get(operation_run.name)

        if (retry is None) or (retry.output_facts is not None) or not operation_run.name.endswith('.in-progress'):
            raise ValueError(f'Cannot retry from {operation_run}: expected an unfinished run in this checkout')

        return sorted(
            name
            for (name, candidate) in runs.items()
            if (
                (candidate.run_directory != operation_run) and
                name.endswith('.in-progress') and
                (candidate.output_facts is None) and
                _same_retry(candidate.run_directory, original=candidate.request_facts, retry=retry.request_facts)
            )
        )


def abandon_run(
    checkout_root: Path,
    run_directory: Path,
    *,
    engine_endpoint: str,
    recovery_run: Path,
) -> Path:
    """Publish abandoned wrapper state after the recovery owner checks borrowers.

    The caller holds the checkout's exclusive image lease and has joined its
    selected-engine probes. Original command status and effect outcome stay unknown.
    """

    with run_lock(checkout_root) as run_parent:
        (_requests_by_name, referenced_run_names) = _admit_snapshot_requests(run_parent)
        request_facts = _read_run_request(run_parent=run_parent, run_directory=run_directory)
        recovery_request = _read_run_request(run_parent=run_parent, run_directory=recovery_run)

        # Only qualification takes the exclusive deployment lease and can
        # leave startup probes behind. Other inspections are outside this scope.
        qualification = (
            (request_facts['operation'] == 'inspection') and
            (request_facts['output'] == 'deployment.json') and
            isinstance(request_facts.get('profile'), str) and
            request_facts['profile'].endswith('/qualify')
        )

        package_check = (request_facts['operation'] == 'check') and (request_facts['output'] == 'result.json')

        if not (
            run_directory.name.endswith('.in-progress') and
            (run_directory != recovery_run) and
            (qualification or package_check or (request_facts['operation'] in ('build', 'test', 'deployment', 'cache-gc'))) and
            (request_facts['engine'] == engine_endpoint) and
            (
                (recovery_request['operation'] == 'reconcile') or
                _same_retry(run_directory, original=request_facts, retry=recovery_request)
            ) and
            (recovery_request['engine'] == engine_endpoint) and
            recovery_run.name.endswith('.in-progress')
        ):
            raise ValueError(
                f'Cannot reconcile {run_directory.name} on {engine_endpoint!r}. Select an unfinished build, test, deployment, '
                f'qualification, offline package check or cache collection on the exact engine recorded for this run ({request_facts["engine"]!r}).'
            )

        if run_directory.name in referenced_run_names:
            raise RuntimeError(f'Cannot reconcile {run_directory}: another retained run still depends on it')

        if not (request_facts['dependencies'] == []):
            raise RuntimeError(f'Cannot reconcile {run_directory}: it still borrows another retained run; preserve its dependency protection')

        terminal_directory = _terminal_directory(
            run_parent=run_parent,
            run_directory=run_directory,
            completion_outcome='failure',
        )

        preserved_output = _preserve_abandoned_output(run_directory, request_facts['output'])

        wrapper_facts = {
            'outcome': 'failure',
            'completed_at': datetime.now(UTC).isoformat(),
            'wrapper_state': 'abandoned',
            'original_exit_status': None,
            'original_effect_outcome': 'unknown',
            'recovery_run': recovery_run.name,
            'original_output': preserved_output,
        }

        write_record(run_directory / request_facts['output'], wrapper_facts)
        run_directory.rename(terminal_directory)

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
    *,
    digest_names: list[str] | None = None,
) -> None:
    """Record the builder's IID, declared tags and attributed native digest names.

    Engine-operation callers retain their checkout lease through publication.
    The standalone CLI acquires that lease before calling this function.
    """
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
                {'id': image_id, 'tag': tag_name, **({'digests': digest_names} if digest_names else {})}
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

        if (run_scope := retained_run.successful_scope) is not None:
            latest_candidate = retained_run.completion_order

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

        suggested_operations = ('build', 'prepare', 'lock', 'acquire', 'check')
        successful_runs = [
            retained_run
            for retained_run in runs_by_name.values()
            if (retained_run.successful_scope is not None) and (retained_run.request_facts['operation'] in suggested_operations)
        ]

        return [
            retained_run.request_facts
            for retained_run in sorted(
                successful_runs,
                key=lambda retained_run: retained_run.completion_order,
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


def latest_success(
    runs_by_name: dict[str, RetainedRun],
    *,
    operation_name: str,
    engine_endpoint: str | None,
    profile_name: str,
) -> RetainedRun | None:
    """Select within the caller's locked snapshot, including completion-time ties."""
    scope = (operation_name, engine_endpoint, profile_name)

    matches = (run for run in runs_by_name.values() if run.successful_scope == scope)

    return max(matches, key=lambda run: run.completion_order, default=None)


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

        selected_run = latest_success(
            runs_by_name,
            operation_name=operation_name,
            engine_endpoint=engine_endpoint,
            profile_name=profile_name,
        )

        if selected_run is None:
            raise NoRetainedOutput(f'Cannot select {operation_name=} output for {profile_name=} on {engine_endpoint=}: no successful retained run exists')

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


def _release_run_inputs(retained_run: RetainedRun) -> None:
    """Publish the source-selection boundary before deleting captured inputs."""

    if (retained_run.request_facts['operation'] in ('build', 'lock')) and (retained_run.output_facts is not None):
        output_path = retained_run.run_directory / retained_run.request_facts['output']
        output_facts = retained_run.output_facts

        if output_facts.get('inputs_released') is not True:
            write_record(output_path, output_facts | {'inputs_released': True})

    for input_path in (retained_run.run_directory / 'inputs').iterdir():
        if input_path.name != 'request.json':
            if input_path.is_dir() and not input_path.is_symlink():
                shutil.rmtree(input_path)
            else:
                input_path.unlink()


def _remove_run_logs(run_directory: Path) -> None:
    """Retain the required logs directory while dropping expired log payloads."""

    for log_path in (run_directory / 'logs').iterdir():
        if log_path.is_dir() and not log_path.is_symlink():
            shutil.rmtree(log_path)
        else:
            log_path.unlink()


def unretired_image_facts(retained_run: RetainedRun) -> set[tuple[str | None, str, str | None]]:
    """Return exact image/alias ownership facts not yet confirmed absent."""
    output_facts = retained_run.output_facts

    if (output_facts is None) or (output_facts.get('images_retired') is True):
        return set()

    request_facts = retained_run.request_facts
    operation = request_facts['operation']

    if (operation == 'build') and (output_facts['outcome'] == 'success'):
        image_outputs = output_facts.get('images')

        if not (isinstance(image_outputs, list) and image_outputs):
            raise ValueError(f'Cannot clean runs: successful build {retained_run.run_directory} has no image ownership facts')
    else:
        image_outputs = request_facts.get('temporary_images', [])

    return _image_facts(retained_run.run_directory, request_facts['engine'], image_outputs)


def _image_facts(
    run_directory: Path,
    engine_endpoint: str | None,
    image_outputs: object,
) -> set[tuple[str | None, str, str | None]]:
    """Validate ownership before authorizing recovery or retirement."""

    if not (isinstance(image_outputs, list) and all(isinstance(output, dict) for output in image_outputs)):
        raise ValueError(f'Cannot verify image ownership: {run_directory} has malformed image facts')

    if not image_outputs:
        return set()

    if not ((engine_endpoint is None) or (isinstance(engine_endpoint, str) and engine_endpoint)):
        raise ValueError(f'Cannot verify image ownership: {run_directory} has an invalid engine identity')

    image_facts: set[tuple[str | None, str, str | None]] = set()

    for image_output in image_outputs:
        image_id = image_output.get('id')
        image_tag = image_output.get('tag')

        if not (
            isinstance(image_id, str) and
            re.fullmatch(r'sha256:[0-9a-f]{64}', image_id) and
            ((image_tag is None) or (isinstance(image_tag, str) and image_tag))
        ):
            raise ValueError(f'Cannot verify image ownership: {run_directory} has malformed image ownership facts')

        image_facts.add((engine_endpoint, image_id, image_tag))
        digest_aliases = image_output.get('digests', [])

        if not (
            isinstance(digest_aliases, list) and
            all(
                (isinstance(alias, str) and (re.fullmatch(r'[^\s@]+@sha256:[0-9a-f]{64}', alias) is not None))
                for alias in digest_aliases
            )
        ):
            raise ValueError(f'Cannot verify image ownership: {run_directory=} has malformed digest ownership facts')

        image_facts.update((engine_endpoint, image_id, alias) for alias in digest_aliases)

    return image_facts


def _image_owner_runs(
    runs_by_name: dict[str, RetainedRun],
    retained_run_names: set[str],
) -> set[str]:
    """Keep only unprotected runs adding image/tag facts not owned by newer runs."""

    covered_facts: set[tuple[str | None, str, str | None]] = set()

    for run_name in retained_run_names:
        covered_facts.update(unretired_image_facts(runs_by_name[run_name]))

    ownership_candidates = sorted(
        (
            retained_run
            for (run_name, retained_run) in runs_by_name.items()
            if run_name not in retained_run_names
        ),
        key=lambda retained_run: retained_run.completion_order,
        reverse=True,
    )

    owner_runs: set[str] = set()

    for retained_run in ownership_candidates:
        image_facts = unretired_image_facts(retained_run)

        if image_facts and not image_facts.issubset(covered_facts):
            owner_runs.add(retained_run.run_directory.name)
            covered_facts.update(image_facts)

    return owner_runs


def _build_selection_inputs(captured_inputs: Path) -> set[str] | None:
    """Only a complete build record can release its source and installation copies."""
    selector_names = {'compose.json', 'sources.json', 'target.json', 'bake.json', 'package.json'}
    environment_marker = captured_inputs / 'environment-only'

    if environment_marker.is_file() and (not environment_marker.is_symlink()):
        selector_names.remove('target.json')
        selector_names.update(('environment-only', 'checked.json', 'wheelhouse.lock'))

    if not all(
        ((captured_inputs / selector_name).is_file() and (not (captured_inputs / selector_name).is_symlink()))
        for selector_name in selector_names
    ):
        return None

    package_inputs = read_record(captured_inputs / 'package.json')

    if package_inputs is not None:
        base_observation = captured_inputs / 'base-observed'

        if not (base_observation.is_file() and not base_observation.is_symlink()):
            return None

        selector_names.add('base-observed')

    if (package_inputs is not None) and ('os-packages' in package_inputs):
        os_lock = captured_inputs / 'os-packages.lock'

        if not (os_lock.is_file() and (not os_lock.is_symlink())):
            return None

    return selector_names | {'os-packages.lock', 'image.id', 'image-tags.json'}


def _release_wheelhouse_copy(captured_inputs: Path) -> None:
    """Keep unexpected bytes for diagnosis if the retained pin cannot identify them."""
    executable = captured_inputs / 'wheelhouse.pyz'
    release = captured_inputs / 'tool.json'

    if not executable.is_file() or executable.is_symlink():
        return

    try:
        release_record = read_record(release)
    except (OSError, ValueError) as error:
        warnings.warn(f"Keeping {executable}: cannot read its release record ({type(error).__name__}).", stacklevel=2)

        return

    with executable.open('rb') as captured_tool:
        digest = hashlib.file_digest(captured_tool, 'sha256').hexdigest()

    if isinstance(release_record, dict) and (release_record.get('sha256') == digest):
        executable.unlink()


def _release_selection_sources(selection_directory: Path) -> None:
    """Keep image decisions and targets. Only the comparison needed a source copy."""

    if selection_directory.is_symlink() or not selection_directory.is_dir():
        return

    for profile_directory in selection_directory.iterdir():
        if profile_directory.is_symlink() or not profile_directory.is_dir():
            continue

        source_capture = profile_directory / 'source-capture'

        if not source_capture.is_symlink() and source_capture.is_dir():
            shutil.rmtree(source_capture)


def _compact_success_inputs(retained_run: RetainedRun, *, inputs_borrowed: bool) -> None:
    """Release disposable inputs only after successful publication and borrower retirement."""
    run_directory = retained_run.run_directory
    output_facts = retained_run.output_facts
    operation_name = retained_run.request_facts['operation']

    if inputs_borrowed or run_directory.name.endswith('.in-progress'):
        return

    if (output_facts is None) or (output_facts['outcome'] != 'success'):
        return

    captured_inputs = run_directory / 'inputs'

    # After publication the recorded pin identifies the host tools. Applying
    # a reviewed lock needs package.json and wheelhouse.lock, not the resolver.
    match retained_run.request_facts:
        case (
            {'operation': 'inspection' | 'deployment', 'output': 'deployment.json'} |
            {'operation': 'image-acquire', 'profile': 'declared-images', 'output': 'images.json'} |
            {'operation': 'retire', 'profile': 'images', 'output': 'retirement.json'} |
            {'operation': 'cache-gc', 'profile': 'engine', 'output': 'result.json'} |
            {'operation': 'tool' | 'prepare' | 'lock' | 'lock-apply' | 'acquire' | 'acquire-debian' | 'check', 'output': 'result.json'}
        ) if retained_run.request_facts.get('hub'):
            if operation_name in ('inspection', 'deployment'):
                _release_selection_sources(captured_inputs / 'image-selection')

            if operation_name in ('prepare', 'lock', 'acquire', 'check'):
                _release_wheelhouse_copy(captured_inputs)

            captured_hub = captured_inputs / 'hub'

            if captured_hub.is_dir() and not captured_hub.is_symlink():
                shutil.rmtree(captured_hub)

            return

    # Older SDK test records predate the common test operation; their published
    # vocabulary is fixed. Artifact/release operations must retain their inputs.
    test_operation = (
        (operation_name == 'test') or
        (
            (operation_name in ('sdk-unit', 'sdk-native', 'sdk-contract', 'sdk-integration', 'sdk-fuzz')) and
            (retained_run.request_facts.get('profile') == 'provider-core')
        )
    )

    if not ((operation_name == 'build') or test_operation):
        return

    kept_names = {'request.json'}

    if operation_name == 'build':
        if output_facts.get('images_retired') is True:
            _release_run_inputs(retained_run)

            return

        selector_names = _build_selection_inputs(captured_inputs)

        if selector_names is None:
            return

        kept_names.update(selector_names)

    for input_path in captured_inputs.iterdir():
        if input_path.name in kept_names:
            continue

        if input_path.is_dir() and (not input_path.is_symlink()):
            shutil.rmtree(input_path)
        else:
            input_path.unlink()


def clean_runs(
    checkout_root: Path,
    *,
    now: datetime | None = None,  # ruffer: ignore[generic-variable] -- Published now= keyword.
) -> None:
    """Bound run payloads while preserving unretired image ownership records."""
    now = datetime.now(UTC) if now is None else now

    if not (now.utcoffset() == timedelta(0)):
        raise ValueError('Cannot clean runs: retention requires an explicit UTC time')

    with run_lock(checkout_root) as run_parent:
        (runs_by_name, retained_run_names) = run_snapshot(run_parent)
        image_owner_runs = _image_owner_runs(runs_by_name, retained_run_names)

        borrowed_run_names = {
            dependency_name
            for retained_run in runs_by_name.values()
            for dependency_name in retained_run.request_facts['dependencies']
        }

        for (run_name, retained_run) in runs_by_name.items():
            _compact_success_inputs(retained_run, inputs_borrowed=(run_name in borrowed_run_names))

            if run_name in retained_run_names:
                continue

            retention_age = now - retained_run.completed_at

            if retention_age >= timedelta(days=30):
                if run_name in image_owner_runs:
                    _release_run_inputs(retained_run)
                    _remove_run_logs(retained_run.run_directory)
                else:
                    shutil.rmtree(retained_run.run_directory)
            elif retention_age >= timedelta(days=7):
                _release_run_inputs(retained_run)


def timer_units(repository_root: Path, *, engine_endpoint: str | None = None) -> dict[str, str]:
    """Bind daily cleanup to this checkout and its explicitly granted engine."""
    checkout_root = repository_root.resolve()
    checkout_identity = hashlib.sha256(str(checkout_root).encode()).hexdigest()[:20]
    unit_stem = 'provider-tmp-' + checkout_identity

    if not ((engine_endpoint is None) or engine_endpoint.startswith('unix:///')):
        raise ValueError('Cannot schedule image cleanup: select a local Unix-socket Docker engine.')

    def quote_systemd_argument(unit_argument: str) -> str:
        if not all((ord(unit_character) >= ord(' ')) for unit_character in unit_argument):
            raise ValueError('Cannot schedule cleanup: unit arguments must not contain control characters')

        return '"' + unit_argument.replace('%', '%%').replace('\\', '\\\\').replace('"', '\\"').replace('$', '$$') + '"'

    # The job follows the checkout's pin, rather than keeping an old installed
    # path alive forever. Bind the user's actual data home as part of this job's
    # context, even when the service manager has a different login environment.
    cleanup_command = 'exec python3 -I -S -B "$HUB_RELEASE_ROOT/hub/work.py" --root "$HUB_CHECKOUT_ROOT" clean'

    cleanup_arguments = ()

    if engine_endpoint is not None:
        cleanup_command = 'exec bash "$HUB_RELEASE_ROOT/tools/image_retirement.sh" "$HUB_CHECKOUT_ROOT" "$1" true'
        cleanup_arguments = ('provider-cleanup', engine_endpoint)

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
        cleanup_command,
        *cleanup_arguments,
    )

    command_line = ' '.join(quote_systemd_argument(unit_argument) for unit_argument in command_arguments)

    service_description = (
        'Clean completed provider runs'
        if engine_endpoint is None
        else 'Clean obsolete provider images and completed runs'
    )

    service_unit = (
        ('[Unit]\n'
            'Description=' + service_description + '\n'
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


def install_timer(repository_root: Path, *, engine_endpoint: str | None = None) -> None:
    """Install or explicitly upgrade this checkout's reviewed cleanup grant."""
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

    unit_contents = timer_units(repository_root, engine_endpoint=engine_endpoint)
    prior_units = timer_units(repository_root) if engine_endpoint is not None else {}

    with directory_lease(user_unit_directory, exclusive=True, blocking=True):
        for (unit_name, expected_contents) in unit_contents.items():
            unit_path = user_unit_directory / unit_name

            if unit_path.exists() or unit_path.is_symlink():
                unit_metadata = unit_path.lstat()

                if not (
                    stat.S_ISREG(unit_metadata.st_mode) and
                    (unit_metadata.st_uid == os.getuid()) and
                    (not (unit_metadata.st_mode & GROUP_OTHER_WRITE_BITS)) and
                    (unit_path.read_text() in (expected_contents, prior_units.get(unit_name)))
                ):
                    raise FileExistsError(f'Cannot install cleanup timer: {unit_path=} is not an operator-controlled copy of the reviewed unit')

        with tempfile.TemporaryDirectory(prefix='.provider-timer-', dir=user_unit_directory) as staged_directory:
            for (unit_name, expected_contents) in unit_contents.items():
                unit_path = user_unit_directory / unit_name

                if unit_path.exists() and (unit_path.read_text() == expected_contents):
                    continue

                staged_unit = Path(staged_directory) / unit_name

                with staged_unit.open('x') as unit_file:
                    os.fchmod(unit_file.fileno(), PRIVATE_FILE_MODE)
                    unit_file.write(expected_contents)
                    unit_file.flush()
                    os.fsync(unit_file.fileno())

                staged_unit.replace(unit_path)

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


def _finish_operation_from_arguments(repository_root: Path, command_options: argparse.Namespace) -> None:
    """Publish the shell owner's settled workers through the existing run owner."""
    operation_run = command_options.directory
    status = command_options.exit_status
    capture_status = command_options.log_capture_status
    workers = []

    for worker_result in command_options.workers:
        (identifier, client_status, container_status, log_status, collected) = worker_result.split()

        workers.append(
            {
                'container_id': identifier,
                'client_exit_status': None if client_status == 'unknown' else int(client_status),
                'container_exit_status': None if container_status == 'unknown' else int(container_status),
                'log_capture_status': int(log_status),
                'logs_collected': collected == 'true',
                'logs': f'logs/worker-{len(workers) + 1}',
            }
        )

    facts = {
        'exit_status': status,
        'log_capture_status': capture_status,
        'logs_collected': (capture_status == 0) and
        bool(workers) and
        all(
            worker['logs_collected']
            for worker in workers
        ),
        'workers': workers,
        'engine_log_rotation_bytes': command_options.engine_log_rotation_bytes,
        'log_file_limit_bytes': command_options.log_file_limit_bytes,
        'operation_log_limit_bytes': command_options.operation_log_limit_bytes,
        'worker_limit': command_options.worker_limit,
    }

    request = read_record(operation_run / 'inputs/request.json')
    phase_output = operation_run / request['output']

    if phase_output.exists():
        facts = read_record(phase_output) | facts

    if (request['operation'] == 'build') and (status == 0):
        # The build owner recorded exact builder/inspect evidence, never a tag lookup.
        publish_images(
            repository_root,
            operation_run,
            operation_run / 'inputs/image.id',
            read_record(operation_run / 'inputs/image-tags.json'),
            digest_names=read_record(operation_run / 'inputs/image-digests.json'),
        )
    else:
        complete_run(repository_root, operation_run, facts, 'failure' if status else 'success')

    print(str(operation_run).removesuffix('.in-progress') + ('.failed' if status else ''))


def _parse_cli_arguments() -> argparse.Namespace:
    """Build and parse the retained-run CLI while preserving its public flags."""
    argument_parser = argparse.ArgumentParser(description=__doc__)

    argument_parser.add_argument('--root', type=Path, required=True)
    action_parsers = argument_parser.add_subparsers(dest='action', required=True)

    for action_name in ('profiles', 'wheelhouses', 'clean'):
        action_parsers.add_parser(action_name)

    timer_parser = action_parsers.add_parser('timer-install')

    timer_parser.add_argument('--engine')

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

    operation_parser = action_parsers.add_parser('finish-operation')

    operation_parser.add_argument('directory', type=Path)

    for argument_name in (
        'exit_status',
        'log_capture_status',
        'engine_log_rotation_bytes',
        'log_file_limit_bytes',
        'operation_log_limit_bytes',
        'worker_limit',
    ):
        operation_parser.add_argument(argument_name, type=int)

    operation_parser.add_argument('workers', nargs='*')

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
            install_timer(repository_root, engine_endpoint=command_options.engine)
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

            # This entrypoint has no parent operation holding the image lease.
            # A new current image must not appear inside another transaction's
            # capture, deployment selection or retirement decision.
            with directory_lease(repository_root, exclusive=True):
                publish_images(repository_root, command_options.directory, command_options.image_id_file, image_tags)
        case 'complete' | 'fail':
            _complete_run_from_arguments(repository_root, command_options)
        case 'finish-operation':
            _finish_operation_from_arguments(repository_root, command_options)


def main() -> None:
    """Dispatch an explicit retained-run action or a leased resource recipe."""

    if sys.argv[1:2] == ['resource-lease']:
        _parse_resource_lease(sys.argv[2:])

        return

    _dispatch_cli_action(_parse_cli_arguments())


if __name__ == '__main__':
    main()
