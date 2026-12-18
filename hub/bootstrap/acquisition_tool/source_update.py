"""Authenticate shared host tools, install pinned releases and retain their inputs.

Only standard-library code runs before package acquisition. The checked-in
bootstrap authenticates archive bytes before reading candidate metadata.
Ordinary commands authenticate and lease their exact installed dependency;
network setup and bootstrap regeneration remain explicit commands.
"""

import argparse
import ctypes
import gzip
import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import stat
import sys
import tarfile
import tempfile
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import PurePosixPath
from typing import Any, Literal, NoReturn, TypedDict

if __name__ == "__main__":
    # Issued bundles keep the helper at their root
    # Direct isolated execution must expose that root before importing it
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from acquisition_tool.context import publish_directory
from hub.work import allocate_run, clean_runs, complete_run, directory_lease, read_record, write_record
from type_requirements import require_type
from provider_core.policy_defaults import policy_default


class PayloadFileMetadata(TypedDict):
    """Size, mode and digest recorded for one acquisition payload file."""

    sha256: str
    size: int
    mode: int


class AcquisitionManifest(TypedDict):
    """The manifest shape validated by read_manifest before its callers use it."""

    release_version: str
    source_revision: str
    payload_files: dict[str, PayloadFileMetadata]
    dependency_inputs: dict[str, str]


class ReleasePin(TypedDict):
    """One release's download identity and independently verifiable installed inventory."""

    version: str
    archive_sha256: str
    manifest_sha256: str


def _version(release_version: object) -> bool:
    return (
        (type(release_version) is str) and
        (
            re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", release_version) is not None
        )
    )


def is_checksum(candidate_checksum: object) -> bool:
    """Recognize the SHA-256 spelling used by release pins and inventories."""

    return (type(candidate_checksum) is str) and (re.fullmatch(r"[0-9a-f]{64}", candidate_checksum) is not None)


def read_pin(release_pin_path: pathlib.Path) -> ReleasePin:
    """Read the consumer's expected release; downloads never rewrite this pin."""

    (pin_bytes, _) = _regular_bytes(pathlib.Path(release_pin_path))

    release_pin = json.loads(pin_bytes)

    require_type(release_pin, dict, error_factory=lambda diagnostic: TypeError(f"{release_pin_path=}; " + diagnostic))

    if not (set(release_pin) == {"version", "archive_sha256", "manifest_sha256"}):
        raise ValueError(
            f"Cannot read tooling release pin {release_pin_path}: require exactly "
            f"version, archive_sha256 and manifest_sha256; received fields {sorted(release_pin)!r}."
        )

    release_version = release_pin["version"]

    if not _version(release_version):
        raise ValueError(f"Acquisition {release_pin_path=}: {release_version=} must be X.Y.Z in ASCII digits without leading zeroes")

    for digest_field in ("archive_sha256", "manifest_sha256"):
        if not is_checksum(release_pin[digest_field]):
            raise ValueError(
                f"Cannot read tooling release pin {release_pin_path}: "
                f"{digest_field} must have 64 lowercase hexadecimal characters."
            )

    return release_pin


def _relative_name(acquisition_path: object) -> PurePosixPath:
    require_type(acquisition_path, str)

    if (not acquisition_path) or ("\0" in acquisition_path):
        raise ValueError(f"Acquisition path must be nonempty and contain no nulls: {acquisition_path=}")

    posix_path = PurePosixPath(acquisition_path)

    is_canonical_relative_path = (
        bool(posix_path.parts) and
        (not posix_path.is_absolute()) and
        (".." not in posix_path.parts) and
        (posix_path.as_posix() == acquisition_path)
    )

    if not is_canonical_relative_path:
        raise ValueError(f"Acquisition path is not canonical and relative: {acquisition_path=}")

    return posix_path


