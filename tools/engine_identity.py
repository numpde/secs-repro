"""Resolve the operator identity through the verified acquisition probe."""

from __future__ import annotations

import os
from contextlib import redirect_stderr, redirect_stdout
import importlib
import io
from pathlib import Path
import re
import runpy
import sys
from tempfile import TemporaryDirectory


_IDENTITY_MANIFEST = None


def _identity_owner(bundle: Path):
    """Load the verified shared owner without accepting another installed package."""
    global _IDENTITY_MANIFEST
    previous_verifier_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(bundle))
    try:
        verifier = runpy.run_path(str(bundle / "acquisition_tool/source_update.py"))["verify"]
    finally:
        sys.path.pop(0)
        sys.dont_write_bytecode = previous_verifier_bytecode
    manifest = verifier(bundle)
    if _IDENTITY_MANIFEST is not None and manifest != _IDENTITY_MANIFEST:
        raise RuntimeError("Cannot map deployment identity: verified acquisition source changed during this process.")
    for name, module in tuple(sys.modules.items()):
        if name.split(".", 1)[0] in ("acquisition_tool", "linux_idmap"):
            origin = getattr(module, "__file__", None)
            origins = (origin,) if origin is not None else tuple(getattr(module, "__path__", ()))
            if (_IDENTITY_MANIFEST is None or not origins
                    or any(not Path(path).resolve().is_relative_to(bundle) for path in origins)):
                raise RuntimeError(f"Cannot map deployment identity: {name} was loaded before admission or outside the verified source.")
    sys.path.insert(0, str(bundle))
    previous_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        owner = importlib.import_module("acquisition_tool.identity_main").main
        _IDENTITY_MANIFEST = manifest
        return owner
    finally:
        sys.dont_write_bytecode = previous_bytecode
        sys.path.pop(0)


def _mapped_ids(endpoint, image, uid, gid):
    """Translate the host writer through the selected engine's actual namespace."""
    bundle = Path(__file__).resolve().parents[1] / "tools/bootstrap/acquisition"
    owner = _identity_owner(bundle)
    arguments = ["--endpoint", endpoint, "--image", image,
                 "--interpreter", "/usr/local/bin/python3", "--user-uid", "0", "--user-gid", "0",
                 "--memory-bytes", "67108864", "--pids-limit", "16", "--nano-cpus", "1000000000",
                 "--map", "uid", "inverse", str(uid), "--map", "gid", "inverse", str(gid)]
    output, diagnostic = io.StringIO(), io.StringIO()
    diagnostic_failure = owner_failure = cleanup_failure = receipt_failure = None
    status = None
    temporary = TemporaryDirectory(prefix="secs-identity-")
    receipt = Path(temporary.name) / "retired"
    try:
        try:
            with redirect_stdout(output), redirect_stderr(diagnostic):
                status = owner([*arguments, "--retired-receipt", str(receipt)])
        except BaseException as error:
            owner_failure = error
        try:
            sys.stderr.write(diagnostic.getvalue())
        except OSError as error:
            diagnostic_failure = error
        try:
            retired = receipt.read_bytes() == b"retired\n"
        except OSError as error:
            receipt_failure = error
            retired = False
    finally:
        try:
            temporary.cleanup()
        except OSError as error:
            cleanup_failure = error
    if not retired:
        detail = f" (owner exit {status})" if status is not None else ""
        error = RuntimeError(f"Cannot map deployment identity: shared probe retirement is unconfirmed{detail}.")
        if cleanup_failure is not None:
            error.add_note(f"Cannot remove identity receipt directory {temporary.name}: {cleanup_failure}")
        if diagnostic_failure is not None:
            error.add_note(f"Cannot write identity probe diagnostics: {diagnostic_failure}")
        raise error from (owner_failure or receipt_failure)
    if owner_failure is not None:
        if cleanup_failure is not None:
            owner_failure.add_note(f"Cannot remove identity receipt directory {temporary.name}: {cleanup_failure}")
        raise owner_failure
    if status in (129, 130, 143):
        error = SystemExit(status)
        if cleanup_failure is not None:
            message = f"Cannot remove identity receipt directory {temporary.name}: {cleanup_failure}"
            error.add_note(message)
            try:
                print(message, file=sys.stderr)
            except OSError:
                pass
        raise error
    if cleanup_failure is not None:
        raise RuntimeError(f"Cannot remove identity receipt directory {temporary.name} (probe exit {status}).") from cleanup_failure
    if diagnostic_failure is not None:
        raise RuntimeError(f"Cannot write identity probe diagnostics (probe exit {status}).") from diagnostic_failure
    if status:
        raise RuntimeError(f"Cannot map deployment identity: shared probe failed (exit {status}); inspect its diagnostic above.")
    result = output.getvalue()
    if re.fullmatch(r"(?:0|[1-9][0-9]*) (?:0|[1-9][0-9]*)\n", result) is None:
        raise ValueError("Cannot map deployment identity: shared probe returned invalid values.")
    uid_result, gid_result = (int(value) for value in result.split())
    if uid_result >= 2**32 - 1 or gid_result >= 2**32 - 1:
        raise ValueError("Cannot map deployment identity: shared probe returned invalid values.")
    return uid_result, gid_result


def main(arguments):
    if len(arguments) != 1:
        raise ValueError("Supply the locally pinned Python image for wheel selection.")
    endpoint = os.environ.get("SECS_DOCKER_ENDPOINT", "")
    if not endpoint.startswith("unix:///"):
        raise ValueError("A selected local Docker Unix socket is required for identity mapping.")
    uid, gid = _mapped_ids(endpoint, arguments[0], os.getuid(), os.getgid())
    print(f"{uid}:{gid}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Cannot select wheelhouse identity: {error}", file=sys.stderr)
        for note in getattr(error, "__notes__", ()):
            print(note, file=sys.stderr)
        raise SystemExit(2)
