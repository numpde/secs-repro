"""Stream caller-selected regular files as a verified tar build context.

The caller must check this producer's status as well as the builder's status.
Bytes already written to the output cannot be withdrawn after a late failure.
"""

import argparse
import ctypes
import hashlib
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import tarfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import PurePosixPath
from typing import BinaryIO


_PRIVATE_SOURCE_COMPONENTS = ('.agents', '.aws', '.codex')

PRIVATE_SOURCE_PATHS = (
    *_PRIVATE_SOURCE_COMPONENTS,
    '.idea',
    'release-artifacts',
    'secrets',
    'tmp',
    'weights',
    'config/deployments',
)


def is_private_source_path(relative_path: str) -> bool:
    """Identify private path components and exact root-relative private trees."""
    source_path = PurePosixPath(relative_path)

    if any((component in _PRIVATE_SOURCE_COMPONENTS) for component in source_path.parts):
        return True

    return any(
        ((relative_path == private_path) or relative_path.startswith(private_path + '/'))
        for private_path in PRIVATE_SOURCE_PATHS
    )


def _context_files(context_manifest: object) -> dict[str, tuple[pathlib.Path, str, bool]]:
    # repo-check: retain-type-guard -- The standard-library-only context entrypoint cannot import require_instance.
    if not isinstance(context_manifest, (required_field_type := list)):
        raise TypeError(f"Cannot stream context: {type(context_manifest)=} ≠ {required_field_type=}; provide a list of file entries.")

    context_files = {}

    for file_entry in context_manifest:
        (archive_path, input_file, file_sha256, is_executable) = _context_file(file_entry)

        if not (archive_path not in context_files):
            raise ValueError(f"Cannot stream {archive_path=!r}: it occurs more than once in the manifest.")

        context_files[archive_path] = (input_file, file_sha256, is_executable)

    for archive_path in context_files:
        for archive_parent in PurePosixPath(archive_path).parents:
            if not (archive_parent.as_posix() not in context_files):
                raise ValueError(f"Cannot stream {archive_path=!r}: file {archive_parent.as_posix()=!r} occupies its parent path.")

    return context_files


def _context_file(file_entry: object) -> tuple[str, pathlib.Path, str, bool]:
    """Admit one declared tar member before opening any source file."""

    # repo-check: retain-type-guard -- The standard-library-only context entrypoint cannot import require_instance.
    if not isinstance(file_entry, (required_field_type := dict)):
        raise TypeError(f"Cannot stream context: {type(file_entry)=} ≠ {required_field_type=}; each file entry must be a mapping.")

    if not (set(file_entry) == {"path", "destination", "sha256", "executable"}):
        raise ValueError(f"Cannot stream context: {set(file_entry)=} must contain exactly path, destination, sha256 and executable.")

    archive_path = file_entry["destination"]

    # repo-check: retain-type-guard -- The standard-library-only context entrypoint cannot import require_instance.
    if not isinstance(archive_path, (required_field_type := str)):
        raise TypeError(f"Cannot stream context: {type(archive_path)=} ≠ {required_field_type=}; each destination must be a string.")

    relative_archive_path = PurePosixPath(archive_path)

    if not (
        relative_archive_path.parts and
        not relative_archive_path.is_absolute() and
        (str(relative_archive_path) == archive_path) and
        (".." not in relative_archive_path.parts) and
        ("\\" not in archive_path) and
        (re.search(r'[\x00-\x1f\x7f]', archive_path) is None)
    ):
        raise ValueError(f"Cannot stream {archive_path=!r}: use a canonical relative path without dot segments or control characters.")

    input_file = file_entry["path"]

    # repo-check: retain-type-guard -- The standard-library-only context entrypoint cannot import require_instance.
    if not isinstance(input_file, (required_field_type := str)):
        raise TypeError(f"Cannot stream {archive_path=!r}: {type(input_file)=} ≠ {required_field_type=}; path must be a nonempty string.")

    if not (input_file):
        raise TypeError(f"Cannot stream {archive_path=!r}: {input_file=!r} must be a nonempty string.")

    file_sha256 = file_entry["sha256"]

    # repo-check: retain-type-guard -- The standard-library-only context entrypoint cannot import require_instance.
    if not isinstance(file_sha256, (required_field_type := str)):
        raise TypeError(f"Cannot stream {archive_path=!r}: {type(file_sha256)=} ≠ {required_field_type=}; sha256 must be a string.")

    if not re.fullmatch(r"[0-9a-f]{64}", file_sha256):
        raise ValueError(f"Cannot stream {archive_path=!r}: {file_sha256=!r} must contain 64 lowercase hexadecimal characters.")

    is_executable = file_entry["executable"]

    # repo-check: retain-type-guard -- The standard-library-only context entrypoint cannot import require_instance.
    if not isinstance(is_executable, (required_field_type := bool)):
        raise TypeError(f"Cannot stream {archive_path=!r}: {type(is_executable)=} ≠ {required_field_type=}; executable must be a boolean.")

    return (archive_path, pathlib.Path(input_file), file_sha256, is_executable)


