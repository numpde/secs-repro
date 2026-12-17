"""Route acquisition HTTP/CONNECT traffic through one explicit interface.

DNS and TCP sockets bind the selected device without an unbound resolver
fallback. Direct routing is also the standard-library cold-host bootstrap
entrypoint. A private Unix listener can serve a contained loopback relay in a
networkless worker namespace. The acquisition launcher owns isolation/lifetime.
"""

# Adapted from the SECS interface-bound proxy so acquisition uses the same
# SO_BINDTODEVICE transport for both host bootstrap and contained acquisition.
# https://github.com/numpde/secs-repro/blob/34f5915c1534278bbf61b4c6592afa44cf94ab08/tools/bound_http_proxy.py

from __future__ import annotations

import argparse
import ipaddress
import logging
import os
import pathlib
import re
import secrets
import select
import socket
import socketserver
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, LiteralString

from provider_core.adapters import dns as dns_adapter
from provider_core.adapters import http_proxy
from provider_core.container_guard import require_container
from provider_core.diagnostic_text import DEFAULT_LOG_LEVEL, OperatorNote, configure_logging
from provider_core.policy_defaults import policy_default
from provider_core.time_limits import require_positive_seconds
from provider_core.type_requirements import require_type
from provider_core.validation.upstream import dns
from provider_core.validation.upstream.host_resolver import nameserver_tokens
from provider_core.validation.upstream.http_proxy import header_end

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

# Header admission owns this fixed byte ceiling independently of coalesced body
# bytes; changing it would alter the bounded acquisition protocol.
# https://github.com/numpde/magnet-deploy/blob/2d4ee50b0359e71900fce9289ea01f46d0f41249/scripts/image-build-proxy.py#L31-L36
# repo-check: allow-module-constant
MAX_HEADER_BYTES = 64 * 1024

# Relay owns one bounded forwarding chunk rather than an accumulated body.
# https://github.com/numpde/magnet-deploy/blob/2d4ee50b0359e71900fce9289ea01f46d0f41249/scripts/image-build-proxy.py#L31-L36
# repo-check: allow-module-constant
BUFFER_BYTES = 128 * 1024


@dataclass(frozen=True, slots=True)
class ProxyTransportPolicy:
    """One immutable set of deadlines captured by each admitted connection."""

    header_seconds: float = policy_default("proxy", "header_seconds")
    connect_seconds: float = policy_default("proxy", "connect_seconds")
    relay_idle_seconds: float = policy_default("proxy", "relay_idle_seconds")
    dns_query_seconds: float = policy_default("proxy", "dns_query_seconds")
    admission_reply_seconds: float = policy_default("proxy", "admission_reply_seconds")
    health_close_seconds: float = policy_default("proxy", "health_close_seconds")

    def __post_init__(self):
        for value in (
            self.header_seconds,
            self.connect_seconds,
            self.relay_idle_seconds,
            self.dns_query_seconds,
            self.admission_reply_seconds,
            self.health_close_seconds,
        ):
            require_positive_seconds(value)


DEFAULT_TRANSPORT_POLICY = ProxyTransportPolicy()


class ProxyResolutionFailed(OSError):
    """Safe owned DNS reason; native query failures remain private evidence."""

    # silent-defaults: allow-contract -- Missing resolver configuration has no native query failures; failed queries supply their original exceptions.
    def __init__(self, message: LiteralString, failures: Iterable[BaseException] = ()) -> None:
        """Retain native query causes separately from safe resolver notes."""
        super().__init__(OperatorNote(message))
        self.failures = tuple(failures)


class ProxyResolutionDeadline(ProxyResolutionFailed, TimeoutError):
    """DNS aggregate expiry retains earlier causes and the timeout contract."""


def _remaining(deadline: float, operation_name: str) -> float:
    """Return seconds left in one absolute budget, rejecting completed deadlines."""
    seconds_remaining = deadline - time.monotonic()

    if seconds_remaining <= 0:
        raise TimeoutError(f"Cannot complete proxy operation = {operation_name!r}: its deadline elapsed.")

    return seconds_remaining


