"""Project declared environments and captured sources for package and image operations.

Compose and Bake parse their own declarations; Wheelhouse resolves and checks
packages. The single x-build-targets map is aliased into Compose services: its
top-level copy retains extensions that Compose's service JSON drops. This module
binds those results to the exact inputs of an owned run.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import tomllib
from pathlib import Path, PurePosixPath
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from work import latest_output, read_image_id, read_record, run_lock, run_snapshot, selected_output, write_record

# The archive root owns the acquisition package beside tools/.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from acquisition_tool.context import (
    materialize_git,
    materialize_checkout,
    open_regular_file,
    read_regular_file,
    resolve_context_path,
    source_git,
)


def image_id(digest_text: object) -> str:
    """Admit the immutable reference returned by this build invocation."""

    if not ((type(digest_text) is str) and (re.fullmatch(r'sha256:[0-9a-f]{64}', digest_text) is not None)):
        raise ValueError('Cannot admit Bake output: expected one complete immutable image ID')

    return digest_text


def digest(input_file: Path) -> str:
    """Hash exact captured bytes without loading a wheel into memory."""

    with open_regular_file(input_file) as input_stream:
        return hashlib.file_digest(input_stream, 'sha256').hexdigest()


def copy_input(*, input_path: Path, captured_path: Path) -> str:
    """Capture admitted bytes, preserving relative project/source relationships."""
    captured_path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    input_digest = hashlib.sha256()

    with open_regular_file(input_path) as input_stream, captured_path.open('xb') as captured_stream:
        while input_chunk := input_stream.read(1024 * 1024):
            captured_stream.write(input_chunk)
            input_digest.update(input_chunk)

        os.fchmod(captured_stream.fileno(), 0o644)

    return input_digest.hexdigest()


def _copy_output_members(
    *,
    selected_run: Path,
    operation_run: Path,
    source_subdirectory: str,
    destination_subdirectory: str,
    member_names: list[str],
) -> None:
    """Retain admitted regular output members and their source identity."""
    relative_paths = [source_subdirectory, destination_subdirectory, *member_names]

    if not all(
        (not PurePosixPath(relative_path).is_absolute() and ('..' not in PurePosixPath(relative_path).parts))
        for relative_path in relative_paths
    ):
        raise ValueError('Cannot snapshot output: use paths relative to the selected run and consumer inputs')

    copied_members = {}

    if member_names == ['--all-files']:
        # Acquisition may have stopped between any two declared files. Enumerate
        # this flat directory under the same selection lock as the actual copy.
        member_names = sorted(output_member.name for output_member in (selected_run / source_subdirectory).iterdir())

    for member_name in member_names:
        copied_members[member_name] = copy_input(
            input_path=selected_run / source_subdirectory / member_name,
            captured_path=operation_run / 'inputs' / destination_subdirectory / member_name,
        )

    write_record(
        operation_run / 'inputs' / (destination_subdirectory + '.source.json'),
        {'source_run': selected_run.name, 'members': copied_members},
    )


def snapshot_output(
    *,
    repository_root: Path,
    operation_run: Path,
    source_operation: str,
    source_profile: str,
    engine_endpoint: str,
    source_subdirectory: str,
    destination_subdirectory: str,
    member_names: list[str],
) -> None:
    """Copy exactly the selected output's members under the retention lock.

    Copied bytes have provenance, not a permanent dependency on their producer.
    Opening each source through the existing reader refuses linked ancestors.
    """

    with selected_output(repository_root, source_operation, engine_endpoint, source_profile) as (record_path, _facts):
        _copy_output_members(
            selected_run=record_path.parent,
            operation_run=operation_run,
            source_subdirectory=source_subdirectory,
            destination_subdirectory=destination_subdirectory,
            member_names=member_names,
        )


def snapshot_named_output(
    *,
    repository_root: Path,
    operation_run: Path,
    selected_name: str,
    source_operation: str,
    source_profile: str,
    engine_endpoint: str,
    retirement_receipt: str,
    source_subdirectory: str,
    destination_subdirectory: str,
    member_names: list[str],
) -> None:
    """Resume only the explicitly selected source after its original owner retired."""

    with run_lock(repository_root) as retained_parent:
        (retained_entries, _protected) = run_snapshot(retained_parent)
        (source_directory, source_request, source_facts, _completed) = retained_entries[selected_name]

        if (source_request['operation'], source_request['profile'], source_request['engine']) != (
            source_operation,
            source_profile,
            engine_endpoint,
        ):
            raise ValueError(f'Cannot resume {selected_name}: its operation, profile or engine differs from the requested source')

        if source_facts is None:
            receipt_path = PurePosixPath(retirement_receipt)

            if not (
                (retirement_receipt != '-') and not receipt_path.is_absolute() and ('..' not in receipt_path.parts)
            ):
                raise ValueError(f'Cannot resume {selected_name}: supply the original owner retirement receipt')

            if read_regular_file(source_directory / retirement_receipt)[0] != b'retired\n':
                raise ValueError(f'Cannot resume {selected_name}: its original owner has not confirmed retirement')

        _copy_output_members(
            selected_run=source_directory,
            operation_run=operation_run,
            source_subdirectory=source_subdirectory,
            destination_subdirectory=destination_subdirectory,
            member_names=member_names,
        )


def write_arguments(argv_path: Path, command_arguments: list[str]) -> None:
    """Pass literal argv to Bash without shell interpolation or line splitting."""

    if not all(('\0' not in command_argument) for command_argument in command_arguments):
        raise ValueError(f'Cannot write command arguments to {argv_path}: an argument contains NUL')

    argv_path.write_bytes(b''.join((command_argument.encode() + b'\0') for command_argument in command_arguments))


def immutable_image(image_reference: str) -> str:
    """Require declared base and resolver bytes, rather than mutable tag lookup."""

    if not (
        isinstance(image_reference, str) and
        (re.fullmatch(r'(?:[^\s@]+@)?sha256:[0-9a-f]{64}', image_reference) is not None)
    ):
        raise ValueError(f'Cannot select package image {image_reference!r}: declare its immutable SHA-256 reference')

    return image_reference


def acquired_image(repository_root: Path, engine_endpoint: str, image_reference: str) -> str:
    """Select the latest completed batch that imported this immutable source.

    The run owner admits records and keeps them stable during selection. An
    unrelated later batch does not change the identity of this requested source.
    """
    immutable_image(image_reference)

    if image_reference.startswith('sha256:'):
        return image_reference

    with run_lock(repository_root) as retained_parent:
        (retained_entries, _protected) = run_snapshot(retained_parent)

        acquisitions = [
            (completed_at, run_directory.name, selected_image['id'])
            for (run_directory, request, facts, completed_at) in retained_entries.values()
            if
            (request['operation'] == 'image-acquire') and
            (request['engine'] == engine_endpoint) and
            (facts is not None) and
            (facts['outcome'] == 'success')
            for selected_image in facts['images']
            if selected_image['reference'] == image_reference
        ]

        if not acquisitions:
            raise FileNotFoundError(f'Cannot select {image_reference}: this checkout has no completed acquisition into {engine_endpoint}')

        return image_id(max(acquisitions)[2])


def package_selection(*, repository_root: Path, operation_run: Path, selection_arguments: list[str]) -> None:
    """Read a target's x-package or explicit standalone recipe inputs."""
    argument_parser = argparse.ArgumentParser()
    source_selector = argument_parser.add_mutually_exclusive_group(required=True)

    source_selector.add_argument('--profile')
    source_selector.add_argument('--project')
    argument_parser.add_argument('--lock')
    argument_parser.add_argument('--base')
    argument_parser.add_argument('--resolver')
    argument_parser.add_argument('--group', action='append', default=[])
    argument_parser.add_argument('--constraints')
    argument_parser.add_argument('--os-packages')
    selection_options = argument_parser.parse_args(selection_arguments)

    if selection_options.profile:
        if (
            selection_options.lock or
            selection_options.base or
            selection_options.resolver or
            selection_options.group or
            selection_options.constraints or
            selection_options.os_packages
        ):
            argument_parser.error('A declared profile owns its package inputs; use --project for an independent recipe')

        declared_services = json.loads((operation_run / 'inputs/compose.json').read_text())['x-build-targets']
        selected_service = declared_services[selection_options.profile]

        if 'x-package' not in selected_service:
            # A Node or other non-Python recipe still uses the common build
            # transaction, but it has no Python environment to resolve/install.
            with run_lock(operation_run.parent.parent):
                operation_request = read_record(operation_run / 'inputs/request.json')

                if not ((operation_request['operation'] == 'build') and ('build' in selected_service)):
                    raise ValueError(f'Cannot select Python packages: {selection_options.profile} declares no x-package environment')

                operation_request['profile'] = selection_options.profile

                write_record(operation_run / 'inputs/request.json', operation_request)

            write_record(operation_run / 'inputs/package.json', None)
            (operation_run / 'inputs/no-python-environment').touch()

            return

        package_declaration = dict(selected_service['x-package'])

        if 'build' not in selected_service:
            (operation_run / 'inputs/environment-only').touch()

        declaration_directory = repository_root / 'compose'
    else:
        if not selection_options.base:
            argument_parser.error(
                'Standalone --project requires --base with the immutable Python image used to resolve and check its environment'
            )

        package_declaration = {
            'project': selection_options.project,
            'base': selection_options.base,
            'groups': selection_options.group,
        }

        package_declaration.update(
            {
                environment_field: getattr(selection_options, environment_field)
                for environment_field in ('lock', 'resolver', 'constraints')
                if getattr(selection_options, environment_field)
            }
        )

        if selection_options.os_packages:
            package_declaration['os-packages'] = selection_options.os_packages

        declaration_directory = repository_root

    supported_package_fields = {'project', 'lock', 'base', 'resolver', 'groups', 'constraints', 'os-packages'}

    if not (package_declaration.keys() <= supported_package_fields):
        raise ValueError(f'Cannot select environment: unknown x-package fields {sorted(package_declaration.keys() - supported_package_fields)}')

    project_relative_path = resolve_context_path(
        repository_root,
        str(declaration_directory / package_declaration['project'])
    )

    lock_relative_path = (
        resolve_context_path(repository_root, str(declaration_directory / package_declaration['lock']))
        if package_declaration.get('lock')
        else str(Path(project_relative_path).with_name('wheelhouse.lock'))
    )

    if not (project_relative_path != lock_relative_path):
        raise ValueError('The environment lock must be separate from its project declaration')

    dependency_groups = package_declaration.get('groups', [])

    if not (
        isinstance(dependency_groups, list) and
        all(
            (isinstance(dependency_group, str) and dependency_group)
            for dependency_group in dependency_groups
        )
    ):
        raise ValueError('Declare x-package.groups as a list of dependency-group names')

    environment_inputs = {
        'project': project_relative_path,
        'lock': lock_relative_path,
        'groups': dependency_groups,
        'base': immutable_image(package_declaration['base']),
    }

    if package_declaration.get('resolver'):
        environment_inputs['resolver'] = immutable_image(package_declaration['resolver'])

    if package_declaration.get('constraints'):
        environment_inputs['constraints'] = resolve_context_path(
            repository_root,
            str(declaration_directory / package_declaration['constraints'])
        )

        if not (environment_inputs['constraints'] != lock_relative_path):
            raise ValueError('The output lock must be separate from issued constraints')

    if package_declaration.get('os-packages'):
        environment_inputs['os-packages'] = resolve_context_path(
            repository_root,
            str(declaration_directory / package_declaration['os-packages'])
        )

    write_record(operation_run / 'inputs/package.json', environment_inputs)

    with run_lock(operation_run.parent.parent):
        operation_request = read_record(operation_run / 'inputs/request.json')

        if operation_request['profile'] == 'package':
            operation_request['profile'] = selection_options.profile or lock_relative_path

        write_record(operation_run / 'inputs/request.json', operation_request)


