"""Serve the resident scientific handler over bounded framed JSON messages.

Scientific messages retain captured failures through the shared diagnostic codec.
Only the process owner may attest that scientific execution has stopped.
"""

import json
import socket
import struct

from nmr_diagnostics import DiagnosticCodec, DiagnosticSnapshot
from provider_core.diagnostic_reporting import admit_diagnostic

_MAX_MESSAGE_BYTES = 2 * 1024 * 1024
_DIAGNOSTIC_CODEC = DiagnosticCodec()


class WorkerError(RuntimeError):
    """The scientific worker did not complete its requested operation."""


class InvalidFailureEnvelope(WorkerError):
    """The child sent a failure label without its required structural root."""


class ScientificWorkerFailed(WorkerError):
    """Retain the child's original captured failure without changing its outcome."""

    def __init__(self, diagnostic: DiagnosticSnapshot):
        super().__init__("Cannot finish SECS scientific work: the worker encountered an internal error; inspect protected diagnostics")
        self.diagnostic = diagnostic


def scientific_worker_failure(frame):
    if type(frame.get("diagnostic")) is not str:
        raise InvalidFailureEnvelope("Cannot confirm SECS scientific work: the worker returned an invalid failure envelope")
    try:
        captured = _DIAGNOSTIC_CODEC.decode(frame["diagnostic"].encode("utf-8"))
    except ValueError as error:
        raise InvalidFailureEnvelope("Cannot confirm SECS scientific work: the worker returned an invalid captured diagnostic") from error
    return ScientificWorkerFailed(captured)


def failure_response(error):
    _, evidence = admit_diagnostic(error)
    return {"outcome": "failed", "diagnostic": evidence.content.decode("utf-8")}


def serve_scientific_session(connection: socket.socket, load_handler) -> None:
    """Load scientific state once, then execute requests without network inputs."""
    with connection:
        try:
            handler = load_handler()
        except Exception as error:
            diagnostic = failure_response(error)
            send(connection, diagnostic)
            return
        send(connection, {"outcome": "ready"})
        while True:
            command = receive(connection)
            # Answer in the loaded child, not the supervisor: a listening
            # socket alone cannot establish that scientific state is usable.
            if command.get("operation") == "ready":
                send(connection, {"outcome": "ready"})
                continue
            try:
                response = handler(command)
            except Exception as error:
                # The process boundary owns unexpected-failure serialization,
                # including imports or setup outside the scientific reader's catches.
                response = failure_response(error)
                send(connection, response)
                continue
            send(connection, response)


class FrameBuffer:
    """Retain partial scientific messages until a complete bounded frame arrives."""

    def __init__(self):
        self.bytes = bytearray()

    def feed(self, chunk: bytes) -> list[dict]:
        self.bytes.extend(chunk)
        messages = []
        while len(self.bytes) >= 4:
            length = _length(self.bytes[:4])
            if len(self.bytes) < length + 4:
                break
            document = _document(self.bytes[4:length + 4])
            del self.bytes[:length + 4]
            messages.append(document)
        return messages


def encode(document: dict) -> bytes:
    raw = json.dumps(document, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(raw) > _MAX_MESSAGE_BYTES:
        raise WorkerError("Scientific worker message exceeds its framing limit")
    return struct.pack("!I", len(raw)) + raw


def send(connection: socket.socket, document: dict) -> None:
    connection.sendall(encode(document))


def _length(header):
    length = struct.unpack("!I", header)[0]
    if not 1 <= length <= _MAX_MESSAGE_BYTES:
        raise WorkerError("Scientific worker message exceeds its framing limit")
    return length


def _document(raw):
    try:
        document = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as cause:
        raise WorkerError("Cannot decode the scientific worker message as JSON") from cause
    if type(document) is not dict:
        raise WorkerError("Scientific worker message is not an object")
    return document


def receive(connection: socket.socket) -> dict:
    return _document(_exact(connection, _length(_exact(connection, 4))))


async def receive_async(reader) -> dict:
    return _document(await reader.readexactly(_length(await reader.readexactly(4))))


def _exact(connection: socket.socket, length: int) -> bytes:
    result = bytearray()
    while len(result) < length:
        chunk = connection.recv(min(length - len(result), 64 * 1024))
        if not chunk:
            raise WorkerError("The scientific worker connection ended before its message was complete")
        result.extend(chunk)
    return bytes(result)