def receive_headers(
    client: socket.socket,
    *,
    deadline: float | None = None,
    transport_policy: ProxyTransportPolicy = DEFAULT_TRANSPORT_POLICY,
) -> tuple[bytes, bytes]:
    """Return the complete header including its terminator and any received body.

    One absolute policy budget covers every fragment; a caller deadline can
    shorten that budget but cannot extend it. The byte limit covers
    only the header. Body bytes received with its final fragment remain
    available to the forwarding caller. EOF before the header
    completes raises ConnectionError; an oversized header raises ValueError.
    """
    header_deadline = time.monotonic() + transport_policy.header_seconds
    deadline = header_deadline if deadline is None else min(deadline, header_deadline)
    request_buffer = bytearray()

    while True:
        # A fragment arriving after the deadline cannot complete admission.
        # https://github.com/numpde/magnet-deploy/blob/2d4ee50b0359e71900fce9289ea01f46d0f41249/scripts/image-build-proxy.py#L54-L56
        client.settimeout(_remaining(deadline, "header read"))

        header_fragment = client.recv(8192)

        _remaining(deadline, "header read")

        if not (header_fragment):
            raise ConnectionError(f"len(chunk)={len(header_fragment)} should be positive before request headers are complete")

        request_buffer.extend(header_fragment)

        header_end_offset = header_end(request_buffer)

        # Coalesced body bytes belong to forwarding, not header admission.
        # https://github.com/numpde/magnet-deploy/blob/2d4ee50b0359e71900fce9289ea01f46d0f41249/repository_checks/test_image_build_proxy.py#L88
        header_byte_count = header_end_offset if header_end_offset is not None else len(request_buffer)

        if not (header_byte_count <= MAX_HEADER_BYTES):
            raise ValueError(f"{header_byte_count=} should be at most {MAX_HEADER_BYTES=}")

        if header_end_offset is not None:
            return (bytes(request_buffer[:header_byte_count]), bytes(request_buffer[header_byte_count:]))


def _dns_servers(resolver_file: pathlib.Path | None = None, *, interface: str) -> tuple[str, ...]:
    """Read explicit captured resolvers, or existing service resolver configuration."""

    if resolver_file is not None:
        resolver_paths = (resolver_file,)
    else:
        resolver_paths = (pathlib.Path("/run/systemd/resolve/resolv.conf"), pathlib.Path("/etc/resolv.conf"))

        if interface == "system":
            # Honor the configured system stub instead of bypassing its routing.
            resolver_paths = tuple(reversed(resolver_paths))

    for resolver_path in resolver_paths:
        try:
            resolver_text = resolver_path.read_text(encoding="ascii")
        except OSError:
            continue

        configured_servers = []

        for resolver_token in nameserver_tokens(resolver_text):
            try:
                resolver_address = ipaddress.ip_address(resolver_token)
            except ValueError:
                continue

            if (resolver_address.version == 4) and ((interface == "system") or (not resolver_address.is_loopback)):
                configured_servers.append(str(resolver_address))

        if configured_servers:
            return tuple(dict.fromkeys(configured_servers))

    raise ProxyResolutionFailed("Cannot resolve proxy destination: no usable IPv4 DNS server is configured for the selected route.")