def read_manifest(
    manifest_json: str | bytes | bytearray,
    *,
    expected_sha256: str | None = None,
) -> AcquisitionManifest:
    """Admit the recorded inventory, excluding only the manifest's own bytes."""

    # Authenticate the inventory before interpreting any of its claimed files.
    if expected_sha256 is not None:
        manifest_bytes = manifest_json.encode('utf-8') if isinstance(manifest_json, str) else manifest_json
        observed_sha256 = hashlib.sha256(manifest_bytes).hexdigest()

        if not (observed_sha256 == expected_sha256):
            raise ValueError(f"Cannot admit tooling manifest: SHA-256 {observed_sha256} does not match the pinned {expected_sha256}.")

    manifest = json.loads(manifest_json)

    require_type(manifest, dict)

    required_manifest_fields = {
        "release_version",
        "source_revision",
        "payload_files",
        "dependency_inputs",
    }

    missing_manifest_fields = sorted(required_manifest_fields - set(manifest))
    unexpected_manifest_fields = sorted(set(manifest) - required_manifest_fields)

    if missing_manifest_fields or unexpected_manifest_fields:
        raise ValueError(f"Acquisition manifest {missing_manifest_fields=}; {unexpected_manifest_fields=}")

    manifest_release_version = manifest["release_version"]

    if not _version(manifest_release_version):
        raise ValueError(f"Acquisition manifest {manifest_release_version=} must be X.Y.Z in ASCII digits without leading zeroes")

    require_type((manifest_source_revision := manifest["source_revision"]), str)

    if not re.fullmatch(r"[0-9a-f]{40}", manifest_source_revision):
        raise ValueError(f"Acquisition manifest revision must be 40 lowercase hexadecimal characters: {manifest_source_revision=}")

    payload_files = manifest["payload_files"]

    require_type(payload_files, dict)

    if not payload_files:
        raise ValueError(f"{payload_files=} should be nonempty")

    if "acquisition-manifest.json" in payload_files:
        raise ValueError(f"{'acquisition-manifest.json' in payload_files=} should be False")

    for (acquisition_rel_path, entry) in payload_files.items():
        inventory_path = _relative_name(acquisition_rel_path)

        for parent in inventory_path.parents:
            if parent.as_posix() in payload_files:
                raise ValueError(f"Acquisition {acquisition_rel_path=} has an inventoried {parent=}")

        require_type(
            entry,
            dict,
            error_factory=lambda diagnostic, acquisition_rel_path=acquisition_rel_path: TypeError(
                f"{acquisition_rel_path=}; " + diagnostic
            ),
        )

        if set(entry) != {"sha256", "size", "mode"}:
            raise ValueError(f"Acquisition {acquisition_rel_path=}: metadata must contain exactly sha256, size and mode; {sorted(entry)=}")

        if not is_checksum(entry["sha256"]):
            raise ValueError(f"Acquisition {acquisition_rel_path=}: sha256 must have 64 lowercase hexadecimal characters")

        require_type(
            (entry_size := entry["size"]),
            int,
            error_factory=lambda diagnostic, acquisition_rel_path=acquisition_rel_path: TypeError(
                f"{acquisition_rel_path=}; " + diagnostic
            ),
        )

        if not (0 <= entry["size"]):
            raise ValueError(f"Acquisition {acquisition_rel_path=}: {entry_size=} must be nonnegative")

        require_type(
            (entry_mode := entry["mode"]),
            int,
            error_factory=lambda diagnostic, acquisition_rel_path=acquisition_rel_path: TypeError(
                f"{acquisition_rel_path=}; " + diagnostic
            ),
        )

        if not (entry["mode"] in (0o644, 0o755)):
            raise ValueError(f"Acquisition {acquisition_rel_path=}: {entry_mode=:o} (octal); JSON mode must be 420 or 493")

    dependencies = manifest["dependency_inputs"]

    require_type(dependencies, dict)

    for (dependency_name, dependency_sha256) in dependencies.items():
        require_type(dependency_name, str)

        require_type(
            dependency_sha256,
            str,
            error_factory=lambda diagnostic, dependency_name=dependency_name: TypeError(
                f"{dependency_name=}; " + diagnostic
            ),
        )

        if not dependency_name:
            raise ValueError(f"Acquisition dependency name must be nonempty: {dependency_name=}")

        if not is_checksum(dependency_sha256):
            raise ValueError(f"Acquisition {dependency_name=}: {dependency_sha256=} must be a lowercase SHA-256 digest")

    return manifest


def _regular_bytes(
    acquisition_input_path: os.PathLike[str] | str,
    *,
    maximum_bytes: int = policy_default("acquisition", "maximum_metadata_bytes"),
) -> tuple[bytes, os.stat_result]:
    """Read bounded regular bytes, using the metadata ceiling by default.

    Archives and authenticated payload members supply their own bounds. The
    bounded read also detects growth after the initial size observation.
    """
    descriptor = os.open(acquisition_input_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)

    try:
        metadata = os.fstat(descriptor)

        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(f"Cannot read {acquisition_input_path=}: require a regular file")

        actual_size = metadata.st_size

        if actual_size > maximum_bytes:
            raise ValueError(f"Cannot read {acquisition_input_path=}: {actual_size=} exceeds {maximum_bytes=}")

        with os.fdopen(descriptor, "rb", closefd=False) as acquisition_file:
            content = acquisition_file.read(maximum_bytes + 1)

        bytes_read = len(content)

        if bytes_read > maximum_bytes:
            raise ValueError(f"Cannot read {acquisition_input_path=}: {bytes_read=} exceeds {maximum_bytes=}")

        return (content, metadata)
    finally:
        os.close(descriptor)


def _check_bytes(acquisition_rel_path: str, content: bytes, entry: PayloadFileMetadata) -> None:
    actual_size = len(content)
    release_size = entry["size"]

    if actual_size != release_size:
        raise ValueError(f"Acquisition {acquisition_rel_path=}: {actual_size=} ≠ {release_size=}")

    actual_sha256 = hashlib.sha256(content).hexdigest()
    release_sha256 = entry["sha256"]

    if actual_sha256 != release_sha256:
        raise ValueError(f"Acquisition {acquisition_rel_path=}: {actual_sha256=} ≠ {release_sha256=}")


def _raise_walk_error(error: OSError) -> None:
    """Preserve a directory scan failure instead of reporting files as missing."""
    raise error


def _source_manifest(
    source: pathlib.Path,
    *,
    expected_manifest_sha256: str | None,
) -> tuple[AcquisitionManifest, bytes]:
    """Authenticate the inventory before its paths or payload can be consumed."""

    if (source.resolve() != source) or (source.is_symlink()) or (not source.is_dir()):
        raise ValueError(f"{source=} should be a real directory without symlink parents")

    manifest_path = source / "acquisition-manifest.json"

    (manifest_bytes, metadata) = _regular_bytes(manifest_path)

    manifest_execute_bits = metadata.st_mode & 0o111

    if manifest_execute_bits:
        raise ValueError(f"Acquisition {manifest_path=}: {manifest_execute_bits=:03o} ≠ 000 (octal)")

    manifest_link_count = metadata.st_nlink

    if manifest_link_count != 1:
        raise ValueError(f"Acquisition {manifest_path=}: {manifest_link_count=} ≠ 1")

    return (read_manifest(manifest_bytes, expected_sha256=expected_manifest_sha256), manifest_bytes)