def _capture_dependency_inputs(
    *,
    repository_root: Path,
    captured_inputs: Path,
    environment_inputs: dict[str, Any],
) -> dict[str, str]:
    """Retain editable project inputs and their declared local wheel bytes."""
    project_relative_path = environment_inputs['project']
    intent_paths = [project_relative_path]

    if environment_inputs.get('constraints'):
        intent_paths.append(environment_inputs['constraints'])

    input_hashes = {}

    for relative_path in intent_paths:
        input_hashes[relative_path] = copy_input(
            input_path=repository_root / relative_path,
            captured_path=captured_inputs / 'intent' / relative_path
        )

    project_document = tomllib.loads((captured_inputs / 'intent' / project_relative_path).read_text())

    for source_declaration in project_document.get('tool', {}).get('wheelhouse', {}).get('sources', {}).values():
        if isinstance(source_declaration, dict) and ('path' in source_declaration):
            local_wheel_path = Path(source_declaration['path'])

            if local_wheel_path.is_absolute():
                if not (local_wheel_path.parent == Path('/pool')):
                    raise ValueError(f'Cannot capture local wheel {local_wheel_path}: use a project-relative artifact or /pool/<wheel>')

                continue

            relative_path = resolve_context_path(
                repository_root,
                str((repository_root / project_relative_path).parent / local_wheel_path)
            )

            if relative_path not in input_hashes:
                input_hashes[relative_path] = copy_input(
                    input_path=repository_root / relative_path,
                    captured_path=captured_inputs / 'intent' / relative_path
                )

    return input_hashes


def _require_committed_dependencies(
    *,
    repository_root: Path,
    captured_inputs: Path,
    environment_inputs: dict[str, Any],
) -> None:
    """Compare Git with the bytes being built, never a later reread of live inputs."""
    source_revision = read_record(captured_inputs / 'request.json')['revision']

    for declaration_field in ('project', 'constraints', 'lock'):
        if declaration_field not in environment_inputs:
            continue

        relative_path = environment_inputs[declaration_field]

        captured_path = (
            captured_inputs / 'previous.lock'
            if relative_path == environment_inputs['lock']
            else captured_inputs / 'intent' / relative_path
        )

        if not (
            source_git(repository_root, 'show', f'{source_revision}:{relative_path}')
            == read_regular_file(captured_path)[0]
        ):
            raise ValueError(f'Cannot build: dependency input {relative_path} differs from the selected commit')