def _query_ipv4(
    host: str,
    server: str,
    interface: str,
    *,
    deadline: float,
    transport_policy: ProxyTransportPolicy = DEFAULT_TRANSPORT_POLICY,
) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Query IPv4 DNS on the chosen device within the shared connection budget."""

    query_deadline = min(deadline, time.monotonic() + transport_policy.dns_query_seconds)

    _remaining(query_deadline, "DNS query")
    transaction = secrets.randbits(16)
    dns_query = dns_adapter.ipv4_query(host, transaction)

    with ExitStack() as sockets:

        def send_query() -> socket.socket:
            _remaining(query_deadline, "DNS query")
            channel = sockets.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))

            if interface != "system":
                channel.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0")

            channel.settimeout(_remaining(query_deadline, "DNS query"))
            channel.connect((server, dns_adapter.PORT))
            channel.settimeout(_remaining(query_deadline, "DNS query"))
            channel.send(dns_query)

            return channel

        initial_socket = send_query()

        initial_socket.settimeout(_remaining(query_deadline, "DNS query") / 2)

        try:
            dns_response = initial_socket.recv(65535)
        except TimeoutError:
            # Keep the first socket bound until the retry has its own port.
            # Reusing a filtered source port cannot recover a lost reply.
            retry_socket = send_query()

            (readable, _, _) = select.select(
                [initial_socket, retry_socket],
                [],
                [],
                _remaining(query_deadline, "DNS query")
            )

            if not readable:
                raise TimeoutError("DNS query timed out after one fresh-port retry")

            readable[0].settimeout(_remaining(query_deadline, "DNS query"))
            dns_response = readable[0].recv(65535)

        # Native timeouts bound the wait; late successful returns still fail
        # the same absolute budget while both sockets remain owned here.
        _remaining(query_deadline, "DNS query")

    # Sixteen pointer hops is the existing local decoder work cap, not a DNS rule.
    return dns.read_ipv4_response(dns_response, hostname=host, transaction=transaction, max_pointer_depth=16)


def resolve_ipv4_bound(
    host: str,
    interface: str,
    *,
    deadline: float,
    dns_servers: tuple[str, ...] | None = None,
    transport_policy: ProxyTransportPolicy = DEFAULT_TRANSPORT_POLICY,
) -> tuple[str, ...]:
    """Follow bounded IPv4 aliases without using an unbound system resolver."""

    try:
        return (str(ipaddress.IPv4Address(host)),)
    # silent-defaults: allow-contract -- A destination that is not a literal IPv4 address proceeds to interface-bound DNS; proof=repository_checks/test_proxy_posture.py::ImageBuildProxyTransportTests.test_expired_dns_budget_does_not_start_the_next_server
    except ipaddress.AddressValueError:
        pass

    normalized_host = dns.normalize_dns_name(host)
    resolver_messages: list[str] = []
    query_failures: list[BaseException] = []

    for configured_server in _dns_servers(interface=interface) if dns_servers is None else dns_servers:
        try:
            dns_server = str(ipaddress.IPv4Address(configured_server))
        except (TypeError, ValueError) as invalid_server:
            raise ProxyResolutionFailed("Configured DNS server must be a literal IPv4 address.") from invalid_server

        try:
            _remaining(deadline, "DNS resolution")
        except TimeoutError as deadline_failure:
            raise ProxyResolutionDeadline(
                "Cannot resolve proxy destination: the shared DNS deadline elapsed.",
                (*query_failures, deadline_failure),
            ) from deadline_failure

        try:
            current_dns_name = normalized_host
            visited_dns_names: set[str] = set()

            for _ in range(16):
                if current_dns_name in visited_dns_names:
                    alias_hop_count = len(visited_dns_names)

                    raise dns.DNSResponseRejected(f"DNS alias chain repeats a name after {alias_hop_count=}.")

                visited_dns_names.add(current_dns_name)

                (ipv4_addresses, dns_aliases) = _query_ipv4(
                    current_dns_name,
                    dns_server,
                    interface,
                    deadline=deadline,
                    transport_policy=transport_policy,
                )

                if current_dns_name in ipv4_addresses:
                    return tuple(ipv4_addresses[current_dns_name])

                if current_dns_name not in dns_aliases:
                    break

                current_dns_name = dns_aliases[current_dns_name]

            resolver_messages.append(f"server = {dns_server!r}: response contains no requested IPv4 address")
        except (OSError, UnicodeError, ValueError) as query_failure:
            query_error_type = type(query_failure).__name__

            resolver_messages.append(f"server={dns_server!r}: query_error_type={query_error_type!r}")
            query_failures.append(query_failure)

    # silent-defaults: allow-contract -- Distinguish failed DNS queries from completed replies containing no IPv4 address; neither outcome selects another route.
    failure_reason = (
        "the configured DNS queries failed"
        if query_failures
        else "the configured resolvers did not return an IPv4 address"
    )

    resolution_error = ProxyResolutionFailed(
        f"Cannot resolve proxy destination on the selected interface: reason = {failure_reason!r}.",
        query_failures,
    )

    # Notes are part of ordinary tracebacks. Preserve original query failures
    # separately; only resolver identities and code-owned summaries belong here.
    resolution_error.add_note(OperatorNote("; ".join(resolver_messages)))

    raise resolution_error


def connect_bound(
    host: str,
    port: int,
    interface: str,
    *,
    dns_servers: tuple[str, ...] | None = None,
    transport_policy: ProxyTransportPolicy = DEFAULT_TRANSPORT_POLICY,
) -> socket.socket:
    """Return one device-bound connection within a shared DNS/address budget."""

    deadline = time.monotonic() + transport_policy.connect_seconds
    last_error: OSError | None = None

    for resolved_address in resolve_ipv4_bound(
        host,
        interface,
        deadline=deadline,
        dns_servers=dns_servers,
        transport_policy=transport_policy,
    ):
        _remaining(deadline, "connection")
        outbound_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

        try:
            if interface != "system":
                outbound_socket.setsockopt(
                    socket.SOL_SOCKET,
                    socket.SO_BINDTODEVICE,
                    interface.encode() + b"\0",
                )

            outbound_socket.settimeout(_remaining(deadline, "connection"))
            outbound_socket.connect((resolved_address, port))

            # A late successful connect still owns an open socket; reject it
            # inside this try so the existing failure path closes the socket.
            # https://github.com/numpde/magnet-deploy/blob/2d4ee50b0359e71900fce9289ea01f46d0f41249/scripts/image-build-proxy.py#L267-L272
            _remaining(deadline, "connection")

            return outbound_socket
        except OSError as connection_error:
            last_error = connection_error

            outbound_socket.close()

    raise last_error or OSError("Cannot connect proxy destination: DNS returned no IPv4 address.")


def log_failure(operation: str, error: BaseException) -> None:
    """Pass the original failure to the process's credential-scrubbing formatter."""
    logging.getLogger("provider_core.proxy").error("%s failed", operation, exc_info=error)