def _source_members(
    source: pathlib.Path,
    manifest: AcquisitionManifest,
) -> Iterator[tuple[str, bytes, int]]:
    """Yield admitted bytes once, then require the complete declared membership."""
    payload_files = manifest["payload_files"]

    expected_dirs = {
        parent.as_posix()
        for name in payload_files
        for parent in PurePosixPath(name).parents
        if parent != PurePosixPath(".")
    }

    actual = set()

    for (root, directories, files) in os.walk(source, followlinks=False, onerror=_raise_walk_error):
        for name in directories:
            acquisition_directory = pathlib.Path(root) / name

            if acquisition_directory.is_symlink():
                raise ValueError(f"Acquisition directory is a symlink: {acquisition_directory=}")

            acquisition_rel_directory = acquisition_directory.relative_to(source).as_posix()

            if not (acquisition_rel_directory in expected_dirs):
                raise ValueError(f"Acquisition source has an unrecorded {acquisition_rel_directory=}")

        for name in files:
            acquisition_file_path = pathlib.Path(root) / name
            acquisition_rel_path = acquisition_file_path.relative_to(source).as_posix()

            if acquisition_rel_path == "acquisition-manifest.json":
                actual.add(acquisition_rel_path)
                continue

            if not (acquisition_rel_path in payload_files):
                raise ValueError(f"Acquisition source contains an unrecorded file: {acquisition_rel_path=}")

            (content, metadata) = _regular_bytes(
                acquisition_file_path,
                maximum_bytes=min(
                    payload_files[acquisition_rel_path]["size"],
                    policy_default("acquisition", "maximum_payload_file_bytes"),
                ),
            )

            acquisition_link_count = metadata.st_nlink

            if acquisition_link_count != 1:
                raise ValueError(f"Acquisition {acquisition_rel_path=}: {acquisition_link_count=} ≠ 1")

            _check_bytes(acquisition_rel_path, content, payload_files[acquisition_rel_path])

            # Git records executable bits, not checkout read/write permissions.
            actual_execute_bits = metadata.st_mode & 0o111

            release_execute_bits = payload_files[acquisition_rel_path]["mode"] & 0o111

            if actual_execute_bits != release_execute_bits:
                raise ValueError(f"Acquisition {acquisition_rel_path=}: {actual_execute_bits=:03o} ≠ {release_execute_bits=:03o} (octal)")

            actual.add(acquisition_rel_path)
            yield (acquisition_rel_path, content, payload_files[acquisition_rel_path]["mode"])

    unobserved_files = sorted((set(payload_files) | {"acquisition-manifest.json"}) - actual)

    if unobserved_files:
        raise ValueError(f"Acquisition source did not contain {unobserved_files=}")


def verify(
    source_dir: pathlib.Path | str,
    *,
    expected_manifest_sha256: str | None = None,
) -> AcquisitionManifest:
    """Check the complete inventory, authenticating its manifest when pinned.

    Unselected verification admits the reviewed tree during replacement.
    Runtime callers supply the independently pinned manifest digest.
    """
    source = pathlib.Path(source_dir).absolute()
    (manifest, _manifest_bytes) = _source_manifest(source, expected_manifest_sha256=expected_manifest_sha256)

    for _member in _source_members(source, manifest):
        pass

    return manifest


def _write_payload(
    destination: pathlib.Path,
    manifest_bytes: bytes,
    members: Iterable[tuple[str, bytes, int]],
) -> None:
    """Write the already-admitted inventory and member bytes without rereading source."""
    manifest_path = destination / "acquisition-manifest.json"

    with manifest_path.open("xb") as manifest_stream:
        manifest_stream.write(manifest_bytes)

    manifest_path.chmod(0o644)

    for (member_name, member_bytes, member_mode) in members:
        output_file = destination / member_name

        output_file.parent.mkdir(parents=True, exist_ok=True)

        with output_file.open("xb") as output_stream:
            output_stream.write(member_bytes)

        output_file.chmod(member_mode)

    for (directory, _children, _files) in os.walk(destination):
        pathlib.Path(directory).chmod(0o755)


def capture_source(
    *,
    source_dir: pathlib.Path,
    destination: pathlib.Path,
    expected_manifest_sha256: str,
) -> AcquisitionManifest:
    """Retain a pinned dependency under its operation's inputs.

    Authenticate the manifest, copy each admitted member once, and verify the
    retained tree. Failure leaves any partial copy with the operation owner;
    it has not been granted to an engine or published as a complete dependency.
    """
    source = pathlib.Path(source_dir).absolute()
    (manifest, manifest_bytes) = _source_manifest(source, expected_manifest_sha256=expected_manifest_sha256)
    destination = pathlib.Path(destination).absolute()

    if destination.parent.resolve(strict=True) != destination.parent:
        raise ValueError(f"Cannot capture shared tools at {destination}: its parent must be a canonical directory.")

    destination.mkdir(mode=0o755)
    _write_payload(destination, manifest_bytes, _source_members(source, manifest))
    verify(destination, expected_manifest_sha256=expected_manifest_sha256)

    return manifest