def capture_package(*, repository_root: Path, operation_run: Path, wheel_pool: Path, package_action: str) -> None:
    """Capture editable intent; builds also require it to match their selected commit."""
    captured_inputs = operation_run / 'inputs'
    environment_inputs = read_record(captured_inputs / 'package.json')

    if environment_inputs is None:
        (captured_inputs / 'scratch').mkdir(mode=0o700)

        return

    with run_lock(operation_run.parent.parent):
        operation_request = read_record(captured_inputs / 'request.json')
        operation_request['wheelhouse'] = str(wheel_pool)

        write_record(captured_inputs / 'request.json', operation_request)

    owning_root = operation_run.parent.parent
    engine_endpoint = read_record(captured_inputs / 'request.json')['engine']
    selected_base = acquired_image(owning_root, engine_endpoint, environment_inputs['base'])

    (captured_inputs / 'base.txt').write_text(selected_base + '\n')
    environment_inputs['base-id'] = selected_base

    if 'resolver' in environment_inputs:
        environment_inputs['resolver-id'] = acquired_image(owning_root, engine_endpoint, environment_inputs['resolver'])

    if 'os-packages' in environment_inputs:
        os_lock_relative = environment_inputs['os-packages']

        os_lock_digest = copy_input(
            input_path=repository_root / os_lock_relative,
            captured_path=captured_inputs / 'os-packages.lock'
        )

        if package_action == 'build':
            source_revision = read_record(captured_inputs / 'request.json')['revision']

            if (
                hashlib.sha256(source_git(repository_root, 'show', f'{source_revision}:{os_lock_relative}')).hexdigest()
                != os_lock_digest
            ):
                raise ValueError(f'Cannot build: captured OS package intent {os_lock_relative} differs from the selected commit')

        os_selection_digest = hashlib.sha256((environment_inputs['base'] + '\n' + os_lock_digest).encode()).hexdigest()

        (captured_inputs / 'os-pool.txt').write_text(str(wheel_pool / 'debian' / os_selection_digest) + '\n')
        os_packages = (captured_inputs / 'os-packages.lock').read_text().splitlines()

        if not all(
            re.fullmatch(r'[a-z0-9][a-z0-9+.-]*=[^\s]+', package_specification)
            for package_specification in os_packages
        ):
            raise ValueError('Cannot acquire OS packages: each line must pin package=version')

        write_arguments(captured_inputs / 'os-packages.argv', os_packages)

    if package_action != 'apply':
        tool_release = json.loads(read_regular_file(repository_root / 'builds/wheelhouse-release.json')[0])
        tool_filename = tool_release['name']

        if not (Path(tool_filename).name == tool_filename):
            raise ValueError('Wheelhouse release name must be a filename in the selected pool')

        write_record(captured_inputs / 'tool.json', tool_release)

        # Bootstrap must work before source-built dependencies or the tool exist.
        if package_action == 'tool':
            return

        tool_sha256 = copy_input(
            input_path=wheel_pool / tool_filename,
            captured_path=captured_inputs / 'wheelhouse.pyz'
        )

        if not (tool_sha256 == tool_release['sha256']):
            raise ValueError(f'Cannot use Wheelhouse {tool_filename}: captured bytes differ from its release SHA-256')

        environment_inputs['tool_sha256'] = tool_sha256

    input_hashes = _capture_dependency_inputs(
        repository_root=repository_root,
        captured_inputs=captured_inputs,
        environment_inputs=environment_inputs,
    )

    environment_inputs['input_hashes'] = input_hashes
    environment_inputs['previous_lock_sha256'] = None
    lock_path = repository_root / environment_inputs['lock']

    if lock_path.exists() or lock_path.is_symlink():
        environment_inputs['previous_lock_sha256'] = copy_input(
            input_path=lock_path,
            captured_path=captured_inputs / 'previous.lock'
        )

    if package_action in ('build', 'check', 'acquire'):
        if not (environment_inputs['previous_lock_sha256'] is not None):
            raise FileNotFoundError(f'Cannot {package_action}: complete environment lock {lock_path} is missing')

        locked_environment = json.loads((captured_inputs / 'previous.lock').read_text())

        if not (
            (locked_environment.get('inputs') == input_hashes) and
            (locked_environment.get('requested-groups', []) == environment_inputs['groups'])
        ):
            raise ValueError(f'Cannot {package_action}: {lock_path} does not describe the captured project, groups and constraints; resolve it again')

        copy_input(input_path=captured_inputs / 'previous.lock', captured_path=captured_inputs / 'wheelhouse.lock')

    if package_action == 'build':
        _require_committed_dependencies(
            repository_root=repository_root,
            captured_inputs=captured_inputs,
            environment_inputs=environment_inputs,
        )

    write_record(captured_inputs / 'package.json', environment_inputs)
    (captured_inputs / 'scratch').mkdir(mode=0o700)


def package_arguments(operation_run: Path, package_action: str, upgrade_packages: list[str]) -> None:
    """Project fixed Wheelhouse commands; its parser and solver own package meaning."""
    captured_inputs = operation_run / 'inputs'
    environment_inputs = read_record(captured_inputs / 'package.json')
    worker_project_path = '/stage/intent/' + environment_inputs['project']

    if package_action in ('stage', 'lock'):
        wheelhouse_arguments = [
            'lock',
            '--project',
            worker_project_path,
            '--lock',
            '/scratch/wheelhouse.lock',
            '--pool',
            '/pool',
        ]

        for dependency_group in environment_inputs['groups']:
            wheelhouse_arguments += ['--group', dependency_group]

        if environment_inputs.get('constraints'):
            wheelhouse_arguments += ['--constraints', '/stage/intent/' + environment_inputs['constraints']]

        if environment_inputs['previous_lock_sha256']:
            wheelhouse_arguments += ['--seed-lock', '/stage/previous.lock']

        for package_name in upgrade_packages:
            wheelhouse_arguments += ['--upgrade-package', package_name]

        write_arguments(captured_inputs / 'command.argv', wheelhouse_arguments)
    elif package_action == 'prepare':
        source_declarations = (
            tomllib
            .loads((captured_inputs / 'intent' / environment_inputs['project']).read_text())
            .get('tool', {})
            .get('wheelhouse', {})
            .get('sources', {})
        )

        exact_packages = [
            package_name
            for (package_name, source_declaration) in source_declarations.items()
            if isinstance(source_declaration, dict) and ('sha256' in source_declaration)
        ]

        write_arguments(captured_inputs / 'packages.argv', exact_packages)

        for (package_index, package_name) in enumerate(exact_packages):
            write_arguments(
                captured_inputs / f'command-{package_index}.argv',
                ['acquire', '--project', worker_project_path, '--package', package_name, '--pool', '/pool'],
            )
    else:
        write_arguments(
            captured_inputs / 'command.argv',
            [package_action, '--lock', '/stage/wheelhouse.lock', '--pool', '/pool']
        )


def resolved_lock(operation_run: Path) -> None:
    """Bind solver output to captured intent without changing its package selection."""
    environment_inputs = read_record(operation_run / 'inputs/package.json')
    resolved_environment = json.loads(read_regular_file(operation_run / 'inputs/scratch/wheelhouse.lock')[0])
    resolved_environment['inputs'] = environment_inputs['input_hashes']

    # Wheelhouse owns normalized group semantics; retain the caller's exact
    # selection separately for stale-input admission, without a second parser.
    resolved_environment['requested-groups'] = environment_inputs['groups']

    retained_lock_path = operation_run / 'inputs/wheelhouse.lock'

    retained_lock_path.write_text(json.dumps(resolved_environment, indent=2, sort_keys=True) + '\n')
    retained_lock_path.chmod(0o644)

    write_record(
        operation_run / 'result.json',
        {'lock': 'inputs/wheelhouse.lock', 'sha256': digest(retained_lock_path), 'target': environment_inputs['lock']},
    )