def relay(
    left: socket.socket,
    right: socket.socket,
    *,
    transport_policy: ProxyTransportPolicy = DEFAULT_TRANSPORT_POLICY,
) -> None:
    """Preserve TCP half-closes within the forwarding inactivity budget."""

    open_readers = [left, right]
    deadline = time.monotonic() + transport_policy.relay_idle_seconds

    while open_readers:
        (ready_readers, _, _) = select.select(open_readers, (), (), _remaining(deadline, "relay"))

        if not (ready_readers):
            raise TimeoutError(f"len(readable)={len(ready_readers)} should be positive within {transport_policy.relay_idle_seconds=}")

        for source_socket in ready_readers:
            if source_socket is left:
                destination_socket = right
                transfer_direction = "client-to-upstream"
            else:
                destination_socket = left
                transfer_direction = "upstream-to-client"

            relay_action = "read bytes"

            try:
                source_socket.settimeout(_remaining(deadline, "relay read"))
                relay_payload = source_socket.recv(BUFFER_BYTES)

                if not relay_payload:
                    # EOF closes only this direction; the reverse direction
                    # can still carry a response to a completed client upload.
                    open_readers.remove(source_socket)

                    relay_action = "half-close the destination after source EOF"

                    destination_socket.shutdown(socket.SHUT_WR)
                    continue

                relay_action = f"write len(relay_chunk) = {len(relay_payload)}"

                # select does not guarantee that a later write cannot stall.
                destination_socket.settimeout(_remaining(deadline, "relay write"))

                destination_socket.sendall(relay_payload)
            except OSError as socket_error:
                # Keep the native exception and its traceback. The relay knows
                # direction and operation, but cannot infer HTTP acceptance
                # from encrypted bytes or claim a failed write delivered none.
                socket_error.add_note(
                    OperatorNote(
                        f"Proxy relay direction = {transfer_direction!r}: could not "
                        f"operation = {relay_action!r}; delivery may be partial."
                    )
                )

                raise

            # Only a write completed within the budget can renew inactivity.
            # Upstream resets immediately after sendall, accepting late success.
            # https://github.com/numpde/magnet-deploy/blob/2d4ee50b0359e71900fce9289ea01f46d0f41249/scripts/image-build-proxy.py#L296-L298
            _remaining(deadline, "relay write")

            deadline = time.monotonic() + transport_policy.relay_idle_seconds