def _admit_archive(
    *,
    archive_bytes: bytes,
    expected_archive_sha256: str,
    expected_manifest_sha256: str,
) -> tuple[dict[str, bytes], AcquisitionManifest]:
    """Authenticate the exact archive before reading its manifest or payload.

    The trusted digest identifies the archive; its embedded release version
    describes those authenticated bytes and needs no separate comparison.
    """

    # The manifest is inside the download. It cannot authenticate that download.
    archive_sha256 = hashlib.sha256(archive_bytes).hexdigest()

    if archive_sha256 != expected_archive_sha256:
        raise ValueError(f"Acquisition archive checksum mismatch: {archive_sha256=} ≠ {expected_archive_sha256=}")

    maximum_expanded_bytes = policy_default("acquisition", "maximum_archive_expanded_bytes")

    with gzip.GzipFile(fileobj=io.BytesIO(archive_bytes)) as compressed_archive:
        tar_bytes = compressed_archive.read(maximum_expanded_bytes + 1)

    expanded_bytes = len(tar_bytes)

    if expanded_bytes > maximum_expanded_bytes:
        raise ValueError(f"Cannot expand acquisition archive: {expanded_bytes=} exceeds {maximum_expanded_bytes=}")

    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as archive:
        members = archive.getmembers()
        member_counts = Counter(member.name for member in members)

        if extra_member_occurrences := member_counts - Counter(member_counts.keys()):
            raise ValueError(f"Acquisition archive contains {extra_member_occurrences=}")

        for member in members:
            archive_member_path = _relative_name(member.name)

            for parent in archive_member_path.parents:
                if parent.as_posix() in member_counts:
                    raise ValueError(f"Acquisition archive: {member.name=} has an archived {parent=}")

            if not member.isfile():
                raise ValueError(f"Acquisition archive: {member.name=} is not a file: {member.type=}")

            limit_field = (
                "maximum_metadata_bytes" if member.name == "acquisition-manifest.json" else "maximum_payload_file_bytes"
            )

            maximum_member_bytes = policy_default("acquisition", limit_field)

            if not (0 <= member.size <= maximum_member_bytes):
                raise ValueError(f"Acquisition archive {member.name=}: {member.size=} must be between zero and {maximum_member_bytes=}")

        logical_payload_bytes = sum(member.size for member in members)

        if logical_payload_bytes > maximum_expanded_bytes:
            raise ValueError(f"Cannot materialize acquisition archive: {logical_payload_bytes=} exceeds {maximum_expanded_bytes=}")

        if member_counts["acquisition-manifest.json"] != 1:
            raise ValueError(f"{member_counts['acquisition-manifest.json']=} should be one")

        manifest_member = archive.getmember("acquisition-manifest.json")

        if manifest_member.mode != 0o644:
            raise ValueError(f"Acquisition archive manifest {manifest_member.mode=:04o} ≠ 0644 (octal)")

        payload = {member.name: archive.extractfile(member).read() for member in members}

        manifest = read_manifest(
            payload["acquisition-manifest.json"],
            expected_sha256=expected_manifest_sha256,
        )

        payload_files = manifest["payload_files"]

        expected_members = set(payload_files) | {"acquisition-manifest.json"}
        missing_members = sorted(expected_members - set(payload))

        if missing_members:
            raise ValueError(f"Acquisition archive is missing {missing_members=}")

        unrecorded_members = sorted(set(payload) - expected_members)

        if unrecorded_members:
            raise ValueError(f"Acquisition archive contains {unrecorded_members=}")

        for member in members:
            if member.name == "acquisition-manifest.json":
                continue

            entry = payload_files[member.name]
            expected_size = entry["size"]
            expected_mode = entry["mode"]

            if member.size != expected_size:
                raise ValueError(f"Acquisition archive {member.name=}: {member.size=} ≠ {expected_size=}")

            if member.mode != expected_mode:
                raise ValueError(f"Acquisition archive {member.name=}: {member.mode=:o} ≠ {expected_mode=:o} (octal)")

            _check_bytes(member.name, payload[member.name], entry)

    return (payload, manifest)


def _exchange_directories(source_directory: pathlib.Path, replacement_directory: pathlib.Path) -> None:
    """Use the existing Linux directory-exchange primitive from SECS bootstrap."""
    libc = ctypes.CDLL(None, use_errno=True)
    exchange = libc.renameat2
    exchange.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    exchange.restype = ctypes.c_int

    # AT_FDCWD is -100; RENAME_EXCHANGE (2) swaps both directory entries atomically
    if exchange(-100, os.fsencode(source_directory), -100, os.fsencode(replacement_directory), 2) != 0:
        number = ctypes.get_errno()

        raise OSError(number, os.strerror(number), os.fspath(source_directory), None, os.fspath(replacement_directory))


def admit_destination(source: pathlib.Path) -> bool:
    """Admit an existing verified tree or an absent leaf in a canonical parent.

    The caller creates the intended bootstrap parent explicitly. A present,
    malformed tree is never treated as a first installation.
    """

    if not ((source.parent.resolve(strict=True) == source.parent) and source.parent.is_dir()):
        raise ValueError(f"Cannot import acquisition source: parent {source.parent} must be an existing canonical directory")

    try:
        source.lstat()
    except FileNotFoundError:
        return False

    verify(source)

    return True


def host_directory(*, create: bool = False) -> pathlib.Path:
    """Locate this user's host tools; ordinary commands never install implicitly."""
    configured_home = os.environ.get("XDG_DATA_HOME")
    data_home = pathlib.Path(configured_home) if configured_home else pathlib.Path.home() / ".local/share"

    if not data_home.is_absolute():
        raise ValueError(f"Cannot locate host tools: XDG_DATA_HOME must be absolute, received {str(data_home)!r}.")

    root = (data_home / "hub").resolve()

    for directory in (root, root / "releases"):
        if create:
            directory.mkdir(mode=0o755, parents=True, exist_ok=True)

        metadata = directory.lstat()

        if not stat.S_ISDIR(metadata.st_mode) or (metadata.st_uid != os.getuid()) or (metadata.st_mode & 0o022):
            raise ValueError(f"Cannot use host tools directory {directory}: it must be an operator-owned directory without group or public write access.")

    return root


def _installed_path(pin: ReleasePin) -> pathlib.Path | None:
    """Distinguish an absent installation from damaged, existing source."""

    try:
        source = host_directory() / "releases" / pin["archive_sha256"]

        source.lstat()
    except FileNotFoundError:
        return None

    return source


@contextmanager
def installed_release(root: pathlib.Path) -> Iterator[tuple[pathlib.Path, ReleasePin, int]]:
    """Authenticate the exact pinned release while holding its live borrower lease."""
    pin_path = root / "hub/release.json"
    pin = read_pin(pin_path)
    source = _installed_path(pin)

    if source is None:
        raise FileNotFoundError(f"Cannot run shared tools for {root}: release {pin['version']} is not installed; run make hub/setup.")

    with directory_lease(source, exclusive=False) as descriptor:
        if read_pin(pin_path) != pin:
            raise RuntimeError(f"Cannot run shared tools for {root}: its release pin changed while acquiring the lease; rerun the command.")

        verify(source, expected_manifest_sha256=pin["manifest_sha256"])
        yield (source, pin, descriptor)