def apply_lock(*, repository_root: Path, operation_run: Path, selected_run: str | None) -> None:
    """Copy an exact reviewed result under the run lock, then replace one lock atomically."""
    captured_inputs = operation_run / 'inputs'
    operation_request = read_record(captured_inputs / 'request.json')
    environment_inputs = read_record(captured_inputs / 'package.json')

    if selected_run is not None:
        write_record(captured_inputs / 'selected-run.json', {'requested_run': selected_run})

        with run_lock(repository_root) as runs_directory:
            (retained_runs, _protected_runs) = run_snapshot(runs_directory)
            (reviewed_run, reviewed_request, reviewed_result, _completed_at) = retained_runs[selected_run]

            if not (
                (
                    (reviewed_request['operation'], reviewed_request['profile'], reviewed_request['engine'])
                    == ('lock', operation_request['profile'], operation_request['engine'])
                ) and
                (reviewed_result is not None) and
                (reviewed_result['outcome'] == 'success')
            ):
                raise ValueError(f'Cannot apply {selected_run}: select a successful lock run for this environment and engine')

            reviewed_inputs = read_record(reviewed_run / 'inputs/package.json')

            if not all(
                (reviewed_inputs.get(environment_field) == environment_inputs.get(environment_field))
                for environment_field in (
                    'project',
                    'lock',
                    'base',
                    'groups',
                    'constraints',
                    'input_hashes',
                    'previous_lock_sha256',
                )
            ):
                raise ValueError(f'Cannot apply {selected_run}: declaration, dependency inputs or current lock changed since review')

            if not (
                copy_input(
                    input_path=reviewed_run / 'inputs/wheelhouse.lock',
                    captured_path=captured_inputs / 'wheelhouse.lock',
                )
                == reviewed_result['sha256']
            ):
                raise ValueError(f'Cannot apply {selected_run}: retained lock bytes differ from its completed result')

    lock_path = repository_root / environment_inputs['lock']

    for (relative_path, expected_sha256) in environment_inputs['input_hashes'].items():
        if not (digest(repository_root / relative_path) == expected_sha256):
            raise ValueError(f'Cannot apply lock: {relative_path} changed during the operation')

    current_lock_sha256 = digest(lock_path) if lock_path.exists() or lock_path.is_symlink() else None

    if not (current_lock_sha256 == environment_inputs['previous_lock_sha256']):
        raise ValueError(f'Cannot replace {lock_path}: the existing lock changed during the operation')

    lock_bytes = read_regular_file(captured_inputs / 'wheelhouse.lock')[0]

    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.NamedTemporaryFile(dir=lock_path.parent, prefix='.wheelhouse-', delete=False) as lock_stream:
        temporary_lock = Path(lock_stream.name)

        try:
            lock_stream.write(lock_bytes)
            lock_stream.flush()
            os.fsync(lock_stream.fileno())
            os.fchmod(lock_stream.fileno(), 0o644)
            temporary_lock.replace(lock_path)
        finally:
            temporary_lock.unlink(missing_ok=True)

    parent_descriptor = os.open(lock_path.parent, os.O_RDONLY | os.O_DIRECTORY)

    try:
        os.fsync(parent_descriptor)
    finally:
        os.close(parent_descriptor)

    write_record(
        operation_run / 'result.json',
        {
            'path': environment_inputs['lock'],
            'sha256': hashlib.sha256(lock_bytes).hexdigest(),
            'source_run': selected_run,
        },
    )


def observe_lock_application(*, repository_root: Path, operation_run: Path) -> None:
    """Record actual filesystem state after the applying process has retired.

    A cancelled client may have completed the atomic replacement. Observing the
    selected and previous hashes preserves that distinction without retrying it.
    The shell keeps the checkout lease until this observation is published.
    """
    captured_inputs = operation_run / 'inputs'
    environment_inputs = read_record(captured_inputs / 'package.json')
    lock_path = repository_root / environment_inputs['lock']
    selected_lock = captured_inputs / 'wheelhouse.lock'
    observed_sha256 = digest(lock_path) if lock_path.exists() or lock_path.is_symlink() else None
    selected_sha256 = digest(selected_lock) if selected_lock.exists() else None
    previous_sha256 = environment_inputs['previous_lock_sha256']
    result_path = operation_run / 'result.json'
    result_facts = read_record(result_path) if result_path.exists() else {}

    write_record(
        result_path,
        result_facts
        | {
            'path': environment_inputs['lock'],
            'observed_sha256': observed_sha256,
            'selected_sha256': selected_sha256,
            'previous_sha256': previous_sha256,
        },
    )

    if not (observed_sha256 in (previous_sha256, selected_sha256)):
        raise ValueError(f'Cannot settle lock application for {lock_path}: its current SHA-256 {observed_sha256} matches neither the previous nor selected bytes')


def wheel_destinations(
    selection_entries: list[dict[str, str]],
    destination_directory: str
) -> dict[str, list[dict[str, str]]]:
    """Preserve exact source identities while projecting a caller's container path."""
    destination_root = PurePosixPath(destination_directory)

    if not (destination_root.is_absolute() and ('..' not in destination_root.parts)):
        raise ValueError('Cannot map wheels: the destination directory must be an absolute container path')

    destination_entries = [
        {
            'source_path': wheel_artifact['source_path'],
            'sha256': wheel_artifact['sha256'],
            'destination': str(destination_root / wheel_artifact['filename']),
        }
        for wheel_artifact in selection_entries
    ]

    return {'artifacts': destination_entries}


def export_wheels(*, repository_root: Path, run_directory: Path, wheel_pool: Path) -> None:
    """Retain the verified selection and its exact relocatable installation map."""
    captured_inputs = run_directory / 'inputs'
    selection_entries = json.loads((captured_inputs / 'checked.json').read_text())['artifact_entries']
    captured_hashes = read_record(captured_inputs / 'package.json')['input_hashes']
    wheel_destinations_map = wheel_destinations(selection_entries, '/wheels')

    with run_lock(run_directory.parent.parent):
        build_request = read_record(captured_inputs / 'request.json')

        build_request['wheels'] = [
            {'filename': wheel_artifact['filename'], 'sha256': wheel_artifact['sha256']}
            for wheel_artifact in selection_entries
        ]

        write_record(captured_inputs / 'request.json', build_request)

    wheels_directory = captured_inputs / 'wheels'

    wheels_directory.mkdir()

    for wheel_artifact in selection_entries:
        selected_source = PurePosixPath(wheel_artifact['source_path'])

        if selected_source == (PurePosixPath('/pool') / wheel_artifact['filename']):
            source_wheel = wheel_pool / wheel_artifact['filename']
        else:
            relative_source = selected_source.relative_to('/stage/intent')

            if not (str(relative_source) in captured_hashes):
                raise ValueError(f'Cannot export {selected_source}: it is not a captured project dependency')

            source_wheel = captured_inputs / 'intent' / relative_source

        retained_wheel = wheels_directory / wheel_artifact['filename']

        if not (copy_input(input_path=source_wheel, captured_path=retained_wheel) == wheel_artifact['sha256']):
            raise ValueError('Cannot export selected wheel: retained bytes differ from the verified SHA-256')

    (captured_inputs / 'destinations.json').write_text(json.dumps(wheel_destinations_map))


