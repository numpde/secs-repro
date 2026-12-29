"""Download pinned bootstrap source using the reviewed maintenance package.

Release publication has its own owner under operations/release. This maintenance
command needs only Python's standard library and a public HTTPS download.
"""

import argparse
import json
import pathlib
import os
import re
import subprocess
import tarfile
from urllib.parse import urlsplit

from acquisition_tool import source_update
from acquisition_tool.context import materialize_git
from acquisition_tool.adapters.public_release import download_asset, resolve_wheelhouse_release
from acquisition_tool.dns import capture_dns_servers
from hub.work import read_record, write_record
from provider_core.bound_http_proxy import bound_proxy
from provider_core.policy_defaults import policy_default


def acquire_git_source(
    *,
    network_interface: str,
    repository_url_text: str,
    source_revision: str,
    output_directory: pathlib.Path
) -> None:
    """Fetch one public commit through the selected route and capture its tree."""
    repository_url = urlsplit(repository_url_text)

    if not (
        (repository_url.scheme == 'https') and
        repository_url.hostname and
        (repository_url.username is None) and
        (repository_url.password is None) and
        re.fullmatch(r'[0-9a-f]{40}', source_revision)
    ):
        raise ValueError('Cannot acquire Git source: declare a public HTTPS repository and full commit identity')

    git_directory = output_directory.with_name(output_directory.name + '.git-input')

    command_environment = {
        name: value
        for (name, value) in os.environ.items()
        if
        not name.startswith('GIT_') and
        (name.lower() not in {'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy', 'ftp_proxy'})
    }

    command_environment.update(GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0')
    subprocess.run(['git', 'init', str(git_directory)], env=command_environment, check=True)

    with bound_proxy(network_interface, dns_servers=capture_dns_servers(network_interface)) as proxy_port:
        command_environment.update(
            HTTP_PROXY=f'http://127.0.0.1:{proxy_port}',
            HTTPS_PROXY=f'http://127.0.0.1:{proxy_port}',
            NO_PROXY=''
        )

        subprocess.run(
            [
                'git',
                '-C',
                str(git_directory),
                '-c',
                'protocol.file.allow=never',
                'fetch',
                '--no-tags',
                '--depth=1',
                repository_url_text,
                source_revision,
            ],
            env=command_environment,
            check=True,
        )

    captured_commit = subprocess.run(
        ['git', '-C', str(git_directory), 'rev-parse', '--verify', 'FETCH_HEAD^{commit}'],
        env=command_environment,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    if captured_commit != source_revision:
        raise ValueError(f'Cannot capture Git source: fetched commit {captured_commit} differs from {source_revision}')

    subprocess.run(
        ['git', '-C', str(git_directory), '-c', 'core.hooksPath=/dev/null', 'checkout', '--detach', source_revision],
        env=command_environment,
        check=True,
    )

    source_inventory = materialize_git(
        repository_root=git_directory,
        source_revision=source_revision,
        capture_directory=output_directory,
        source_selectors=['.'],
    )

    (
        output_directory
        .with_name(output_directory.name + '.source.json')
        .write_text(
            json.dumps(
                {'repository': repository_url_text, 'revision': source_revision, 'files': source_inventory},
                indent=2
            )
            + '\n'
        )
    )


def acquire_images(*, network_interface: str, output_directory: pathlib.Path, image_references: list[str]) -> None:
    """Fetch digest-pinned OCI content through the existing host route owner.

    Podman owns registry negotiation and digest verification. The caller later
    loads these local archives into its selected Docker store and admits IDs;
    this phase never asks the Docker daemon to make an unbound network request.
    """
    output_directory.mkdir(mode=0o700)
    image_selection = []

    with bound_proxy(network_interface, dns_servers=capture_dns_servers(network_interface)) as proxy_port:
        command_environment = {
            environment_name: environment_value
            for (environment_name, environment_value) in os.environ.items()
            if
            (environment_name.lower() not in {'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy', 'ftp_proxy'}) and
            not environment_name.startswith('CONTAINER_')
        }

        proxy_url = f'http://127.0.0.1:{proxy_port}'

        command_environment.update(
            HTTP_PROXY=proxy_url,
            HTTPS_PROXY=proxy_url,
            http_proxy=proxy_url,
            https_proxy=proxy_url,
            NO_PROXY='',
            no_proxy='',
        )

        authentication_path = output_directory / 'auth.json'

        authentication_path.write_text('{"auths":{}}\n')

        for (image_number, image_reference) in enumerate(image_references):
            if not re.fullmatch(r'[^\s@]+@sha256:[0-9a-f]{64}', image_reference):
                raise ValueError(f'Cannot acquire image {image_reference!r}: supply its published registry SHA-256 reference')

            # Digest-pinned content needs no repeated registry contact. Podman
            # owns cache lookup; inspection below still verifies the digest.
            image_lookup = subprocess.run(
                ['podman', '--remote=false', 'image', 'exists', image_reference],
                env=command_environment,
                check=False,
            )

            if image_lookup.returncode == 1:
                subprocess.run(
                    ['podman', '--remote=false', 'pull', '--authfile', str(authentication_path), image_reference],
                    env=command_environment,
                    check=True,
                )
            else:
                image_lookup.check_returncode()

            image_metadata = json.loads(
                subprocess.run(
                    ['podman', '--remote=false', 'image', 'inspect', image_reference],
                    env=command_environment,
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout
            )[0]

            expected_digest = image_reference.rsplit('@', 1)[1]

            observed_digests = {
                image_metadata['Digest'],
                *(
                    reference.rsplit('@', 1)[-1]
                    for reference in image_metadata.get('RepoDigests', [])
                ),
            }

            if not (expected_digest in observed_digests):
                raise ValueError(f'Cannot import image {image_reference}: Podman did not retain its requested digest')

            configuration_identifier = image_metadata['Id']

            if not configuration_identifier.startswith('sha256:'):
                configuration_identifier = 'sha256:' + configuration_identifier

            if not re.fullmatch(r'sha256:[0-9a-f]{64}', configuration_identifier):
                raise ValueError(f'Cannot import image {image_reference}: Podman returned a malformed configuration identity')

            archive_path = output_directory / f'{image_number}.tar'

            # Podman can export a different manifest from Docker's registry
            # pull. They must not replace each other's name on import. Keep
            # the local name after temporary build aliases retire.
            local_reference = 'localhost/nmr-provider-tools/input:' + configuration_identifier.removeprefix('sha256:')
            subprocess.run(
                [
                    'podman',
                    '--remote=false',
                    'push',
                    '--',
                    image_reference,
                    f'oci-archive:{archive_path.name}:{local_reference}',
                ],
                cwd=output_directory,
                env=command_environment,
                check=True,
            )

            # OCI preserves the exact manifest identity used by Docker's image
            # store. A Podman configuration ID identifies a different object.
            with (
                tarfile.open(archive_path) as image_archive,
                image_archive.extractfile('index.json') as index_stream,
            ):
                (image_descriptor,) = json.load(index_stream)['manifests']

            archive_reference = image_descriptor.get('annotations', {}).get('org.opencontainers.image.ref.name')
            if not (archive_reference == local_reference):
                raise ValueError(f'Cannot import {image_reference}: {archive_reference=} should match {local_reference=}')

            image_selection.append(
                {
                    'reference': image_reference,
                    'id': image_descriptor['digest'],
                    'configuration_id': configuration_identifier,
                    'archive': archive_path.name,
                    'os': image_metadata['Os'],
                    'architecture': image_metadata['Architecture'],
                }
            )

    (output_directory / 'selection.json').write_text(json.dumps(image_selection, indent=2) + '\n')


def setup(*, run: pathlib.Path, network_interface: str) -> None:
    """Download the frozen request, join the route, then admit and install it."""
    (host_store, run, pin) = source_update._setup_run(run)

    if source_update.publish_setup(store=host_store, run=run, pin=pin) is not None:
        return

    if not network_interface:
        raise ValueError('Cannot download missing shared tools: supply NETWORK_INTERFACE on the make command line.')

    asset_name = f"acquisition-owner-{pin['version']}.tar.gz"

    with bound_proxy(network_interface, dns_servers=capture_dns_servers(network_interface)) as proxy_port:
        download_asset(
            "numpde/nmr-provider-tools",
            f"v{pin['version']}",
            asset_name,
            run / "inputs/release.tar.gz",
            timeout_seconds=policy_default("acquisition", "release_timeout_seconds"),
            proxy_port=proxy_port,
            maximum_bytes=policy_default("acquisition", "maximum_release_asset_bytes"),
        )

    source_update.install_setup(run)


def update(run: pathlib.Path, network_interface: str) -> None:
    """Resolve explicit version intent without changing the checkout selector.

    A new version trusts its publisher's HTTPS release metadata. Committed
    digest pins continue to authenticate every subsequent ordinary acquisition.
    """
    (_root, run, request) = source_update._maintenance_run(run, "update")
    version = request["version"]

    if not network_interface:
        raise ValueError("Cannot update a release: supply NETWORK_INTERFACE on the make command line.")

    with bound_proxy(network_interface, dns_servers=capture_dns_servers(network_interface)) as proxy_port:
        if request["profile"] == "tool":
            descriptor = resolve_wheelhouse_release(
                version,
                run / "inputs",
                timeout_seconds=policy_default("acquisition", "release_timeout_seconds"),
                proxy_port=proxy_port,
                maximum_bytes=policy_default("acquisition", "maximum_release_asset_bytes"),
            )

            write_record(run / "inputs/selector.json", descriptor)
            write_record(run / "result.json", {"tool": descriptor})

            return

        if request["profile"] != "hub":
            raise ValueError(f"Cannot update release kind {request['profile']!r}: select hub or tool.")

        store = source_update.host_directory(create=True)
        archive_name = f"acquisition-owner-{version}.tar.gz"
        record_name = f"provider_core-{version}-release.json"
        metadata_path = run / "inputs/published-release.json"

        download_asset(
            "numpde/nmr-provider-tools",
            f"v{version}",
            record_name,
            metadata_path,
            timeout_seconds=policy_default("acquisition", "release_timeout_seconds"),
            proxy_port=proxy_port,
            maximum_bytes=policy_default("acquisition", "maximum_release_asset_bytes"),
        )

        release_record = read_record(metadata_path)

        try:
            archive_sha256 = release_record["files"][archive_name]
            manifest_sha256 = release_record["acquisition_source_files"]["acquisition-manifest.json"]["sha256"]
        except (KeyError, TypeError) as error:
            raise ValueError(
                f"Cannot select hub v{version}. Expected {record_name} to supply SHA-256 digests for "
                f"{archive_name} and acquisition-manifest.json. Inspect inputs/{metadata_path.name} in the update record."
            ) from error

        pin = {"version": version, "archive_sha256": archive_sha256, "manifest_sha256": manifest_sha256}

        write_record(run / "inputs/release.json", pin)
        pin = source_update.read_pin(run / "inputs/release.json")

        manifest = source_update.publish_setup(store=store, run=run, pin=pin)

        if manifest is None:
            download_asset(
                "numpde/nmr-provider-tools",
                f"v{version}",
                archive_name,
                run / "inputs/release.tar.gz",
                timeout_seconds=policy_default("acquisition", "release_timeout_seconds"),
                proxy_port=proxy_port,
                maximum_bytes=policy_default("acquisition", "maximum_release_asset_bytes"),
            )

            manifest = source_update._install_release(store=store, run=run, pin=pin)

        if not (manifest["release_version"] == version):
            raise ValueError(f"Cannot select hub {version}: the authenticated archive declares {manifest['release_version']}.")

        write_record(run / "inputs/selector.json", pin)


def main() -> None:
    """Acquire declared public inputs through one explicitly selected interface."""

    download_parser = argparse.ArgumentParser(description=__doc__)
    subcommands = download_parser.add_subparsers(dest='operation', required=True)
    maintenance = {'setup': setup, 'update': update}

    for (operation_name, maintenance_command) in maintenance.items():
        operation_parser = subcommands.add_parser(operation_name, description=maintenance_command.__doc__)

        operation_parser.add_argument('--run', type=pathlib.Path, required=True)
        operation_parser.add_argument('--interface', required=True)

    image_parser = subcommands.add_parser('images', description=acquire_images.__doc__)
    git_parser = subcommands.add_parser('git', description=acquire_git_source.__doc__)

    for transfer_parser in (image_parser, git_parser):
        transfer_parser.add_argument('--interface', required=True)
        transfer_parser.add_argument('--destination', required=True, type=pathlib.Path)

    image_parser.add_argument('images', nargs='+')
    git_parser.add_argument('--repository', required=True)
    git_parser.add_argument('--revision', required=True)
    download = download_parser.parse_args()

    if download.operation in maintenance:
        maintenance[download.operation](run=download.run, network_interface=download.interface)
    elif download.operation == 'images':
        acquire_images(
            network_interface=download.interface,
            output_directory=download.destination,
            image_references=download.images,
        )
    else:
        acquire_git_source(
            network_interface=download.interface,
            repository_url_text=download.repository,
            source_revision=download.revision,
            output_directory=download.destination,
        )


if __name__ == "__main__":
    main()