def execute(root: pathlib.Path, command: list[str]) -> NoReturn:
    """Replace this process with the command, inheriting the authenticated lease."""

    if not command:
        raise ValueError("Cannot run shared tools: supply the command after --.")

    root = root.resolve(strict=True)

    with installed_release(root) as (source, pin, descriptor):
        # Make has already read its cold recipe. A later pin edit cannot pair
        # that recipe with another release during the same invocation.
        command_root = os.environ.get("HUB_CHECKOUT_ROOT")

        if (command_root is not None) and (pathlib.Path(command_root).resolve() == root):
            frozen_pin = os.environ.get("HUB_RELEASE_PIN")

            if (frozen_pin is not None) and (json.loads(frozen_pin) != pin):
                raise RuntimeError(f"Cannot run shared tools for {root}: its pin changed since this command started; rerun make.")

        environment = os.environ.copy()

        environment.update(
            HUB_RELEASE_ROOT=str(source),
            HUB_RELEASE_PIN=json.dumps(pin, sort_keys=True),
            HUB_CHECKOUT_ROOT=str(root),
            PYTHONPATH=os.pathsep.join((str(root), str(source))),
        )

        os.set_inheritable(descriptor, True)
        os.execvpe(command[0], command, environment)


def begin_setup(root: pathlib.Path, archive: pathlib.Path | None = None) -> pathlib.Path:
    """Capture the request before transfer or installation, including local refusal."""
    root = root.resolve(strict=True)
    pin = read_pin(root / "hub/release.json")
    owner = pathlib.Path(__file__).resolve().parents[1]
    (owner_manifest, _manifest_bytes) = _source_manifest(owner, expected_manifest_sha256=None)
    store = host_directory(create=True)

    run = allocate_run(
        store,
        "setup",
        {
            "checkout": str(root),
            "profile": pin["version"],
            "engine": "host",
            "revision": owner_manifest["source_revision"],
            "dependencies": [],
        },
        "result.json",
    )

    try:
        write_record(run / "inputs/release.json", pin)

        if archive is not None:
            (archive_bytes, _metadata) = _regular_bytes(
                archive,
                maximum_bytes=policy_default("acquisition", "maximum_release_asset_bytes")
            )

            with (run / "inputs/release.tar.gz").open("xb") as captured_archive:
                os.fchmod(captured_archive.fileno(), 0o600)
                captured_archive.write(archive_bytes)
    except BaseException as primary:
        try:
            complete_run(store, run, {"phase": "input capture", "exit_status": 1}, "failure")
        except BaseException as publication:  # ruffer: ignore[ruff-BLE001] -- Keep the original operation and failure-publication errors together.
            raise BaseExceptionGroup(
                "Host setup input capture and failure publication both failed",
                [primary, publication]
            ) from None

        raise

    return run


def _maintenance_run(run: pathlib.Path, operation: str) -> tuple[pathlib.Path, pathlib.Path, dict[str, Any]]:
    """Admit a retained host request before installation or source publication."""
    run = run.absolute()
    root = host_directory() if operation == "setup" else run.parent.parent

    if (
        (run.parent != (root / "tmp")) or
        not run.name.endswith(f"_{operation}.in-progress") or
        ((run / "inputs").resolve(strict=True) != (run / "inputs"))
    ):
        raise ValueError(f"Cannot use {operation} run {run}: require a canonical unfinished record and inputs under {root / 'tmp'}.")

    request = read_record(run / "inputs/request.json")

    if (request["operation"] != operation) or (request["engine"] != "host"):
        raise ValueError(f"Cannot use {operation} run {run}: it belongs to another operation.")

    if (operation == "update") and (not (request["checkout"] == str(root))):
        raise ValueError(f"Cannot use update run {run}: its checkout differs from its owning directory.")

    return (root, run, request)


def _setup_run(run: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, ReleasePin]:
    """Read the frozen pin of this host owner's unfinished setup."""
    (store, run, _request) = _maintenance_run(run, "setup")

    return (store, run, read_pin(run / "inputs/release.json"))


def _update_selector(root: pathlib.Path, kind: str) -> pathlib.Path:
    """Each release kind owns one existing declaration, not another index."""

    if kind == "hub":
        return root / "hub/release.json"

    if kind == "tool":
        return root / "builds/wheelhouse-release.json"

    raise ValueError(f"Cannot update release kind {kind!r}: select hub or tool.")


def begin_update(root: pathlib.Path, version: str, *, kind: Literal["hub", "tool"] = "hub") -> pathlib.Path:
    """Freeze explicit release intent and the selector bytes an update may replace."""

    if not _version(version):
        raise ValueError(f"Cannot select release {version!r}: supply VERSION=X.Y.Z without a tag prefix.")

    root = root.resolve(strict=True)
    selector = _update_selector(root, kind)
    owner = pathlib.Path(__file__).resolve().parents[1]
    (owner_manifest, _manifest_bytes) = _source_manifest(owner, expected_manifest_sha256=None)

    run = allocate_run(
        root,
        "update",
        {
            "checkout": str(root),
            "profile": kind,
            "version": version,
            "engine": "host",
            "revision": owner_manifest["source_revision"],
            "dependencies": [],
        },
        "result.json",
    )

    try:
        try:
            (previous_bytes, _metadata) = _regular_bytes(selector)
        except FileNotFoundError:
            pass
        else:
            (run / "inputs/previous-selector.json").write_bytes(previous_bytes)
    except BaseException as primary:
        try:
            complete_run(root, run, {"phase": "selector capture", "exit_status": 1}, "failure")
        except BaseException as publication:  # ruffer: ignore[ruff-BLE001] -- Keep the original operation and failure-publication errors together.
            raise BaseExceptionGroup(
                "Release selector capture and failure publication both failed",
                [primary, publication]
            ) from None

        raise

    return run


