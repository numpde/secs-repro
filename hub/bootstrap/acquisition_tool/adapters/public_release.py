"""Download public HTTPS artifacts without a Git or GitHub CLI identity."""

import argparse
from contextlib import contextmanager
import fcntl
from email.message import Message
import hashlib
import json
import logging
import os
import pathlib
import re
import stat
import tempfile
import time
from collections.abc import Callable, Iterator
import reprlib
import urllib.parse
import urllib.request
from typing import BinaryIO


class _HttpsRedirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, proxy_authority: str | None = None) -> None:
        super().__init__()
        self.proxy_authority = proxy_authority

    def redirect_request(
        self,
        original_request: urllib.request.Request,
        response_stream: BinaryIO,
        status_code: int,
        reason_phrase: str,
        response_headers: Message,
        redirect_url: str,
    ) -> urllib.request.Request | None:
        """Follow GitHub's asset redirects while retaining HTTPS transport."""

        if not ((redirect_scheme := urllib.parse.urlsplit(redirect_url).scheme) == (expected_scheme := "https")):
            raise ValueError(f"{reprlib.repr(redirect_scheme)=} should match {expected_scheme=}")

        redirected_request = super().redirect_request(
            original_request,
            response_stream,
            status_code,
            reason_phrase,
            response_headers,
            redirect_url
        )

        if (redirected_request is not None) and (self.proxy_authority is not None):
            # Routing mutates Request.host; retain the origin for the TLS HTTP
            # request, without carrying it across a later cross-origin redirect.
            redirected_request.add_unredirected_header("Host", redirected_request.host)

            redirected_request.set_proxy(self.proxy_authority, "https")

        return redirected_request


def open_https(request_or_url: urllib.request.Request | str, *, timeout: float) -> BinaryIO:
    """Open a streamed HTTPS response through the existing redirect policy.

    The acquisition scope owns routing and response lifetime stays with the
    caller, which admits its actual streamed format and member boundaries.
    """
    request_url = request_or_url.full_url if isinstance(request_or_url, urllib.request.Request) else request_or_url

    if not (urllib.parse.urlsplit(request_url).scheme == "https"):
        raise ValueError("Cannot open public artifact: request URL must use HTTPS")

    return urllib.request.build_opener(_HttpsRedirects()).open(request_or_url, timeout=timeout)


def download_asset(
    repository: str,
    tag: str,
    asset_name: str,
    destination: pathlib.Path,
    *,
    timeout_seconds: float,
    proxy_port: int,
    maximum_bytes: int,
) -> str:
    """Fetch through the owned loopback proxy, including every HTTPS redirect.

    An empty ProxyHandler disables ambient proxy and bypass discovery. Explicit
    Request routing preserves CONNECT and TLS/SNI at urllib's existing owner;
    NO_PROXY cannot turn this transfer or a redirect into a direct connection.
    The caller selects the byte budget, owns proxy lifetime and authenticates
    the returned SHA-256. HTTP framing completeness is checked independently.
    """

    if (type(maximum_bytes) is not int) or (maximum_bytes < 0):
        raise ValueError(f"Cannot download release asset: {maximum_bytes=} must be a nonnegative integer")

    # The port comes from the route owner's bound listener, not configuration.
    proxy_authority = f"127.0.0.1:{proxy_port}"

    asset_url = f"https://github.com/{repository}/releases/download/{tag}/{asset_name}"  # machine-string: GitHub public release asset route
    asset_request = urllib.request.Request(asset_url)

    asset_request.add_unredirected_header("Host", asset_request.host)
    asset_request.set_proxy(proxy_authority, "https")

    asset_opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _HttpsRedirects(proxy_authority=proxy_authority)
    )

    with asset_opener.open(asset_request, timeout=timeout_seconds) as asset_response, destination.open("xb") as archive:
        asset_sha256 = _copy_artifact(asset_response, archive, maximum_bytes=maximum_bytes)
        content_length = asset_response.headers.get("Content-Length")

        if content_length is not None:
            declared_bytes = int(content_length)
            received_bytes = archive.tell()

            if received_bytes != declared_bytes:
                raise ValueError(f"Cannot download complete release asset: {received_bytes=} must match {declared_bytes=}")

    return asset_sha256