def _capture_gitlinks(
    *,
    repository_root: Path,
    source_directory: Path,
    gitlink_revisions: dict[str, str],
) -> list[dict[str, str]]:
    """Replace admitted parent Gitlink placeholders with their pinned source trees."""
    submodule_files = []

    for (relative_path, submodule_revision) in gitlink_revisions.items():
        captured_submodule = source_directory / relative_path

        if captured_submodule.exists():
            captured_submodule.rmdir()  # Parent snapshot Gitlink is an empty directory.

        submodule_inventory = materialize_git(
            repository_root=repository_root / relative_path,
            source_revision=submodule_revision,
            capture_directory=captured_submodule,
            source_selectors=['.'],
        )

        submodule_files.extend(
            dict(source_entry, path=relative_path + '/' + source_entry['path'])
            for source_entry in submodule_inventory
        )

    return submodule_files


def capture_target(
    *,
    repository_root: Path,
    source_revision: str,
    bake_target: dict[str, Any],
    capture_directory: Path
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Preserve committed source, explicit Gitlinks and BuildKit ignore ownership."""
    (repository_root, capture_directory) = (Path(repository_root).resolve(strict=True), Path(capture_directory))
    (source_selectors, gitlink_revisions) = ([], {})
    declared_contexts = {'context': bake_target.get('context', '.')}

    declared_contexts.update(
        {
            ('contexts.' + context_name): context_value
            for (context_name, context_value) in bake_target.get('contexts', {}).items()
        }
    )

    captured_target = dict(bake_target)
    captured_target['contexts'] = dict(bake_target.get('contexts', {}))
    source_directory = capture_directory / 'source'
    context_paths = {}

    for (context_name, context_value) in declared_contexts.items():
        if context_value.startswith('target:'):
            raise ValueError(f'Cannot capture context {context_name}: declare an immutable image or source context instead of unresolved Bake dependency {context_value}')

        if context_value.startswith('docker-image://'):
            if not (context_name != 'context'):
                raise ValueError('Primary context must be a local filesystem context')

            immutable_image(context_value.removeprefix('docker-image://'))
            continue

        relative_path = resolve_context_path(repository_root, context_value)

        git_entry = (
            source_git(repository_root, 'ls-tree', source_revision, '--', relative_path).split(b'\t', 1)[0].split()
        )

        match git_entry:
            case [b'160000', _, revision_bytes]:
                # Only an explicitly authored context crosses this parent Gitlink.
                submodule_revision = revision_bytes.decode('ascii')

                submodule_directory = repository_root / relative_path

                if not (source_git(submodule_directory, 'rev-parse', 'HEAD').decode().strip() == submodule_revision):
                    raise ValueError(f'Context {relative_path} HEAD differs from parent Gitlink')

                gitlink_revisions[relative_path] = submodule_revision
            case _:
                source_selectors.append(relative_path)

        context_paths[context_name] = relative_path

    primary_context = context_paths['context']
    dockerfile_relative_path = bake_target.get('dockerfile', 'Dockerfile')
    dockerfile_path = resolve_context_path(repository_root, str(Path(primary_context) / dockerfile_relative_path))

    source_selectors.append(dockerfile_path)
    dockerfile_ignore_path = dockerfile_path + '.dockerignore'

    if source_git(repository_root, 'ls-tree', source_revision, '--', dockerfile_ignore_path):
        source_selectors.append(dockerfile_ignore_path)

    capture_directory.mkdir(mode=0o755)

    source_inventory = materialize_git(
        repository_root=repository_root,
        source_revision=source_revision,
        capture_directory=source_directory,
        source_selectors=sorted(set(source_selectors)),
    )

    source_inventory.extend(
        _capture_gitlinks(
            repository_root=repository_root,
            source_directory=source_directory,
            gitlink_revisions=gitlink_revisions,
        )
    )

    captured_target['context'] = str(source_directory / primary_context)
    captured_target['dockerfile'] = str(source_directory / dockerfile_path)

    for (context_name, relative_path) in context_paths.items():
        if context_name != 'context':
            captured_target['contexts'][context_name.removeprefix('contexts.')] = str(source_directory / relative_path)

    return (captured_target, source_inventory)


def capture_declaration(*, repository_root: Path, run_directory: Path, package_action: str) -> None:
    """Build from committed declarations; dependency editing captures current intent."""
    captured_inputs = run_directory / 'inputs'
    source_revision = read_record(captured_inputs / 'request.json')['revision']

    if package_action == 'build':
        declaration_inventory = materialize_git(
            repository_root=repository_root,
            source_revision=source_revision,
            capture_directory=captured_inputs / 'declaration',
            source_selectors=['compose/images.yaml'],
        )
    else:
        declaration_sha256 = copy_input(
            input_path=repository_root / 'compose/images.yaml',
            captured_path=captured_inputs / 'declaration/compose/images.yaml',
        )

        declaration_inventory = [{'path': 'compose/images.yaml', 'sha256': declaration_sha256}]

    write_record(captured_inputs / 'sources.json', {'declaration': declaration_inventory, 'contexts': []})


def capture_contexts(*, repository_root: Path, run_directory: Path, profile_name: str) -> None:
    """Replace mutable source roots with the selected committed capture."""
    captured_inputs = run_directory / 'inputs'
    build_request = read_record(captured_inputs / 'request.json')
    bake_target = json.loads((captured_inputs / 'target.json').read_text())['target'][profile_name]

    (captured_target, context_inventory) = capture_target(
        repository_root=repository_root,
        source_revision=build_request['revision'],
        bake_target=bake_target,
        capture_directory=captured_inputs / 'source-capture',
    )

    declared_service = read_record(captured_inputs / 'compose.json')['x-build-targets'][profile_name]
    borrowed_contexts = []

    for (context_name, producer_input) in declared_service.get('x-build-inputs', {}).items():
        with selected_output(
            repository_root,
            producer_input['operation'],
            build_request['engine'],
            producer_input['profile']
        ) as (producer_record, producer_facts):
            requested_path = PurePosixPath(producer_input['path'])

            if not (not requested_path.is_absolute() and ('..' not in requested_path.parts)):
                raise ValueError(f'Cannot borrow build context {context_name}: path must stay within its producing run')

            borrowed_directory = (producer_record.parent / requested_path).resolve(strict=True)

            if not (borrowed_directory.is_dir() and borrowed_directory.is_relative_to(producer_record.parent)):
                raise ValueError(f'Cannot borrow build context {context_name}: selected output is not a directory inside its run')

            if context_name in captured_target['contexts']:
                raise ValueError(f'Cannot borrow build context {context_name}: it is also declared as a static context')

            captured_target['contexts'][context_name] = str(borrowed_directory)

            borrowed_contexts.append(str(borrowed_directory))

            for (argument_name, fact_name) in producer_input.get('args', {}).items():
                captured_target.setdefault('args', {})[argument_name] = str(producer_facts[fact_name])

            # Borrowed directories remain required until the consumer expires;
            # copied wheel/source payloads do not need such a dependency.
            current_request = read_record(captured_inputs / 'request.json')

            current_request['dependencies'] = list(
                dict.fromkeys([*current_request['dependencies'], producer_record.parent.name])
            )

            write_record(captured_inputs / 'request.json', current_request)

    write_arguments(captured_inputs / 'borrowed-contexts.argv', borrowed_contexts)

    for (context_name, context_value) in captured_target['contexts'].items():
        if context_value.startswith('docker-image://'):
            captured_target['contexts'][context_name] = 'docker-image://' + acquired_image(
                repository_root,
                build_request['engine'],
                context_value.removeprefix('docker-image://')
            )

    source_inventory = json.loads((captured_inputs / 'sources.json').read_text())
    source_inventory['contexts'] = context_inventory

    write_record(captured_inputs / 'sources.json', source_inventory)

    write_arguments(
        captured_inputs / 'external-images.argv',
        [
            context_value.removeprefix('docker-image://')
            for context_value in captured_target['contexts'].values()
            if context_value.startswith('docker-image://')
        ],
    )

    environment_plan(run_directory, profile_name, captured_target)

    with run_lock(repository_root):
        build_request = read_record(captured_inputs / 'request.json')
        build_request['source_sha256'] = digest(captured_inputs / 'sources.json')
        build_request['bake_sha256'] = digest(captured_inputs / 'bake.json')

        write_record(captured_inputs / 'request.json', build_request)


def environment_plan(
    operation_run: Path,
    profile_name: str,
    captured_target: dict[str, Any] | None = None,
    *,
    resolver: bool = False
) -> None:
    """Derive the environment/resolver stage from declared images and one lock."""
    captured_inputs = operation_run / 'inputs'
    environment_inputs = read_record(captured_inputs / 'package.json')

    if environment_inputs is None:
        # The domain Dockerfile owns its non-Python assembly. The transaction
        # still fixes captured context, offline execution and exact publication.
        if captured_target is None:
            raise ValueError(f'Cannot build {profile_name}: a non-Python target needs a Dockerfile recipe')

        captured_target['network'] = 'none'
        captured_target['pull'] = False

        write_record(captured_inputs / 'bake.json', {'target': {profile_name: captured_target}})

        return

    recipe_path = captured_inputs / 'python.Dockerfile'
    observed_base = read_record(captured_inputs / 'base-observed')
    base_platform = observed_base['os'] + '/' + observed_base['architecture']

    if not recipe_path.exists():
        copy_input(
            input_path=Path(__file__).resolve().parents[1] / 'images/python.Dockerfile',
            captured_path=recipe_path
        )

    empty_context = captured_inputs / 'empty'

    empty_context.mkdir(exist_ok=True)

    environment_target = {
        'context': str(empty_context),
        'dockerfile': str(recipe_path),
        'args': {'PYTHON_BASE': environment_inputs['base-id']},
        'network': 'none',
        'pull': False,
        'platforms': [base_platform],
    }

    if resolver:
        if not ('resolver' in environment_inputs):
            raise ValueError('Cannot resolve packages: declare the pinned uv image in x-package.resolver or --resolver')

        environment_target.update(
            target='resolver',
            contexts={'uv': 'docker-image://' + environment_inputs['resolver-id']}
        )

        (captured_inputs / 'resolver.txt').write_text(environment_inputs['resolver-id'] + '\n')
        write_record(captured_inputs / 'resolver-bake.json', {'target': {'resolver': environment_target}})

        return

    environment_target.update(
        target='installed',
        contexts={
            'wheels': str(captured_inputs / 'wheels'),
            'installation': str(captured_inputs / 'scratch'),
            'os_packages': str(captured_inputs / 'os_packages'),
        },
    )

    if captured_target is None:
        # A library/tool suite needs the complete environment itself; it has no
        # application assembly and therefore needs no placeholder Dockerfile.
        write_record(captured_inputs / 'bake.json', {'target': {profile_name: environment_target}})

        write_arguments(captured_inputs / 'external-images.argv', [environment_inputs['base-id']])

        return

    requested_platforms = captured_target.get('platforms') or [base_platform]

    if not (requested_platforms == [base_platform]):
        raise ValueError(f'Cannot build {profile_name}: Bake requests {requested_platforms}, but this complete environment was checked in {base_platform}; resolve and build on the selected target platform')

    captured_target['platforms'] = [base_platform]

    if not ('environment' not in captured_target.get('contexts', {})):
        raise ValueError('Cannot build: the environment context is supplied by the common complete-lock stage')

    environment_name = profile_name + '-environment'
    captured_target['contexts']['environment'] = 'target:' + environment_name

    # The common multi-stage recipe parses its base ARG even when the selected
    # assembly inherits the prepared environment through a named context.
    captured_target.setdefault('args', {})['PYTHON_BASE'] = environment_inputs['base-id']

    captured_target['network'] = 'none'
    captured_target['pull'] = False

    write_record(
        captured_inputs / 'bake.json',
        {'target': {environment_name: environment_target, profile_name: captured_target}},
    )


def prepare_build_aliases(operation_run: Path, plan_filename: str) -> None:
    """Bind captured image IDs to temporary local references BuildKit can resolve.

    Image IDs remain the input authority. The shell admits each temporary tag
    before building and removes it only after the build has settled.
    """
    captured_inputs = operation_run / 'inputs'
    build_plan = read_record(captured_inputs / plan_filename)
    image_aliases: dict[str, str] = {}

    for target_plan in build_plan['target'].values():
        for (context_name, context_reference) in target_plan.get('contexts', {}).items():
            if context_reference.startswith('docker-image://'):
                source_image = image_id(context_reference.removeprefix('docker-image://'))

                image_aliases.setdefault(
                    source_image,
                    f'nmr-provider-tools/build-input:{operation_run.name}-{Path(plan_filename).stem}-{len(image_aliases)}',
                )

                target_plan['contexts'][context_name] = 'docker-image://' + image_aliases[source_image]

        if 'PYTHON_BASE' in target_plan.get('args', {}):
            source_image = image_id(target_plan['args']['PYTHON_BASE'])

            image_aliases.setdefault(
                source_image,
                f'nmr-provider-tools/build-input:{operation_run.name}-{Path(plan_filename).stem}-{len(image_aliases)}',
            )

            target_plan['args']['PYTHON_BASE'] = image_aliases[source_image]

    write_arguments(
        captured_inputs / 'build-aliases.argv',
        [
            argument
            for (image_identifier, image_alias) in image_aliases.items()
            for argument in (image_identifier, image_alias)
        ],
    )

    write_record(captured_inputs / 'build-execution.json', build_plan)


def installed_arguments(operation_run: Path) -> None:
    """Keep the complete selection while relocating verified wheels into BuildKit."""

    write_arguments(
        operation_run / 'inputs/command.argv',
        [
            'check',
            '--lock',
            '/stage/wheelhouse.lock',
            '--pool',
            '/pool',
            '--requirements',
            '/scratch/install.txt',
            '--destination-map',
            '/stage/destinations.json',
        ],
    )


def retain_os_packages(operation_run: Path, *, publish: bool) -> None:
    """APT admits downloads; retain their exact bytes for the offline installer."""
    captured_inputs = operation_run / 'inputs'
    os_context = captured_inputs / 'os_packages'

    os_context.mkdir(exist_ok=True)

    if not (captured_inputs / 'os-pool.txt').exists():
        return

    os_pool = Path((captured_inputs / 'os-pool.txt').read_text().strip())

    if publish:
        package_digests = {package_path.name: digest(package_path) for package_path in sorted(os_pool.glob('*.deb'))}

        write_record(os_pool / 'selection.json', package_digests)
    else:
        package_digests = read_record(os_pool / 'selection.json')

    for (package_name, expected_digest) in package_digests.items():
        if not ((Path(package_name).name == package_name) and package_name.endswith('.deb')):
            raise ValueError(f'Cannot retain OS package: {package_name!r} is not a .deb filename')

        observed_digest = copy_input(input_path=os_pool / package_name, captured_path=os_context / package_name)

        if not (observed_digest == expected_digest):
            raise ValueError(f'Cannot retain OS package {package_name}: cached bytes changed since acquisition')


def capture_tests(*, repository_root: Path, operation_run: Path) -> None:
    """Retain editable test source before choosing its declared environment."""
    captured_inputs = operation_run / 'inputs'

    source_digest = materialize_checkout(
        repository_root=repository_root,
        capture_directory=captured_inputs / 'repository'
    )

    # Use the helper from the same snapshot, not a second read of live source.
    engine_relative_path = Path(__file__).resolve().relative_to(repository_root).with_name('test_suite.py')

    copy_input(
        input_path=captured_inputs / 'repository' / engine_relative_path,
        captured_path=captured_inputs / 'test_suite.py',
    )

    write_record(operation_run / 'tests.json', {'source_sha256': source_digest})


def select_test_image(*, repository_root: Path, operation_run: Path, profile_name: str, engine_endpoint: str) -> None:
    """A built application uses its published output; a library uses its declared environment."""
    captured_inputs = operation_run / 'inputs'
    selected_service = read_record(captured_inputs / 'test-profiles.json')['x-build-targets'][profile_name]

    if 'build' in selected_service:
        (captured_inputs / 'test-image.id').write_text(
            selected_build_image(
                repository_root,
                profile_name,
                engine_endpoint,
                provenance_path=captured_inputs / 'test-image.source.json',
            )
            + '\n'
        )
    elif 'x-package' in selected_service:
        # The shell prepares this complete environment under the same lease.
        (captured_inputs / 'test-environment.profile').write_text(profile_name + '\n')
    else:
        (captured_inputs / 'test-image.id').write_text(
            acquired_image(repository_root, engine_endpoint, selected_service['image']) + '\n'
        )


def selected_build_image(
    repository_root: Path,
    profile_name: str,
    engine_endpoint: str,
    *,
    provenance_path: Path | None = None
) -> str:
    """Select the single immutable image published for the requested environment."""

    with selected_output(repository_root, 'build', engine_endpoint, profile_name) as (record_path, build_facts):
        selected_ids = {image_id(build_output['id']) for build_output in build_facts['images']}

        if len(selected_ids) != 1:
            raise ValueError(f'Cannot select {profile_name}: its build output must name exactly one image')

        if provenance_path is not None:
            build_request = read_record(record_path.parent / 'inputs/request.json')

            write_record(
                provenance_path,
                {
                    'run': record_path.parent.name,
                    'revision': build_request['revision'],
                    'image': next(iter(selected_ids)),
                },
            )

        return next(iter(selected_ids))


def record_test_image(operation_run: Path) -> None:
    """Bind the observed immutable image to this test run before dispatch."""
    test_record = read_record(operation_run / 'tests.json')
    test_record['image'] = image_id(read_record(operation_run / 'inputs/test-image.json')['id'])

    write_record(operation_run / 'tests.json', test_record)


def test_arguments(operation_run: Path, suite_name: str) -> None:
    """Project the selected offline Compose test service through existing grants."""
    from deployment import service_probe

    captured_inputs = operation_run / 'inputs'
    rendered_test_compose = read_record(captured_inputs / 'test-compose.json')

    if suite_name not in rendered_test_compose['services']:
        raise ValueError(f'Cannot run test suite {suite_name!r}: it is absent from compose/test.yml')

    test_service = rendered_test_compose['services'][suite_name]

    if test_service.get('network_mode') != 'none':
        raise ValueError(f'Cannot run offline tests: {suite_name} must declare network_mode: none')

    if test_service.get('depends_on'):
        raise ValueError(f'Cannot run {suite_name!r} as one offline worker: it declares dependent services')

    # A build declaration does not grant worker runtime capabilities. The exact
    # image was selected from the same profile's published build record.
    test_service.pop('build', None)

    observed_image = read_record(captured_inputs / 'test-image.json')

    if observed_image['id'] != read_record(operation_run / 'tests.json')['image']:
        raise ValueError('Cannot run tests: inspected image differs from the selected build output')

    service_probe(
        rendered_test_compose,
        suite_name,
        observed_image,
        captured_inputs / 'test',
        test_service['command'],
        test_service.get('volumes', []),
        include_devices=True,
        readonly_mounts=False,
    )


def test_identity(operation_run: Path, suite_name: str) -> None:
    """Use an explicit Python bootstrap when the selected test image is not Python."""
    captured_inputs = operation_run / 'inputs'

    # Runtime grants use normalized services; the retained authored map supplies
    # the optional bootstrap identity for non-Python test images.
    selected_service = read_record(captured_inputs / 'test-compose.json')['x-test-suites'][suite_name]

    identity_declaration = selected_service.get('x-identity')

    if identity_declaration is None:
        probe_image = (captured_inputs / 'test-image.id').read_text().strip()
        probe_interpreter = '/usr/local/bin/python'
    else:
        probe_image = acquired_image(
            operation_run.parent.parent,
            read_record(captured_inputs / 'request.json')['engine'],
            identity_declaration['image'],
        )

        probe_interpreter = identity_declaration['interpreter']

        if not (isinstance(probe_interpreter, str) and PurePosixPath(probe_interpreter).is_absolute()):
            raise ValueError(f'Cannot map {suite_name} test user: declare an absolute Python identity interpreter')

    write_arguments(captured_inputs / 'test.identity', [probe_image, probe_interpreter])


def main(phase_arguments: list[str]) -> None:
    """Dispatch the shell owner's fixed phases with explicit argument shapes."""

    match phase_arguments:
        case ['test-source', repository_directory, operation_directory]:
            capture_tests(
                repository_root=Path(repository_directory),
                operation_run=Path(operation_directory),
            )
        case ['test-selection', repository_directory, operation_directory, profile_name, endpoint]:
            select_test_image(
                repository_root=Path(repository_directory),
                operation_run=Path(operation_directory),
                profile_name=profile_name,
                engine_endpoint=endpoint,
            )
        case ['test-image', operation_directory]:
            record_test_image(Path(operation_directory))
        case ['test-identity', operation_directory, suite_name]:
            test_identity(Path(operation_directory), suite_name)
        case ['test-arguments', operation_directory, suite_name]:
            test_arguments(Path(operation_directory), suite_name)
        case ['source', repository_directory, operation_directory, *source_selectors]:
            operation_run = Path(operation_directory)

            if source_selectors:
                source_inventory = materialize_git(
                    repository_root=Path(repository_directory),
                    source_revision=read_record(operation_run / 'inputs/request.json')['revision'],
                    capture_directory=operation_run / 'inputs/repository',
                    source_selectors=source_selectors,
                )

                write_record(operation_run / 'inputs/source.json', {'files': source_inventory})
            else:
                source_digest = materialize_checkout(
                    repository_root=Path(repository_directory),
                    capture_directory=operation_run / 'inputs/repository',
                )

                write_record(operation_run / 'inputs/source.json', {'sha256': source_digest})
        case [
            'snapshot',
            repository_directory,
            operation_directory,
            source_operation,
            source_profile,
            engine_endpoint,
            source_subdirectory,
            destination_subdirectory,
            *member_names,
        ]:
            snapshot_output(
                repository_root=Path(repository_directory),
                operation_run=Path(operation_directory),
                source_operation=source_operation,
                source_profile=source_profile,
                engine_endpoint=engine_endpoint,
                source_subdirectory=source_subdirectory,
                destination_subdirectory=destination_subdirectory,
                member_names=member_names,
            )
        case [
            'snapshot-run',
            repository_directory,
            operation_directory,
            selected_name,
            source_operation,
            source_profile,
            engine_endpoint,
            retirement_receipt,
            source_subdirectory,
            destination_subdirectory,
            *member_names,
        ]:
            snapshot_named_output(
                repository_root=Path(repository_directory),
                operation_run=Path(operation_directory),
                selected_name=selected_name,
                source_operation=source_operation,
                source_profile=source_profile,
                engine_endpoint=engine_endpoint,
                retirement_receipt=retirement_receipt,
                source_subdirectory=source_subdirectory,
                destination_subdirectory=destination_subdirectory,
                member_names=member_names,
            )
        case ['profiles']:
            rendered_services = json.load(sys.stdin)['x-build-targets']

            print(
                *(
                    profile_name
                    for (profile_name, service_declaration) in rendered_services.items()
                    if ('x-package' in service_declaration) or ('build' in service_declaration)
                ),
                sep='\n',
            )
        case ['package-required', profile_name]:
            print('true' if 'x-package' in json.load(sys.stdin)['x-build-targets'][profile_name] else 'false')
        case ['test-pool-required', profile_name]:
            selected_service = json.load(sys.stdin)['x-build-targets'][profile_name]

            print('true' if ('x-package' in selected_service) and ('build' not in selected_service) else 'false')
        case ['image-sources', declaration_filename]:
            # The native owner disconnects stdin; read the exact retained
            # declaration instead of relying on an inherited input stream.
            declared_images = set()

            for service_declaration in read_record(Path(declaration_filename))['x-build-targets'].values():
                package_intent = service_declaration.get('x-package', {})

                declared_images.update(
                    package_intent[image_role]
                    for image_role in ('base', 'resolver')
                    if image_role in package_intent
                )

                if ('build' not in service_declaration) and ('image' in service_declaration):
                    declared_images.add(service_declaration['image'])

                for build_context in service_declaration.get('build', {}).get('additional_contexts', {}).values():
                    if build_context.startswith('docker-image://'):
                        declared_images.add(build_context.removeprefix('docker-image://'))

            print(*(immutable_image(image_reference) for image_reference in sorted(declared_images)), sep='\n')
        case ['acquired-image', repository_directory, engine_endpoint, image_reference]:
            print(acquired_image(Path(repository_directory), engine_endpoint, image_reference))
        case ['selected-image', repository_directory, profile_name, engine_endpoint]:
            print(selected_build_image(Path(repository_directory), profile_name, engine_endpoint))
        case ['build-aliases', operation_directory, plan_filename]:
            prepare_build_aliases(Path(operation_directory), plan_filename)
        case ['select', repository_directory, operation_directory, *selection_arguments]:
            package_selection(
                repository_root=Path(repository_directory),
                operation_run=Path(operation_directory),
                selection_arguments=selection_arguments,
            )
        case ['declaration', repository_directory, operation_directory, package_action]:
            capture_declaration(
                repository_root=Path(repository_directory),
                run_directory=Path(operation_directory),
                package_action=package_action,
            )
        case ['capture', repository_directory, operation_directory, wheel_directory, package_action]:
            capture_package(
                repository_root=Path(repository_directory),
                operation_run=Path(operation_directory),
                wheel_pool=Path(wheel_directory),
                package_action=package_action,
            )
        case ['arguments', operation_directory, package_action, *upgrade_packages]:
            package_arguments(Path(operation_directory), package_action, upgrade_packages)
        case ['resolved', operation_directory]:
            resolved_lock(Path(operation_directory))
        case ['apply', repository_directory, operation_directory, *reviewed_selection]:
            (selected_run,) = reviewed_selection or [None]

            apply_lock(
                repository_root=Path(repository_directory),
                operation_run=Path(operation_directory),
                selected_run=selected_run,
            )
        case ['resolver', operation_directory]:
            environment_plan(Path(operation_directory), 'resolver', resolver=True)
        case ['environment', operation_directory, profile_name]:
            environment_plan(Path(operation_directory), profile_name)
        case ['application-result', repository_directory, operation_directory]:
            observe_lock_application(
                repository_root=Path(repository_directory),
                operation_run=Path(operation_directory)
            )
        case ['contexts', repository_directory, operation_directory, profile_name]:
            capture_contexts(
                repository_root=Path(repository_directory),
                run_directory=Path(operation_directory),
                profile_name=profile_name,
            )
        case ['export', repository_directory, operation_directory, wheel_directory]:
            export_wheels(
                repository_root=Path(repository_directory),
                run_directory=Path(operation_directory),
                wheel_pool=Path(wheel_directory),
            )
        case ['installation', operation_directory]:
            installed_arguments(Path(operation_directory))
        case ['os-capture', operation_directory]:
            retain_os_packages(Path(operation_directory), publish=False)
        case ['os-publish', operation_directory]:
            retain_os_packages(Path(operation_directory), publish=True)
        case ['identity', operation_directory, bake_target_name, metadata_filename]:
            captured_inputs = Path(operation_directory) / 'inputs'
            build_metadata = json.loads(read_regular_file(captured_inputs / 'scratch' / metadata_filename)[0])
            image_identity = image_id(build_metadata[bake_target_name]['containerimage.digest'])

            (captured_inputs / 'candidate.id').write_text(image_identity + '\n')
        case ['admit', operation_directory, profile_name]:
            captured_inputs = Path(operation_directory) / 'inputs'
            image_identity = read_image_id(captured_inputs / 'image-observed')

            (captured_inputs / 'image.id').write_text(image_identity + '\n')
            image_tags = read_record(captured_inputs / 'build-execution.json')['target'][profile_name].get('tags', [])

            if not (
                isinstance(image_tags, list) and
                all(
                    (isinstance(image_tag, str) and image_tag)
                    for image_tag in image_tags
                )
            ):
                raise ValueError('Cannot publish image output: target tags must be nonempty strings')

            write_record(captured_inputs / 'image-tags.json', image_tags)
        case _:
            raise ValueError(f'Cannot run package/build phase: unexpected arguments {phase_arguments!r}')


if __name__ == '__main__':
    main(sys.argv[1:])