class ProxyHandler(socketserver.BaseRequestHandler):
    """Admit one request and relay it through the bound upstream socket."""

    def destination(self, header: bytes) -> tuple[str, str, int, bytes]:
        """Acquire the request's CONNECT or absolute HTTP destination."""

        return http_proxy.parse_destination(header)

    def connect(self, host: str, port: int) -> socket.socket:
        """Acquire the admitted destination through this listener's device."""

        return connect_bound(
            host,
            port,
            self.server.outbound_interface,
            dns_servers=self.server.dns_servers,
            transport_policy=self.transport_policy,
        )

    def admission_reply(self, _error: BaseException) -> bytes:
        """Keep the acquisition listener's existing fixed failure response."""

        return http_proxy.closing_response(HTTPStatus.BAD_GATEWAY)

    def report_failure(self, phase: str, error: BaseException) -> None:
        """Report the original cause; the log formatter scrubs credentials."""
        log_failure(f"Proxy {phase = }", error)

        if isinstance(error, ProxyResolutionFailed):
            for query_failure in error.failures:
                log_failure("Proxy DNS query", query_failure)

    def handle(self) -> None:
        """Forward one request without dumping its headers or payload.

        A fixed HTTP error is emitted only before forwarding is attempted. Once
        a write starts, its completion may be uncertain and a second HTTP status
        would corrupt the forwarded response or CONNECT tunnel.

        Forwarding gives both peer sockets a fresh bounded write timeout.
        """
        failure_stage = "request admission"

        # Reloads affect later handlers. All I/O for this request keeps one
        # immutable policy snapshot even if settings change during the relay.
        snapshot_reader = getattr(self.server, "request_settings_snapshot", None)

        snapshot = (
            snapshot_reader(self.request)
            if snapshot_reader is not None
            else getattr(self.server, "settings_snapshot", None)
        )

        self.transport_policy = (
            snapshot.transport_policy
            if snapshot is not None
            else getattr(self.server, "transport_policy", DEFAULT_TRANSPORT_POLICY)
        )

        if snapshot is not None:
            self.policy = snapshot.policy
        elif hasattr(self.server, "policy"):
            self.policy = self.server.policy

        try:
            (request_header, initial_upstream_bytes) = receive_headers(
                self.request,
                transport_policy=self.transport_policy,
            )

            (request_method, destination_hostname, destination_port, forwarded_header) = self.destination(
                request_header
            )

            with self.connect(destination_hostname, destination_port) as upstream_socket:
                # sendall may fail after writing a prefix; mark the phase before
                # the first HTTP header or CONNECT-success write is attempted.
                # https://github.com/numpde/magnet-deploy/blob/2d4ee50b0359e71900fce9289ea01f46d0f41249/repository_checks/test_image_build_proxy.py#L296
                failure_stage = "forwarding"

                # Header admission leaves its remaining timeout on this client
                # socket; reset it so forwarding gets a fresh write budget.
                # https://github.com/numpde/magnet-deploy/blob/2d4ee50b0359e71900fce9289ea01f46d0f41249/scripts/image-build-proxy.py#L312-L315
                self.request.settimeout(self.transport_policy.relay_idle_seconds)

                upstream_socket.settimeout(self.transport_policy.relay_idle_seconds)

                if request_method == "CONNECT":
                    failure_stage = "forwarding CONNECT acknowledgement to client"

                    self.request.sendall(http_proxy.CONNECT_ESTABLISHED_RESPONSE)
                else:
                    failure_stage = "forwarding request headers to upstream"

                    upstream_socket.sendall(forwarded_header)

                if initial_upstream_bytes:
                    failure_stage = "forwarding initial bytes to upstream"

                    upstream_socket.sendall(initial_upstream_bytes)

                failure_stage = "forwarding tunnel bytes"

                relay(self.request, upstream_socket, transport_policy=self.transport_policy)
        except (ConnectionError, OSError, UnicodeError, ValueError) as cause:
            if failure_stage == "request admission":
                try:
                    self.request.settimeout(self.transport_policy.admission_reply_seconds)
                    self.request.sendall(self.admission_reply(cause))
                except OSError as reply_failure:
                    log_failure("Proxy admission failure reply", reply_failure)

            self.report_failure(failure_stage, cause)