def _open_source(input_file: pathlib.Path) -> int:
    """Walk from the root using directory descriptors so no component follows links."""
    path_components = input_file.absolute().parts
    directory_fd = os.open(path_components[0], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    try:
        for path_component in path_components[1:-1]:
            child_directory_fd = os.open(
                path_component,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=directory_fd
            )

            os.close(directory_fd)
            directory_fd = child_directory_fd

        return os.open(path_components[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    finally:
        os.close(directory_fd)


class _HashReader:
    def __init__(self, input_stream: BinaryIO) -> None:
        self.input_stream = input_stream
        self.digest = hashlib.sha256()

    def read(self, read_size: int) -> bytes:
        input_chunk = self.input_stream.read(read_size)

        self.digest.update(input_chunk)

        return input_chunk


class _ContextOutput:
    def __init__(self, output_stream: BinaryIO) -> None:
        self.output_stream = output_stream
        self.written_bytes = 0

    def tell(self) -> int:
        return self.written_bytes

    def write(self, output_bytes: bytes) -> int:
        written_bytes = self.output_stream.write(output_bytes)

        if not (written_bytes == len(output_bytes)):
            raise OSError(f"Cannot complete context output: write accepted {written_bytes=!r} of {len(output_bytes)=} bytes.")

        self.written_bytes += written_bytes

        return written_bytes


def stream_context(context_manifest: object, output_stream: BinaryIO) -> None:
    """Emit one tar stream; success requires hashes of all emitted file bytes to match.

    File contents are read in bounded chunks. The captured manifest owns archive
    destinations and executable modes; source permissions do not set tar modes.
    The output remains open and may contain partial bytes when this function raises.
    """
    context_files = _context_files(context_manifest)

    # Direct writes avoid tar's stream buffer and its finalizer flushing after
    # failure. The context manager writes the archive trailer only on success.
    with tarfile.open(fileobj=_ContextOutput(output_stream), mode="w", format=tarfile.PAX_FORMAT) as context_archive:
        for (archive_path, (input_file, expected_sha256, is_executable)) in sorted(context_files.items()):
            input_fd = _open_source(input_file)

            with os.fdopen(input_fd, "rb") as input_stream:
                file_metadata = os.fstat(input_stream.fileno())

                if not stat.S_ISREG(file_metadata.st_mode):
                    raise ValueError(f"Cannot stream {archive_path=!r} from {str(input_file)=!r}: the source must be a regular file.")

                tar_member = tarfile.TarInfo(archive_path)
                tar_member.size = file_metadata.st_size

                # silent-defaults: allow-contract -- The manifest executable flag selects the normalized archive mode.
                tar_member.mode = 0o755 if is_executable else 0o644

                hash_reader = _HashReader(input_stream)

                context_archive.addfile(tar_member, hash_reader)
                actual_sha256 = hash_reader.digest.hexdigest()

                if not (actual_sha256 == expected_sha256):
                    raise ValueError(
                        f"Cannot complete context {archive_path=!r}: emitted SHA-256 {actual_sha256=!s} "
                        f"differs from manifest SHA-256 {expected_sha256=!s}; output may already contain file bytes."
                    )

                if not (input_stream.read(1) == b""):
                    raise ValueError(f"Cannot complete context {archive_path=!r}: the source grew during streaming; output may already contain file bytes.")

    output_stream.flush()


def source_git(repository_root: pathlib.Path, *git_arguments: str, allow_local_transport: bool = False) -> bytes:
    """Run Git without ambient configuration; only snapshot fetches permit file transport."""

    git_environment = {
        variable_name: variable_value
        for (variable_name, variable_value) in os.environ.items()
        if not variable_name.startswith('GIT_')
    }

    git_environment.update(
        GIT_CONFIG_NOSYSTEM='1',
        GIT_CONFIG_GLOBAL='/dev/null',
        GIT_NO_REPLACE_OBJECTS='1',
        GIT_ALLOW_PROTOCOL='file' if allow_local_transport else '',
        GIT_TERMINAL_PROMPT='0',
        GIT_LITERAL_PATHSPECS='1',
    )

    return subprocess.check_output(
        [
            'git',
            '-c',
            'core.hooksPath=/dev/null',
            '-c',
            'core.fsmonitor=false',
            '-C',
            str(repository_root),
            *git_arguments,
        ],
        env=git_environment,
    )


def _source_relative(git_path_text: str) -> PurePosixPath:
    relative_source_path = PurePosixPath(git_path_text)

    if not (
        (git_path_text) and
        not relative_source_path.is_absolute() and
        (str(relative_source_path) == git_path_text) and
        ('..' not in relative_source_path.parts) and
        (re.search(r'[\x00-\x1f\x7f]', git_path_text) is None)
    ):
        raise ValueError(f'Unsafe source path: {git_path_text!r}')

    return relative_source_path


def resolve_context_path(repository_root: pathlib.Path, context_name: str) -> str:
    """Resolve local Bake contexts against its original working directory."""
    repository_root = pathlib.Path(repository_root).resolve(strict=True)
    context_path = pathlib.Path(context_name)

    if not context_path.is_absolute():
        context_path = repository_root / context_path

    # Lexical normalization permits Dockerfiles outside context but inside root.
    context_path = pathlib.Path(os.path.normpath(context_path))

    if not context_path.is_relative_to(repository_root):
        raise ValueError(f'Build source escapes checkout: {context_name!r}')

    checked_path = repository_root

    for path_component in context_path.relative_to(repository_root).parts:
        checked_path /= path_component

        if checked_path.is_symlink():
            raise ValueError(f'Build source traverses link: {context_name!r}')

    return context_path.relative_to(repository_root).as_posix()


@contextmanager
def open_regular_file(input_file: pathlib.Path) -> Iterator[BinaryIO]:
    """Open a regular input without following links, including in parent paths."""
    input_fd = _open_source(input_file)

    with os.fdopen(input_fd, 'rb') as input_stream:
        file_metadata = os.fstat(input_stream.fileno())

        if not stat.S_ISREG(file_metadata.st_mode):
            raise ValueError(f'Source is not regular: {input_file}')

        yield input_stream


def read_regular_file(input_file: pathlib.Path) -> tuple[bytes, int]:
    """Read a small declared input through the same admission as streamed wheels."""

    with open_regular_file(input_file) as input_stream:
        return (input_stream.read(), os.fstat(input_stream.fileno()).st_mode)


def _committed_source_objects(
    *,
    repository_root: pathlib.Path,
    source_revision: str,
    source_selectors: Sequence[str],
) -> tuple[list[tuple[PurePosixPath, str, bytes]], list[tuple[PurePosixPath, str]]]:
    """Read admitted regular Git objects from the explicitly selected revision."""

    if not re.fullmatch(r'[0-9a-f]{40}', source_revision):
        raise ValueError('Source revision must be a full commit ID')

    source_selectors = tuple(str(_source_relative(git_path_text)) for git_path_text in source_selectors)

    if not source_selectors:
        raise ValueError('Source selectors are empty')

    tree_listing = source_git(repository_root, 'ls-tree', '-r', '-z', source_revision, '--', *source_selectors)
    source_blobs = []
    source_gitlinks = []

    for tree_entry in tree_listing.split(b'\0'):
        if not tree_entry:
            continue

        (entry_header, encoded_path) = tree_entry.split(b'\t', 1)
        (git_mode, object_kind, object_sha) = entry_header.decode('ascii').split()
        relative_path = _source_relative(encoded_path.decode('utf-8'))

        if (git_mode == '160000') and (object_kind == 'commit'):
            source_gitlinks.append((relative_path, object_sha))
            continue

        if not ((git_mode in ('100644', '100755')) and (object_kind == 'blob')):
            raise ValueError(f'Caller must admit nonregular source explicitly: {relative_path} ({git_mode})')

        blob_bytes = source_git(repository_root, 'cat-file', 'blob', object_sha)

        source_blobs.append((relative_path, git_mode, blob_bytes))

    selected_paths = [str(relative_path) for (relative_path, *_) in (*source_blobs, *source_gitlinks)]

    for source_selector in source_selectors:
        if not any(
            (
                (selected_path == source_selector) or
                selected_path.startswith(source_selector.rstrip('/') + '/') or
                (source_selector == '.')
            )
            for selected_path in selected_paths
        ):
            raise ValueError(f'Source selector matches no blobs: {source_selector}')

    return (source_blobs, source_gitlinks)


def _materialize_git_objects(
    capture_directory: pathlib.Path,
    source_blobs: list[tuple[PurePosixPath, str, bytes]],
    source_gitlinks: list[tuple[PurePosixPath, str]],
) -> list[dict[str, str]]:
    """Write the same admitted objects for checkout and parent-pinned capture."""
    capture_directory.mkdir(mode=0o755)
    capture_directory.chmod(0o755)
    source_inventory = []

    def prepare_parent(relative_path: PurePosixPath) -> pathlib.Path:
        destination = capture_directory / relative_path
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o755)

        for parent in destination.parents:
            if parent == capture_directory:
                break

            parent.chmod(0o755)

        return destination

    for (relative_path, git_mode, blob_bytes) in source_blobs:
        captured_file = prepare_parent(relative_path)

        with captured_file.open('xb') as captured_stream:
            captured_stream.write(blob_bytes)

        captured_file.chmod(int(git_mode[-3:], 8))

        source_inventory.append(
            {'path': str(relative_path), 'mode': git_mode, 'sha256': hashlib.sha256(blob_bytes).hexdigest()}
        )

    for (relative_path, object_sha) in source_gitlinks:
        placeholder = prepare_parent(relative_path)
        placeholder.mkdir(mode=0o755)
        placeholder.chmod(0o755)
        source_inventory.append({'path': str(relative_path), 'mode': '160000', 'revision': object_sha})

    return source_inventory


def materialize_git(
    *,
    repository_root: pathlib.Path,
    source_revision: str,
    capture_directory: pathlib.Path,
    source_selectors: Sequence[str],
) -> list[dict[str, str]]:
    """Copy committed blobs only when selected checkout bytes and modes agree."""
    repository_root = pathlib.Path(repository_root)

    (source_blobs, source_gitlinks) = _committed_source_objects(
        repository_root=repository_root,
        source_revision=source_revision,
        source_selectors=source_selectors,
    )

    for (relative_path, git_mode, blob_bytes) in source_blobs:
        (checkout_bytes, checkout_mode) = read_regular_file(repository_root / relative_path)

        if not ((checkout_bytes == blob_bytes) and (bool(checkout_mode & 0o111) == (git_mode == '100755'))):
            raise ValueError(f'Selected source differs from commit: {relative_path}')

    return _materialize_git_objects(pathlib.Path(capture_directory), source_blobs, source_gitlinks)


def materialize_gitlink(
    *,
    repository_root: pathlib.Path,
    source_revision: str,
    capture_directory: pathlib.Path,
) -> list[dict[str, str]]:
    """Export a parent-pinned Gitlink without reading or changing its worktree."""
    repository_root = pathlib.Path(repository_root).absolute()

    if repository_root != repository_root.resolve(strict=True):
        raise ValueError(f'Cannot capture Gitlink {repository_root}: its path traverses a link')

    selected_checkout = pathlib.Path(source_git(repository_root, 'rev-parse', '--show-toplevel').decode().strip())

    if selected_checkout != repository_root:
        raise ValueError(f'Cannot capture Gitlink {repository_root}: Git selected checkout {selected_checkout}')

    (source_blobs, source_gitlinks) = _committed_source_objects(
        repository_root=repository_root,
        source_revision=source_revision,
        source_selectors=['.'],
    )

    return _materialize_git_objects(pathlib.Path(capture_directory), source_blobs, source_gitlinks)


def materialize_checkout(*, repository_root: pathlib.Path, capture_directory: pathlib.Path) -> str:
    """Capture editable test source with private Git metadata, following Peak's donor.

    Git owns tracked/nonignored membership. Links are copied as links, never
    followed; initialized Gitlinks receive the same independent capture. Repeat
    the inventory after capture so an editor race cannot publish mixed inputs.
    """

    # An uninitialized submodule otherwise makes Git silently select its parent.
    # Admit the actual checkout before capturing its files or object database.
    if not (repository_root.absolute() == repository_root.resolve(strict=True)):
        raise ValueError(f'Cannot capture checkout {repository_root}: its path traverses a link')

    repository_root = repository_root.absolute()
    selected_checkout = pathlib.Path(source_git(repository_root, 'rev-parse', '--show-toplevel').decode().strip())

    if not (selected_checkout == repository_root):
        raise ValueError(f'Cannot capture {repository_root}: Git selected checkout {selected_checkout}')

    source_revision = source_git(repository_root, 'rev-parse', '--verify', 'HEAD').decode().strip()

    if capture_directory.exists():
        raise ValueError(f'Test snapshot destination already exists: {capture_directory}')

    # Git metadata also contains HEAD's files, even if the index deleted them.
    # Refuse private roots before fetching those objects into the test snapshot.
    committed_paths = source_git(repository_root, 'ls-tree', '-r', '-z', '--name-only', source_revision)

    for committed_path in committed_paths.split(b'\0'):
        relative_path = committed_path.decode()

        if is_private_source_path(relative_path):
            raise ValueError(f'Tracked private input cannot enter a test snapshot: {relative_path}')

    submodule_paths = set()

    for tree_entry in source_git(repository_root, 'ls-files', '--stage', '-z').split(b'\0'):
        if tree_entry and tree_entry.startswith(b'160000 '):
            submodule_paths.add(tree_entry.split(b'\t', 1)[1].decode())

    def inventory() -> list[tuple[str, int, str]]:
        source_entries = []
        listed_paths = source_git(repository_root, 'ls-files', '-z', '--cached', '--others', '--exclude-standard')
        tracked_paths = set(source_git(repository_root, 'ls-files', '-z', '--cached').split(b'\0'))

        for encoded_path in sorted(set(listed_paths.split(b'\0')) - {b''}):
            relative_path = str(_source_relative(encoded_path.decode()))

            if is_private_source_path(relative_path):
                if encoded_path in tracked_paths:
                    raise ValueError(f'Tracked private input cannot enter a test snapshot: {relative_path}')

                continue

            if relative_path in submodule_paths:
                continue

            input_path = repository_root / relative_path

            try:
                source_stat = input_path.lstat()
            except FileNotFoundError:
                continue  # Preserve a working-tree deletion rather than resurrecting HEAD.

            if input_path.parent.resolve(strict=True) != input_path.parent:
                raise ValueError(f'Test source has a linked parent: {relative_path}')

            if stat.S_ISLNK(source_stat.st_mode):
                source_hash = hashlib.sha256(os.fsencode(os.readlink(input_path))).hexdigest()
            else:
                source_hasher = hashlib.sha256()

                with open_regular_file(input_path) as input_stream:
                    while input_chunk := input_stream.read(1024 * 1024):
                        source_hasher.update(input_chunk)

                source_hash = source_hasher.hexdigest()

            source_entries.append((relative_path, source_stat.st_mode, source_hash))

        return source_entries

    captured_inventory = inventory()

    capture_directory.mkdir(mode=0o755, parents=True)
    source_git(capture_directory, 'init', '--quiet')

    source_git(
        capture_directory,
        'fetch',
        '--quiet',
        '--depth=1',
        '--no-tags',
        '--no-write-fetch-head',
        '--',
        repository_root.as_uri(),
        source_revision,
        allow_local_transport=True,
    )

    source_git(capture_directory, 'update-ref', '--no-deref', 'HEAD', source_revision)
    source_git(capture_directory, 'read-tree', 'HEAD')

    for (relative_path, source_mode, expected_hash) in captured_inventory:
        input_path = repository_root / relative_path
        captured_path = capture_directory / relative_path

        captured_path.parent.mkdir(parents=True, exist_ok=True)

        if stat.S_ISLNK(source_mode):
            link_target = os.readlink(input_path)

            if hashlib.sha256(os.fsencode(link_target)).hexdigest() != expected_hash:
                raise ValueError(f'Test source changed during capture: {relative_path}')

            captured_path.symlink_to(link_target)
        else:
            copied_hash = hashlib.sha256()

            with open_regular_file(input_path) as input_stream, captured_path.open('xb') as output_stream:
                while input_chunk := input_stream.read(1024 * 1024):
                    copied_hash.update(input_chunk)
                    output_stream.write(input_chunk)

            captured_path.chmod(stat.S_IMODE(source_mode))

            if copied_hash.hexdigest() != expected_hash:
                raise ValueError(f'Test source changed during capture: {relative_path}')

    submodule_hashes = []

    for relative_path in sorted(submodule_paths):
        submodule_hashes.append(
            (
                relative_path,
                materialize_checkout(
                    repository_root=repository_root / relative_path,
                    capture_directory=capture_directory / relative_path
                ),
            )
        )

    if (
        (captured_inventory != inventory()) or
        (
            source_git(repository_root, 'rev-parse', '--verify', 'HEAD').decode().strip() != source_revision
        )
    ):
        raise ValueError('Test source changed during capture; retained snapshot is incomplete')

    return hashlib.sha256(json.dumps([source_revision, captured_inventory, submodule_hashes]).encode()).hexdigest()


def publish_file(staged_file: pathlib.Path, destination_file: pathlib.Path) -> None:
    """Link completed output without replacement and sync its directory entry.

    The recipe owns syncing file contents and retiring the worker before calling
    this host primitive, as it owns scientific admission and the destination.
    """
    source_metadata = staged_file.lstat()

    if not stat.S_ISREG(source_metadata.st_mode):
        raise ValueError(f"Cannot publish {staged_file=!s}: source must be a regular file")

    os.link(staged_file, destination_file, follow_symlinks=False)

    try:
        parent_descriptor = os.open(destination_file.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

        try:
            os.fsync(parent_descriptor)
        finally:
            os.close(parent_descriptor)

        published_metadata = destination_file.lstat()

        if (published_metadata.st_dev, published_metadata.st_ino) != (source_metadata.st_dev, source_metadata.st_ino):
            raise ValueError(f"Cannot confirm {destination_file=!s}: destination changed after publication")
    except (OSError, ValueError) as error:
        error.add_note(f"Publication created {destination_file=!s} before confirmation failed")
        raise


def publish_directory(staged_directory: pathlib.Path, destination_directory: pathlib.Path) -> None:
    """Atomically install a completed directory without replacing any destination.

    The operation owns worker retirement before calling this host primitive;
    scientific admission and the durable destination remain with its recipe.
    """
    source_metadata = staged_directory.lstat()

    if not stat.S_ISDIR(source_metadata.st_mode):
        raise ValueError(f"Cannot publish directory {staged_directory}: source is not an unlinked directory")

    process_library = ctypes.CDLL(None, use_errno=True)
    rename_directory = process_library.renameat2
    rename_directory.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename_directory.restype = ctypes.c_int

    if rename_directory(-100, os.fsencode(staged_directory), -100, os.fsencode(destination_directory), 1):
        publication_errno = ctypes.get_errno()

        raise OSError(publication_errno, os.strerror(publication_errno), str(destination_directory))

    for parent_directory in {staged_directory.parent, destination_directory.parent}:
        parent_descriptor = os.open(parent_directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

        try:
            os.fsync(parent_descriptor)
        finally:
            os.close(parent_descriptor)

    published_metadata = destination_directory.lstat()

    if not ((published_metadata.st_dev, published_metadata.st_ino) == (source_metadata.st_dev, source_metadata.st_ino)):
        raise ValueError(f"Cannot confirm directory publication: destination {destination_directory} changed after rename")


def main(command_arguments: Sequence[str] | None = None) -> int:
    """Write the admitted context to stdout and report export failures on stderr."""
    command_arguments = list(sys.argv[1:] if command_arguments is None else command_arguments)

    if command_arguments[:1] in (["publish-directory"], ["publish-file"]):
        publication_parser = argparse.ArgumentParser(description="Install completed output without replacement")

        publication_parser.add_argument("source", type=pathlib.Path)
        publication_parser.add_argument("destination", type=pathlib.Path)
        publication = publication_parser.parse_args(command_arguments[1:])

        if command_arguments[0] == "publish-file":
            publish_file(publication.source, publication.destination)
        else:
            publish_directory(publication.source, publication.destination)

        observed_publication = publication.destination.lstat()

        print(
            json.dumps(
                {
                    "destination": str(publication.destination),
                    "device": observed_publication.st_dev,
                    "inode": observed_publication.st_ino,
                }
            )
        )

        return 0

    argument_parser = argparse.ArgumentParser(description=__doc__)

    argument_parser.add_argument("--manifest", type=pathlib.Path, required=True)
    command_options = argument_parser.parse_args(command_arguments)

    try:
        with command_options.manifest.open(encoding="utf-8") as manifest_stream:
            context_manifest = json.load(manifest_stream)

        # Own an unbuffered descriptor so a broken pipe cannot be retried by
        # Python's stdout buffer during interpreter shutdown.
        with os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0) as output_stream:
            stream_context(context_manifest, output_stream)
    # silent-defaults: allow-exception-outcome -- Export failures return nonzero after reporting the cause; partial output is never success.
    except (OSError, ValueError, TypeError, tarfile.TarError) as export_failure:
        # diagnostic-flow: allow-exception-text-flattening -- Final operator stderr describes the admitted local export; partial tar bytes remain a failed result; proof=tests/repository/test_acquisition_context.py::ContextTests.test_cli_late_hash_failure_is_nonzero
        print(f"Context export failed: {export_failure=!s}", file=sys.stderr)

        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
