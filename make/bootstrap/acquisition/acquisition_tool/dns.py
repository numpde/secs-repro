"""Capture configured host resolvers for one interface-bound acquisition scope."""

import argparse
from collections.abc import Iterable, Sequence
import ipaddress
import os
import pathlib
import socket
import subprocess


class ResolverCaptureFailed(OSError):
    """A safe explanation of why the scope has no usable resolver capture."""


def _addresses(resolver_tokens: Iterable[str], *, allow_loopback: bool = False) -> tuple[str, ...]:
    servers = []

    for resolver_token in resolver_tokens:
        try:
            address = ipaddress.IPv4Address(resolver_token)
        except ipaddress.AddressValueError:
            continue

        if (allow_loopback or (not address.is_loopback)) and (str(address) not in servers):
            servers.append(str(address))

    return tuple(servers)


def _manager_output(resolver_command: Sequence[str]) -> str:
    try:
        manager_result = subprocess.run(
            resolver_command,
            capture_output=True,
            text=True,
            env={**os.environ, "LC_ALL": "C"},
            timeout=3,
            check=False
        )
    except FileNotFoundError:
        return ""
    except subprocess.TimeoutExpired as cause:
        raise ResolverCaptureFailed(
            "Cannot capture acquisition DNS: the host network manager did not answer within three seconds."
        ) from cause

    # An absent service or unmanaged link supplies no configuration.
    # Consult the other configured source, never an invented public resolver.
    if manager_result.returncode != 0:
        return ""

    return manager_result.stdout


def capture_dns_servers(interface: str) -> tuple[str, ...]:
    """Prefer link DNS; otherwise retain configured global DNS, still route-bound.

    Capture occurs once before online work. A usable link set is never extended
    with global servers, and query failures never change the captured source.
    Network changes take effect in the next acquisition scope.
    """

    if interface != "system":
        socket.if_nametoindex(interface)

        # Value-only IPv4 DNS field; do not combine a usable link set with globals.
        output = _manager_output(["nmcli", "--get-values", "IP4.DNS", "device", "show", interface])

        servers = _addresses(output.split())

        if servers:
            return servers

        output = _manager_output(["resolvectl", "dns", interface])

        # resolvectl may wrap the values after its link label onto later lines.
        servers = _addresses(output.partition(":")[2].split())

        if servers:
            return servers

    # The system stub owns split DNS, VPN routing and encrypted upstream DNS.
    # A named interface must keep using device-bound, non-loopback resolvers.
    resolver_files = (pathlib.Path("/run/systemd/resolve/resolv.conf"), pathlib.Path("/etc/resolv.conf"))

    if interface == "system":
        resolver_files = tuple(reversed(resolver_files))

    for resolver_file in resolver_files:
        try:
            resolver_text = resolver_file.read_text(encoding="ascii")
        except OSError:
            continue

        # Preserve exact two-field resolv.conf admission; comments and extra
        # fields do not broaden the configured resolver set.
        resolver_tokens = [
            fields[1]
            for line in resolver_text.splitlines()
            if (len(fields := line.split()) == 2) and (fields[0] == "nameserver")
        ]

        servers = _addresses(resolver_tokens, allow_loopback=(interface == "system"))

        if servers:
            return servers

    raise ResolverCaptureFailed("Cannot capture acquisition DNS: configure an IPv4 resolver for the selected interface or host.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--interface", required=True)
    parser.add_argument("--output", required=True, type=pathlib.Path)
    args = parser.parse_args()

    try:
        servers = capture_dns_servers(args.interface)
        descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)

        with os.fdopen(descriptor, "w", encoding="ascii") as output:
            output.writelines(
                f"nameserver {server}\n"  # machine-string: resolv.conf requires a bare resolver address after nameserver
                for server in servers
            )
    except ResolverCaptureFailed as error:
        # diagnostic-flow: allow-exception-text-flattening -- The resolver owner authors this local operator refusal and preserves its native cause; proof=tests/repository/test_acquisition_dns.py::ResolverCaptureTests.test_manager_timeout_is_explicit_and_does_not_choose_another_source
        parser.exit(2, f"{error=!s}\n")
    except (OSError, UnicodeError) as error:
        # diagnostic-flow: allow-exception-text-flattening -- Only the local acquisition operator receives native resolver-file failures, never provider/model consumers; proof=tests/repository/test_acquisition_dns.py::ResolverCaptureTests.test_capture_file_is_private_and_cannot_replace_existing_operation_inputs
        parser.exit(
            2,
            f"Cannot prepare acquisition resolver capture: {error=!s}\n",
        )


if __name__ == "__main__":
    main()