def resolve_wheelhouse_release(
    version: str,
    retained_inputs: pathlib.Path,
    *,
    timeout_seconds: float,
    proxy_port: int,
    maximum_bytes: int,
) -> dict[str, str]:
    """Resolve explicit Tool intent from the publisher's retained, verified bytes.

    The caller owns a fresh input directory and the proxy lifetime. Retaining
    both downloads preserves the evidence even when metadata or bytes refuse;
    checkout descriptor publication remains the caller's responsibility.
    """

    if not re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version):
        raise ValueError("Cannot resolve Wheelhouse release: select a canonical X.Y.Z version")

    tag = f"v{version}"
    checksum_path = retained_inputs / "SHA256SUMS"
    bundle_path = retained_inputs / "wheelhouse.pyz"

    download_asset(
        "numpde/wheelhouse",
        tag,
        "SHA256SUMS",
        checksum_path,
        timeout_seconds=timeout_seconds,
        proxy_port=proxy_port,
        maximum_bytes=maximum_bytes,
    )

    bundle_digests = []

    for checksum_line in checksum_path.read_text(encoding="ascii").splitlines():
        checksum_entry = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", checksum_line)

        if checksum_entry is None:
            raise ValueError("Cannot resolve Wheelhouse release: SHA256SUMS contains a malformed entry")

        if checksum_entry[2] == "wheelhouse.pyz":
            bundle_digests.append(checksum_entry[1])

    if len(bundle_digests) != 1:
        raise ValueError("Cannot resolve Wheelhouse release: SHA256SUMS must name wheelhouse.pyz exactly once")

    bundle_sha256 = download_asset(
        "numpde/wheelhouse",
        tag,
        "wheelhouse.pyz",
        bundle_path,
        timeout_seconds=timeout_seconds,
        proxy_port=proxy_port,
        maximum_bytes=maximum_bytes,
    )

    if bundle_sha256 != bundle_digests[0]:
        raise ValueError("Cannot resolve Wheelhouse release: wheelhouse.pyz differs from its published SHA256SUMS")

    return {
        "name": f"wheelhouse-{version}.pyz",
        "url": f"https://github.com/numpde/wheelhouse/releases/download/{tag}/wheelhouse.pyz",
        "sha256": bundle_digests[0],
    }