def _publish_setup(*, store: pathlib.Path, run: pathlib.Path, pin: ReleasePin, stage: pathlib.Path | None) -> bool:
    """Serialize the short installation commit and its actual result."""
    source = store / "releases" / pin["archive_sha256"]

    with directory_lease(source.parent, exclusive=True, blocking=True):
        reused = source.exists() or source.is_symlink()

        if not reused:
            if stage is None:
                return False

            publish_directory(stage, source)

        verify(source, expected_manifest_sha256=pin["manifest_sha256"])
        write_record(run / "result.json", {"hub": pin, "release": str(source), "reused": reused})

    return True


def reuse_setup(run: pathlib.Path) -> bool:
    """An authenticated installed release needs no network connection."""
    (store, run, pin) = _setup_run(run)

    return _publish_setup(store=store, run=run, pin=pin, stage=None)


def install_setup(run: pathlib.Path) -> AcquisitionManifest:
    """Admit frozen archive bytes, then publish or reuse one complete release."""
    (store, run, pin) = _setup_run(run)

    return _install_release(store=store, run=run, pin=pin)


def _install_release(*, store: pathlib.Path, run: pathlib.Path, pin: ReleasePin) -> AcquisitionManifest:
    """Share archive admission and content-addressed installation with adoption."""
    archive = run / "inputs/release.tar.gz"

    (archive_bytes, _metadata) = _regular_bytes(
        archive,
        maximum_bytes=policy_default("acquisition", "maximum_release_asset_bytes")
    )

    (payload, manifest) = _admit_archive(
        archive_bytes=archive_bytes,
        expected_archive_sha256=pin["archive_sha256"],
        expected_manifest_sha256=pin["manifest_sha256"],
    )

    stage = run / "inputs/release"

    stage.mkdir(mode=0o755)

    _write_payload(
        stage,
        payload["acquisition-manifest.json"],
        (
            (name, payload[name], entry["mode"])
            for (name, entry) in manifest["payload_files"].items()
        ),
    )

    verify(stage, expected_manifest_sha256=pin["manifest_sha256"])
    _publish_setup(store=store, run=run, pin=pin, stage=stage)

    if stage.exists():
        shutil.rmtree(stage)

    archive.unlink()

    return manifest


def finish_setup(run: pathlib.Path, status: int) -> pathlib.Path:
    """Publish after the shell owner has joined the complete native process group."""
    (store, run, pin) = _setup_run(run)
    facts = read_record(run / "result.json") if (run / "result.json").exists() else {"hub": pin}
    facts["exit_status"] = status
    outcome = "success" if status == 0 else "failure"

    if (status == 0) and ("release" not in facts):
        raise ValueError(f"Cannot complete setup {run}: installation did not publish its result.")

    return complete_run(store, run, facts, outcome)


def _optional_regular_bytes(path: pathlib.Path) -> bytes | None:
    """Preserve absence while rejecting links, special files and read failures."""

    try:
        return _regular_bytes(path)[0]
    except FileNotFoundError:
        return None


def _check_selector(selector: pathlib.Path, expected_bytes: bytes | None) -> None:
    """Refuse edits made since capture before the leased publication."""

    current_bytes = _optional_regular_bytes(selector)

    if not (current_bytes == expected_bytes):
        raise RuntimeError(f"Cannot update {selector}: it changed during release acquisition; rerun the update.")


def _replace_selector(*, root: pathlib.Path, run: pathlib.Path, kind: str, selection: Mapping[str, object]) -> bool:
    """Publish one generated file after the caller acquires the checkout lease."""
    selector = _update_selector(root, kind)
    expected_bytes = _optional_regular_bytes(run / "inputs/previous-selector.json")
    candidate_bytes = (json.dumps(dict(selection), indent=2) + "\n").encode()

    if _optional_regular_bytes(selector) == candidate_bytes:
        return not (expected_bytes == candidate_bytes)

    _check_selector(selector, expected_bytes)

    selector.parent.mkdir(mode=0o755, exist_ok=True)

    if not (selector.parent.resolve(strict=True) == selector.parent):
        raise ValueError(f"Cannot update {selector}: its parent must be a canonical directory.")

    # The temporary file shares the destination filesystem, including when
    # the host's content-addressed store lives on a different disk.
    (descriptor, temporary_name) = tempfile.mkstemp(prefix=f".{selector.name}.", dir=selector.parent)

    temporary = pathlib.Path(temporary_name)

    try:
        with os.fdopen(descriptor, "wb") as output:
            os.fchmod(output.fileno(), 0o644)
            output.write(candidate_bytes)
            output.flush()
            os.fsync(output.fileno())

        temporary.replace(selector)
    finally:
        temporary.unlink(missing_ok=True)

    return True


def finish_update(run: pathlib.Path, status: int) -> pathlib.Path:
    """Commit only after the shell joins acquisition; never overwrite a new edit."""
    (root, run, request) = _maintenance_run(run, "update")

    # A second finalizer must not publish failure for the run that still owns
    # the selector change. Hold the run through publication of its outcome.
    with directory_lease(run, exclusive=True):
        return _finish_update(root=root, run=run, kind=request["profile"], status=status)