class ConnectionAdmission:
    """Reserve a bounded number of concurrent connection workers."""

    def __init__(self, max_connections: int) -> None:
        """Start with a validated positive connection limit."""
        self._lock = threading.Lock()
        self._active_connection_count = 0

        self.set_limit(max_connections)

    def set_limit(self, max_connections: int) -> None:
        """Change the limit without revoking already reserved workers."""
        require_type(max_connections, int)

        if max_connections <= 0:
            raise ValueError(f"{max_connections=} should be positive")

        with self._lock:
            self._connection_limit = max_connections

    def acquire(self) -> bool:
        """Reserve a slot unless the active worker limit has been reached."""

        with self._lock:
            if self._active_connection_count >= self._connection_limit:
                return False

            self._active_connection_count += 1

            return True

    def load(self) -> tuple[int, int]:
        """Return active and configured counts from one locked observation."""

        with self._lock:
            return (self._active_connection_count, self._connection_limit)

    def release(self) -> None:
        """Release one reserved worker slot."""

        with self._lock:
            if self._active_connection_count == 0:
                raise RuntimeError(f"{self._active_connection_count=} should be positive")

            self._active_connection_count -= 1


class ProxyServer(socketserver.ThreadingTCPServer):
    """Reserve finite worker capacity before allocating a request thread."""

    allow_reuse_address = True
    daemon_threads = True
    request_handler = ProxyHandler

    def __init__(
        self,
        address: tuple[str, int],
        interface: str,
        *,
        dns_servers: tuple[str, ...] | None = None,
        max_connections: int | None = None,
        transport_policy: ProxyTransportPolicy = DEFAULT_TRANSPORT_POLICY,
    ) -> None:
        """Own the selected device and bounded worker slots for this listener."""
        self.outbound_interface = interface
        self.dns_servers = dns_servers
        self.transport_policy = transport_policy

        selected_max_connections = (
            policy_default("proxy", "max_connections") if max_connections is None else max_connections
        )

        self.request_queue_size = selected_max_connections
        self._slots = ConnectionAdmission(selected_max_connections)

        super().__init__(address, self.request_handler)

    def set_maximum_connections(self, maximum_connections: int) -> None:
        """Apply one capacity to worker admission and the native listen queue."""
        self._slots.set_limit(maximum_connections)

        if self.socket.fileno() >= 0:
            self.socket.listen(maximum_connections)

        self.request_queue_size = maximum_connections

    def process_request(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        """Close overload immediately; transfer each reserved slot to its worker."""

        # Admission precedes ThreadingMixIn's allocation. A failed thread start
        # keeps ownership here, while a started worker releases in its finally.
        # https://github.com/numpde/magnet-deploy/blob/2d4ee50b0359e71900fce9289ea01f46d0f41249/scripts/image-build-proxy.py#L343-L365
        if not self._slots.acquire():
            self.shutdown_request(request)

            return

        self.start_reserved_request(request, client_address)

    def start_reserved_request(
        self,
        request: socket.socket,
        client_address: tuple[str, int] | str | bytes,
    ) -> None:
        """Transfer a reserved slot to a worker, or release it on start failure."""

        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        """Release the worker's slot after success, failure or cleanup."""

        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, _request: socket.socket, _client_address: tuple[str, int]) -> None:
        """Keep the worker failure without socketserver's client-address dump."""
        log_failure("Proxy worker", sys.exception())


class UnixProxyServer(ProxyServer):
    """Serve the destination proxy through a caller-owned private socket."""

    address_family = socket.AF_UNIX

    def __init__(
        self,
        address: pathlib.Path,
        interface: str,
        *,
        dns_servers: tuple[str, ...] | None = None,
        max_connections: int | None = None,
        transport_policy: ProxyTransportPolicy = DEFAULT_TRANSPORT_POLICY,
    ) -> None:
        """Bind an exclusive Unix socket on the selected outbound device."""

        super().__init__(
            str(address),
            interface,
            dns_servers=dns_servers,
            max_connections=max_connections,
            transport_policy=transport_policy,
        )

    def server_bind(self) -> None:
        """Bind without replacing an existing path, then restrict socket access."""

        # Never unlink an existing path. The launcher owns the private parent
        # and removes it only after every container borrower has retired.
        super().server_bind()

        pathlib.Path(self.server_address).chmod(0o600)