def _artifact_digest(path: pathlib.Path) -> str:
    """Hash a bounded regular artifact without following links or opening FIFOs."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)

    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"Cannot verify artifact: {path.name=} is not a regular file")

        return _copy_artifact(stream)


def _copy_artifact(source, output=None, *, maximum_bytes: int = 8 * 1024 * 1024) -> str:
    """Bound both cached and downloaded bytes before accepting their digest."""
    digest = hashlib.sha256()
    total = 0

    while block := source.read(min(65536, maximum_bytes - total + 1)):
        total += len(block)

        if total > maximum_bytes:
            raise ValueError(f"Cannot acquire artifact: {total=} exceeds {maximum_bytes=}")

        digest.update(block)

        if output is not None:
            output.write(block)

    return digest.hexdigest()


def fetch_verified_artifact(pool: pathlib.Path, url: str, name: str, sha256: str) -> None:
    """Reuse or atomically publish one declared small public artifact.

    The acquisition caller owns networking, worker lifetime and the writable
    pool. This owner verifies bytes; it neither resolves packages nor resumes
    partial transfers. A failed cached digest is refused rather than replaced.
    """

    if (not name) or (pathlib.PurePosixPath(name).name != name) or (name in (".", "..")):
        raise ValueError("Cannot acquire artifact: name must be one filename")

    if not re.fullmatch("[0-9a-f]{64}", sha256):
        raise ValueError("Cannot acquire artifact: sha256 must be 64 lowercase hexadecimal digits")

    if urllib.parse.urlsplit(url).scheme != "https":
        raise ValueError("Cannot acquire artifact: URL must use HTTPS")

    destination = pool / name

    try:
        cached_digest = _artifact_digest(destination)
    except FileNotFoundError:
        pass
    else:
        if cached_digest != sha256:
            raise ValueError(f"Cannot use cached artifact: {name=} has a different SHA-256")

        logging.info("Verified cached %s", name)

        return

    opener = urllib.request.build_opener(_HttpsRedirects())

    with tempfile.NamedTemporaryFile(dir=pool, prefix=".artifact-", delete=False) as output:
        temporary = pathlib.Path(output.name)

        try:
            logging.info("Downloading %s", name)

            with opener.open(url, timeout=120) as response:
                downloaded_digest = _copy_artifact(response, output)

            output.close()

            if downloaded_digest != sha256:
                raise ValueError(f"Cannot publish downloaded artifact: {name=} has a different SHA-256")

            temporary.chmod(0o644)
            temporary.replace(destination)
            logging.info("Downloaded and verified %s", name)
        finally:
            temporary.unlink(missing_ok=True)


@contextmanager
def _transfer_file(artifact_path: pathlib.Path, flags: int) -> Iterator[BinaryIO]:
    """Keep transfer locks and bytes on admitted regular, unlinked descriptors."""
    descriptor = os.open(artifact_path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)

    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"Cannot transfer artifact: {artifact_path} is not a regular file")

        with os.fdopen(descriptor, "r+b" if flags & os.O_RDWR else "rb", closefd=False) as artifact_stream:
            yield artifact_stream
    finally:
        os.close(descriptor)


def _verify_sized_artifact(artifact_stream: BinaryIO, *, name: str, size: int, algorithm: str, digest: str) -> None:
    """Verify the opened transfer bytes, including a cached or full-size partial."""

    if not (os.fstat(artifact_stream.fileno()).st_size == size):
        raise ValueError(f"Cannot verify {name!r}: file size differs from its declared {size} bytes")

    artifact_stream.seek(0)
    observed_digest = hashlib.new(algorithm, usedforsecurity=False)
    observed_size = 0

    while artifact_block := artifact_stream.read(1024 * 1024):
        observed_size += len(artifact_block)

        if not (observed_size <= size):
            raise ValueError(f"Cannot verify {name!r}: file grew beyond its declared size")

        observed_digest.update(artifact_block)

    if not ((observed_size == size) and (observed_digest.hexdigest() == digest)):
        raise ValueError(f"Cannot verify {name!r}: bytes differ from the declared {algorithm} digest {digest}")


def _sync_transfer_directory(directory: pathlib.Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)

    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def fetch_sized_artifact(
    pool: pathlib.Path,
    *,
    url: str,
    name: str,
    size: int,
    digest: str,
    algorithm: str,
    opener: Callable | None = None,
) -> None:
    """Resume one declared HTTPS artifact and publish verified bytes without replacement.

    A per-name lock owns the retained .part file. Range and content-coding checks
    preserve its byte offsets. A rejected full-size partial resets to byte zero;
    shorter interrupted transfers remain resumable. The caller owns networking
    and worker lifetime; MD5 is supported only for publishers whose declared
    archive identity uses it, not as a new authenticity guarantee.
    """

    if not (
        (name) and
        (pathlib.PurePosixPath(name).name == name) and
        (name not in (".", "..")) and
        not any(
            (ord(character) < 32)
            for character in name
        )
    ):
        raise ValueError("Cannot acquire artifact: name must be one filename without control characters")

    if not ((type(size) is int) and (size > 0)):
        raise ValueError("Cannot acquire artifact: declared size must be a positive byte count")

    if not (algorithm in ("sha256", "md5")):
        raise ValueError("Cannot acquire artifact: choose the declared sha256 or md5 digest")

    digest_length = 64 if algorithm == "sha256" else 32

    if not re.fullmatch(f"[0-9a-f]{{{digest_length}}}", digest):
        raise ValueError(f"Cannot acquire artifact: {algorithm} digest has invalid length or characters")

    parsed_url = urllib.parse.urlsplit(url)

    if not (
        (parsed_url.scheme == "https") and
        parsed_url.hostname and
        (parsed_url.username is None) and
        (parsed_url.fragment == "")
    ):
        raise ValueError("Cannot acquire artifact: URL must use HTTPS without credentials or a fragment")

    pool.mkdir(parents=True, exist_ok=True)
    published_artifact = pool / name
    partial_artifact = pool / (name + ".part")
    artifact_opener = opener or open_https

    with _transfer_file(pool / (name + ".lock"), os.O_RDWR | os.O_CREAT) as transfer_lock:
        fcntl.flock(transfer_lock.fileno(), fcntl.LOCK_EX)

        if published_artifact.exists() or published_artifact.is_symlink():
            with _transfer_file(published_artifact, os.O_RDONLY) as published_stream:
                _verify_sized_artifact(published_stream, name=name, size=size, algorithm=algorithm, digest=digest)

            return

        with _transfer_file(partial_artifact, os.O_RDWR | os.O_CREAT) as partial_stream:
            offset = os.fstat(partial_stream.fileno()).st_size

            if not (offset <= size):
                raise ValueError(f"Cannot resume {name!r}: partial exceeds its declared size")

            if offset < size:
                artifact_request = urllib.request.Request(
                    url,
                    headers={
                        "Accept-Encoding": "identity",
                        **({"Range": f"bytes={offset}-"} if offset else {}),
                    },
                )

                with artifact_opener(artifact_request, timeout=60) as artifact_response:
                    expected_range = f"bytes {offset}-{size - 1}/{size}"

                    if (
                        (offset) and
                        (
                            not (
                                (artifact_response.status == 206) and
                                (artifact_response.headers.get("Content-Range") == expected_range)
                            )
                        )
                    ):
                        raise ValueError(f"Cannot resume {name!r}: server did not honor Range {expected_range!r}; partial preserved")

                    if (not offset) and (not (artifact_response.status == 200)):
                        raise ValueError(f"Cannot download {name!r}: expected HTTP 200, received {artifact_response.status}")

                    if not (artifact_response.headers.get("Content-Encoding", "identity") == "identity"):
                        raise ValueError(f"Cannot download {name!r}: encoded response cannot preserve archive offsets")

                    partial_stream.seek(offset)
                    next_progress_at = time.monotonic() + 5

                    while artifact_block := artifact_response.read(min(1024 * 1024, size - offset + 1)):
                        if not ((offset + len(artifact_block)) <= size):
                            raise ValueError(f"Cannot download {name!r}: response exceeds declared size; partial preserved")

                        partial_stream.write(artifact_block)
                        offset += len(artifact_block)

                        if time.monotonic() >= next_progress_at:
                            logging.info(
                                "Receiving %s: %.1f%% (%s / %s bytes)",
                                name,
                                100 * offset / size,
                                offset,
                                size
                            )

                            next_progress_at = time.monotonic() + 5

                partial_stream.flush()

            os.fsync(partial_stream.fileno())

            try:
                _verify_sized_artifact(partial_stream, name=name, size=size, algorithm=algorithm, digest=digest)
            except ValueError as verification_failure:
                if os.fstat(partial_stream.fileno()).st_size == size:
                    try:
                        partial_stream.seek(0)
                        partial_stream.truncate()
                        partial_stream.flush()
                        os.fsync(partial_stream.fileno())
                    except OSError as reset_failure:
                        verification_failure.add_note(
                            f"Could not confirm reset of rejected partial {name!r}: {reset_failure}"
                        )
                    else:
                        verification_failure.add_note(
                            f"Rejected full-size partial {name!r} was cleared; retry starts at byte zero."
                        )

                raise

        os.link(partial_artifact, published_artifact, follow_symlinks=False)
        _sync_transfer_directory(pool)
        partial_artifact.unlink()
        _sync_transfer_directory(pool)


def main() -> None:
    """Fetch the explicit declaration into the acquisition caller's selected pool."""
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--declaration", type=pathlib.Path, required=True)
    parser.add_argument("--pool", type=pathlib.Path, required=True)
    arguments = parser.parse_args()
    declaration = json.loads(arguments.declaration.read_text())

    fetch_verified_artifact(arguments.pool, declaration["url"], declaration["name"], declaration["sha256"])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    main()