def _finish_update(*, root: pathlib.Path, run: pathlib.Path, kind: str, status: int) -> pathlib.Path:
    """Publish this run's selection and terminal record under one lease."""
    facts = read_record(run / "result.json") if (run / "result.json").exists() else {}
    facts["exit_status"] = status

    if status != 0:
        return complete_run(root, run, facts, "failure")

    try:
        if kind == "hub":
            pin = read_pin(run / "inputs/selector.json")
            source = _installed_path(pin)

            if source is None:
                raise FileNotFoundError(f"Cannot adopt hub {pin['version']}: its installation disappeared; rerun the update.")

            # Borrow the verified candidate before selecting it. Removal cannot
            # retire this inode between admission, pin publication and generation.
            with directory_lease(source, exclusive=False), directory_lease(root, exclusive=True):
                facts["selector_changed"] = _publish_hub(root=root, run=run, source=source, pin=pin)

                facts["bootstrap"] = str(root / "hub/bootstrap")
        else:
            selection = read_record(run / "inputs/selector.json")

            with directory_lease(root, exclusive=True):
                facts["selector_changed"] = _replace_selector(
                    root=root,
                    run=run,
                    kind=kind,
                    selection=selection
                )

    except BaseException as primary:
        facts["exit_status"] = 1
        selector_changed = facts.get("selector_changed", "unknown")

        primary.add_note(f"Release update inputs and logs: {run=}, {selector_changed=}.")

        try:
            failed_run = complete_run(root, run, facts, "failure")
        except BaseException as publication:  # ruffer: ignore[ruff-BLE001] -- Keep the original operation and failure-publication errors together.
            raise BaseExceptionGroup(
                "Release adoption and failure publication both failed",
                [primary, publication]
            ) from None

        primary.add_note(f"Release update record: {failed_run}.")

        raise

    # The run owner reports whether publication itself failed or completed
    # before retention failed. Do not reinterpret that outcome and publish twice.
    return complete_run(root, run, facts, "success")


def remove_release(digest: str) -> None:
    """Detach an unused release atomically before reclaiming its private tree."""

    if not is_checksum(digest):
        raise ValueError("Cannot remove shared tools: supply the release archive's 64-character SHA-256.")

    release_store = host_directory()
    source_owner = pathlib.Path(__file__).resolve().parents[1]
    (source_manifest, _source_manifest_bytes) = _source_manifest(source_owner, expected_manifest_sha256=None)

    removal_run = allocate_run(
        release_store,
        "remove",
        {
            "profile": "release",
            "engine": "host",
            "revision": source_manifest["source_revision"],
            "dependencies": [],
        },
        "result.json",
    )

    canonical_release = release_store / "releases" / digest
    retired_release = removal_run / "inputs/retired-release"
    removal_facts = {"release": digest, "detach_confirmed": False, "cleanup_confirmed": False}

    try:
        # Run publication never nests its lock inside these release leases.
        # Detaching first keeps interrupted deletion out of the public cache.
        with (
            directory_lease(canonical_release.parent, exclusive=True, blocking=True),
            directory_lease(canonical_release, exclusive=True),
        ):
            try:
                publish_directory(canonical_release, retired_release)
            except BaseException:
                # The native rename may finish before parent fsync fails.
                removal_facts["detach_confirmed"] = retired_release.exists() and not canonical_release.exists()

                raise

            removal_facts["detach_confirmed"] = True

            shutil.rmtree(retired_release)
            removal_facts["cleanup_confirmed"] = True
    except BaseException as removal_error:
        if removal_facts["detach_confirmed"] and not retired_release.exists():
            removal_facts["cleanup_confirmed"] = True

        try:
            failed_run = complete_run(release_store, removal_run, removal_facts | {"exit_status": 1}, "failure")
        except BaseException as record_error:  # ruffer: ignore[ruff-BLE001] -- Keep both causes.
            raise BaseExceptionGroup(
                "Release removal and failure publication both failed",
                [removal_error, record_error]
            ) from None

        removal_error.add_note(f"Release removal record: {failed_run}.")
        raise

    complete_run(release_store, removal_run, removal_facts | {"exit_status": 0}, "success")


def _publish_hub(*, root: pathlib.Path, run: pathlib.Path, source: pathlib.Path, pin: ReleasePin) -> bool:
    """Publish the pin and its bootstrap together under the caller's leases.

    Stage beside the checkout so its existing directory-exchange primitive
    changes one path atomically. Keep the previous pair inside this dated run;
    ordinary retention owns it after the caller publishes the run's outcome.
    """
    manifest = verify(source, expected_manifest_sha256=pin["manifest_sha256"])

    names = json.loads(
        _regular_bytes(
            source / "bootstrap-files.json",
            maximum_bytes=min(
                manifest["payload_files"]["bootstrap-files.json"]["size"],
                policy_default("acquisition", "maximum_metadata_bytes"),
            ),
        )[0]
    )

    entries = {name: manifest["payload_files"][name] for name in names}
    cold_manifest = manifest | {"payload_files": entries, "dependency_inputs": {}}
    cold_bytes = (json.dumps(cold_manifest, indent=2, sort_keys=True) + "\n").encode()

    stage = run / "inputs/hub"
    destination = root / "hub"

    selection_bytes = _regular_bytes(run / "inputs/selector.json")[0]

    previous_bytes = _optional_regular_bytes(run / "inputs/previous-selector.json")
    selector_changed = not (selection_bytes == previous_bytes)
    replace_existing = destination.exists() or destination.is_symlink()

    if replace_existing:
        if not (destination.is_dir() and (destination.resolve(strict=True) == destination)):
            raise ValueError(f"Cannot update {destination}: require a canonical directory.")

        unrelated_entries = {entry.name for entry in destination.iterdir()} - {"release.json", "bootstrap"}

        if unrelated_entries:
            raise ValueError(f"Cannot update {destination}: unrelated entries {sorted(unrelated_entries)!r} would be displaced.")

        admit_destination(destination / "bootstrap")

        # A previous invocation may have published the pair before run-record
        # publication failed. The admitted bytes establish the desired state;
        # another exchange would swap its retained previous tree back into use.
        if (
            (_optional_regular_bytes(destination / "release.json") == selection_bytes) and
            (
                _optional_regular_bytes(destination / "bootstrap/acquisition-manifest.json") == cold_bytes
            )
        ):
            return selector_changed

    try:
        stage.mkdir(mode=0o755)
    except FileExistsError:
        # A finalizer can stop between creating the stage and exchanging it.
        # Keep the partial tree as evidence and rebuild from verified files.
        _check_selector(destination / "release.json", previous_bytes)

        # Each retained directory keeps its inode across this no-replace rename.
        publish_directory(stage, stage.with_name(f"interrupted-hub-{stage.lstat().st_ino}"))

        stage.mkdir(mode=0o755)

    (stage / "bootstrap").mkdir(mode=0o755)
    staged_pin = stage / "release.json"

    staged_pin.write_bytes(selection_bytes)
    staged_pin.chmod(0o644)

    _write_payload(
        stage / "bootstrap",
        cold_bytes,
        (
            (
                name,
                _regular_bytes(
                    source / name,
                    maximum_bytes=min(entry["size"], policy_default("acquisition", "maximum_payload_file_bytes")),
                )[0],
                entry["mode"],
            )
            for (name, entry) in entries.items()
        ),
    )

    verify(stage / "bootstrap", expected_manifest_sha256=hashlib.sha256(cold_bytes).hexdigest())

    # Replacing the parent must preserve the checkout's access policy, including
    # group ownership and ACLs. Apply it after populating a possibly read-only tree.
    if replace_existing:
        directory_metadata = destination.stat(follow_symlinks=False)

        os.chown(stage, directory_metadata.st_uid, directory_metadata.st_gid)
        shutil.copystat(destination, stage, follow_symlinks=False)
    else:
        stage.chmod(0o755)

    _check_selector(destination / "release.json", previous_bytes)

    if replace_existing:
        _exchange_directories(destination, stage)
    else:
        publish_directory(stage, destination)

    return selector_changed