class UnixRelayHandler(socketserver.BaseRequestHandler):
    """Forward bytes to the Unix gateway, with no IP destination fallback."""

    def handle(self) -> None:
        """Connect to the gateway and relay until either direction closes."""
        failure_stage = "gateway connection"
        transport_policy = getattr(self.server, "transport_policy", DEFAULT_TRANSPORT_POLICY)

        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as gateway_socket:
                gateway_socket.settimeout(transport_policy.connect_seconds)
                gateway_socket.connect(self.server.gateway_socket)
                failure_stage = "forwarding"

                relay(self.request, gateway_socket, transport_policy=transport_policy)
        except OSError as cause:
            if failure_stage == "gateway connection":
                try:
                    self.request.settimeout(transport_policy.admission_reply_seconds)

                    self.request.sendall(http_proxy.closing_response(HTTPStatus.BAD_GATEWAY))
                except OSError as reply_failure:
                    log_failure("Proxy relay admission failure reply", reply_failure)

            log_failure(f"Proxy relay phase = {failure_stage!r}", cause)


class UnixRelayServer(ProxyServer):
    """Bound loopback workers and carry their proxy traffic over Unix."""

    request_handler = UnixRelayHandler

    def __init__(self, address: tuple[str, int], gateway_socket: pathlib.Path) -> None:
        """Connect the TCP listener to the selected private gateway socket."""
        self.gateway_socket = str(gateway_socket)

        super().__init__(address, "system")


def require_interface_name(interface: str) -> None:
    """Admit the Linux interface grammar without claiming a host device exists."""

    # Native lookup admits the same device name consumed by SO_BINDTODEVICE.
    # https://github.com/numpde/magnet-deploy/blob/2d4ee50b0359e71900fce9289ea01f46d0f41249/scripts/image-build-proxy.py#L373-L381
    interface_pattern = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}"

    if not re.fullmatch(interface_pattern, interface):
        raise ValueError(OperatorNote("Cannot select the network interface: its name must match [A-Za-z0-9][A-Za-z0-9_.-]{0,14}."))


def require_interface(interface: str) -> None:
    """Admit one existing native Linux interface without filesystem lookup."""
    require_interface_name(interface)

    try:
        socket.if_nametoindex(interface)
    except OSError as cause:
        raise ValueError(OperatorNote("Cannot start proxy: the selected network interface does not exist.")) from cause


def require_device_binding(interface: str) -> None:
    """Prove socket binding before a route can be exposed to its caller."""

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as binding_probe:
        binding_probe.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0")


@contextmanager
def bound_proxy(interface: str, *, dns_servers: tuple[str, ...]) -> Iterator[int]:
    """Own a cold host route through the last request handler's completion.

    Source maintenance needs no child process or container. Non-daemon request
    threads make the standard server_close join them after the listener joins;
    merely stopping the serving loop would leave CONNECT handlers alive.
    """
    require_interface(interface)
    require_device_binding(interface)

    with ProxyServer(("127.0.0.1", 0), interface, dns_servers=dns_servers) as route_server:
        route_server.daemon_threads = False
        serving_thread = threading.Thread(target=route_server.serve_forever, daemon=True)

        serving_thread.start()

        try:
            yield route_server.server_address[1]
        finally:
            try:
                route_server.shutdown()
            finally:
                serving_thread.join()


def publish_readiness(ready_file: pathlib.Path, content: str) -> None:
    """Publish complete private readiness without replacing any prior receipt."""

    try:
        (staging_descriptor, staging_path) = tempfile.mkstemp(prefix=".proxy-ready.", dir=ready_file.parent)
    except OSError:
        raise SystemExit("Cannot start proxy: a private readiness staging file could not be created.") from None

    readiness_was_published = False

    try:
        with os.fdopen(staging_descriptor, "w", encoding="ascii") as staging_file:
            staging_file.write(content)

        # mkstemp creates private bytes. Linking after close publishes
        # only complete content and cannot overwrite a file or symlink.
        # https://github.com/numpde/magnet-deploy/blob/2d4ee50b0359e71900fce9289ea01f46d0f41249/scripts/image-build-proxy.py#L398-L410
        os.link(staging_path, ready_file, follow_symlinks=False)

        readiness_was_published = True
    except OSError as publication_error:
        failure_type_name = type(publication_error).__name__

        raise SystemExit(
            f"Cannot start proxy: readiness publication failed (error_type = {failure_type_name!r})."
        ) from None
    finally:
        try:
            pathlib.Path(staging_path).unlink()
        except OSError:
            # Upstream can report creation failure after link succeeded.
            # The complete receipt remains usable; only private staging-alias
            # cleanup is unconfirmed. Never roll back by a replaceable path.
            # https://github.com/numpde/magnet-deploy/blob/2d4ee50b0359e71900fce9289ea01f46d0f41249/scripts/image-build-proxy.py#L406-L410
            # silent-defaults: allow-contract -- Report the observed publication outcome independently of failed temporary-alias cleanup; proof=repository_checks/test_proxy_posture.py::ImageBuildProxyWorkerTests.test_readiness_publication_failure_survives_temporary_cleanup_failure
            readiness_outcome = (
                "Readiness was published; serving will continue."
                if readiness_was_published
                else "Readiness publication did not complete."
            )

            sys.stderr.write(
                f"outcome = {readiness_outcome!r} Cannot confirm temporary readiness cleanup at "
                f"temporary = {staging_path!r}.\n"
            )