def refresh_bootstrap(root: pathlib.Path) -> pathlib.Path:
    """Derive the checked-in cold files from the authenticated installed inventory."""
    root = root.resolve(strict=True)

    with installed_release(root) as (source, pin, _descriptor), directory_lease(root, exclusive=True):
        source_revision = json.loads(_regular_bytes(source / "acquisition-manifest.json")[0])["source_revision"]

        run = allocate_run(
            root,
            "bootstrap",
            {"engine": "host", "profile": "hub", "revision": source_revision, "dependencies": [], "hub": pin},
            "result.json",
        )

        try:
            pin_bytes = _regular_bytes(root / "hub/release.json")[0]

            (run / "inputs/previous-selector.json").write_bytes(pin_bytes)
            (run / "inputs/selector.json").write_bytes(pin_bytes)
            _publish_hub(root=root, run=run, source=source, pin=pin)
        except BaseException as primary:
            try:
                failed = complete_run(root, run, {"hub": pin, "exit_status": 1}, "failure")
            except BaseException as publication:  # ruffer: ignore[ruff-BLE001] -- Keep the original operation and failure-publication errors together.
                raise BaseExceptionGroup(
                    "Bootstrap generation and failure publication both failed",
                    [primary, publication]
                ) from None

            primary.add_note(f"Bootstrap generation failed; retained record: {failed}.")
            raise

        complete_run(root, run, {"hub": pin, "bootstrap": str(root / "hub/bootstrap")}, "success")

    return root / "hub/bootstrap"


def main() -> None:
    """Dispatch explicit host setup, verification and leased execution."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    cached = commands.add_parser("verify-if-installed")

    cached.add_argument("--root", type=pathlib.Path, required=True)

    verification = commands.add_parser("verify")
    target = verification.add_mutually_exclusive_group(required=True)

    target.add_argument("--source-dir", type=pathlib.Path)
    target.add_argument("--root", type=pathlib.Path)

    execution = commands.add_parser("exec")

    execution.add_argument("--root", type=pathlib.Path, required=True)
    execution.add_argument("command", nargs=argparse.REMAINDER)
    begin = commands.add_parser("begin-setup")

    begin.add_argument("--root", type=pathlib.Path, required=True)
    begin.add_argument("--archive", type=pathlib.Path)
    install = commands.add_parser("install-setup")

    install.add_argument("--run", type=pathlib.Path, required=True)
    finish = commands.add_parser("finish-setup")

    finish.add_argument("--run", type=pathlib.Path, required=True)
    finish.add_argument("--status", type=int, required=True)
    update = commands.add_parser("begin-update")

    update.add_argument("--root", type=pathlib.Path, required=True)
    update.add_argument("--version", required=True)
    update.add_argument("--kind", choices=("hub", "tool"), default="hub")
    finish_update_parser = commands.add_parser("finish-update")

    finish_update_parser.add_argument("--run", type=pathlib.Path, required=True)
    finish_update_parser.add_argument("--status", type=int, required=True)
    bootstrap = commands.add_parser("bootstrap-update")

    bootstrap.add_argument("--root", type=pathlib.Path, required=True)
    removal = commands.add_parser("remove")

    removal.add_argument("--release", required=True)
    commands.add_parser("clean")
    args = parser.parse_args()

    if args.operation == "verify-if-installed":
        if _installed_path(read_pin(args.root / "hub/release.json")) is None:
            raise SystemExit(3)

        with installed_release(args.root) as (source, _pin, _descriptor):
            print(source)
    elif args.operation == "verify":
        if args.root is not None:
            with installed_release(args.root) as (source, _pin, _descriptor):
                print(source)
        else:
            verify(args.source_dir)
    elif args.operation == "exec":
        execute(args.root, args.command[1:] if args.command[:1] == ["--"] else args.command)
    elif args.operation == "begin-setup":
        print(begin_setup(args.root, args.archive))
    elif args.operation == "install-setup":
        install_setup(args.run)
    elif args.operation == "finish-setup":
        print(finish_setup(args.run, args.status))
    elif args.operation == "begin-update":
        print(begin_update(args.root, args.version, kind=args.kind))
    elif args.operation == "finish-update":
        print(finish_update(args.run, args.status))
    elif args.operation == "bootstrap-update":
        print(refresh_bootstrap(args.root))
    elif args.operation == "remove":
        remove_release(args.release)
    else:
        clean_runs(host_directory())


if __name__ == "__main__":
    main()