def main() -> None:
    """Publish exclusive private readiness after listener and device admission.

    TCP listeners explicitly supply port zero for kernel selection. A private
    Unix gateway publishes its socket path; a loopback relay publishes its port.
    The launcher grants the worker only the relay's networkless namespace.
    """
    argument_parser = argparse.ArgumentParser()

    argument_parser.add_argument(
        "--log-level",
        choices=tuple(logging.getLevelNamesMapping()),
        default=DEFAULT_LOG_LEVEL,
        help="Severity for this proxy's own logs.",
    )

    egress_source_options = argument_parser.add_mutually_exclusive_group(required=True)

    egress_source_options.add_argument("--interface")

    egress_source_options.add_argument(
        "--relay-socket",
        type=pathlib.Path,
        help="Private Unix gateway for a loopback-only relay.",
    )

    listener_options = argument_parser.add_mutually_exclusive_group(required=True)

    listener_options.add_argument(
        "--port",
        type=int,
        help="Listener port; 0 asks the kernel to choose a free port.",
    )

    listener_options.add_argument(
        "--unix-socket",
        type=pathlib.Path,
        help="Private Unix listener; an existing path is never replaced.",
    )

    argument_parser.add_argument("--ready-file", type=pathlib.Path, required=True)

    argument_parser.add_argument(
        "--resolver-file",
        type=pathlib.Path,
        help="Captured DNS configuration; no fallback to host or container resolvers.",
    )

    command_options = argument_parser.parse_args()

    configure_logging(command_options.log_level)

    if command_options.relay_socket is not None:
        require_container()

        if command_options.unix_socket is not None:
            argument_parser.error("--relay-socket requires a TCP --port listener")

        with UnixRelayServer(("127.0.0.1", command_options.port), command_options.relay_socket) as proxy_server:
            publish_readiness(
                command_options.ready_file,
                f"{proxy_server.server_address[1]}\n",  # machine-string: readiness consumers parse the port as a numeric line; debug labels would change the protocol.
            )

            proxy_server.serve_forever()

        return

    try:
        if command_options.interface != "system":
            require_interface(command_options.interface)

        dns_servers = None

        if command_options.resolver_file is not None:
            dns_servers = _dns_servers(command_options.resolver_file, interface=command_options.interface)
    except (ValueError, OSError) as startup_error:
        log_failure("Proxy startup admission", startup_error)
        raise SystemExit(1) from None

    # Prove interface binding before publishing readiness, without any transfer.
    if command_options.interface != "system":
        require_device_binding(command_options.interface)

    if command_options.unix_socket is not None:
        with UnixProxyServer(
            command_options.unix_socket,
            command_options.interface,
            dns_servers=dns_servers,
        ) as proxy_server:
            publish_readiness(
                command_options.ready_file,
                f"{proxy_server.server_address}\n",  # machine-string: readiness consumers parse the socket address line; debug labels would change the protocol.
            )

            proxy_server.serve_forever()
    else:
        with ProxyServer(
            ("127.0.0.1", command_options.port),
            command_options.interface,
            dns_servers=dns_servers,
        ) as proxy_server:
            publish_readiness(
                command_options.ready_file,
                f"{proxy_server.server_address[1]}\n",  # machine-string: readiness consumers parse the port as a numeric line; debug labels would change the protocol.
            )

            proxy_server.serve_forever()


if __name__ == "__main__":
    main()
