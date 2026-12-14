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
import sys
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

            # Retain the pinned repository name in the OCI index. Temporary
            # build aliases can then retire without deleting this acquired base.
            subprocess.run(
                [
                    'podman',
                    '--remote=false',
                    'save',
                    '--format',
                    'oci-archive',
                    '--output',
                    str(archive_path),
                    image_reference,
                ],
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
    (_store, run, pin) = source_update._setup_run(run)

    if source_update.reuse_setup(run):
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
        metadata_path = run / "inputs/published-release.json"

        download_asset(
            "numpde/nmr-provider-tools",
            f"v{version}",
            f"provider_core-{version}-release.json",
            metadata_path,
            timeout_seconds=policy_default("acquisition", "release_timeout_seconds"),
            proxy_port=proxy_port,
            maximum_bytes=policy_default("acquisition", "maximum_release_asset_bytes"),
        )

        release_record = read_record(metadata_path)

        pin = {
            "version": version,
            "archive_sha256": release_record["files"][archive_name],
            "manifest_sha256": release_record["acquisition_source_files"]["acquisition-manifest.json"]["sha256"],
        }

        write_record(run / "inputs/release.json", pin)
        pin = source_update.read_pin(run / "inputs/release.json")

        if not source_update._publish_setup(store=store, run=run, pin=pin, stage=None):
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
        else:
            manifest = source_update.verify(
                store / "releases" / pin["archive_sha256"],
                expected_manifest_sha256=pin["manifest_sha256"]
            )

        if not (manifest["release_version"] == version):
            raise ValueError(f"Cannot select hub {version}: the authenticated archive declares {manifest['release_version']}.")

        write_record(run / "inputs/selector.json", pin)


def main() -> None:
    """Acquire declared public inputs through one explicitly selected interface."""

    if sys.argv[1:2] == ['update']:
        update_parser = argparse.ArgumentParser(description=update.__doc__)

        update_parser.add_argument('--run', type=pathlib.Path, required=True)
        update_parser.add_argument('--interface', required=True)
        update_arguments = update_parser.parse_args(sys.argv[2:])

        update(update_arguments.run, update_arguments.interface)

        return

    if sys.argv[1:2] == ['setup']:
        setup_parser = argparse.ArgumentParser(description=setup.__doc__)

        setup_parser.add_argument('--run', type=pathlib.Path, required=True)
        setup_parser.add_argument('--interface', required=True)
        setup_arguments = setup_parser.parse_args(sys.argv[2:])

        setup(run=setup_arguments.run, network_interface=setup_arguments.interface)
    elif sys.argv[1:2] == ['images']:
        image_parser = argparse.ArgumentParser(
            description='Acquire pinned OCI content through one selected host interface'
        )

        image_parser.add_argument('--interface', required=True)
        image_parser.add_argument('--destination', required=True, type=pathlib.Path)
        image_parser.add_argument('images', nargs='+')
        image_arguments = image_parser.parse_args(sys.argv[2:])

        acquire_images(
            network_interface=image_arguments.interface,
            output_directory=image_arguments.destination,
            image_references=image_arguments.images,
        )
    elif sys.argv[1:2] == ['git']:
        git_parser = argparse.ArgumentParser(
            description='Capture one public Git revision through the selected interface'
        )

        git_parser.add_argument('--interface', required=True)
        git_parser.add_argument('--repository', required=True)
        git_parser.add_argument('--revision', required=True)
        git_parser.add_argument('--destination', required=True, type=pathlib.Path)
        git_arguments = git_parser.parse_args(sys.argv[2:])

        acquire_git_source(
            network_interface=git_arguments.interface,
            repository_url_text=git_arguments.repository,
            source_revision=git_arguments.revision,
            output_directory=git_arguments.destination,
        )
    else:
        arguments_parser = argparse.ArgumentParser(description=__doc__)

        arguments_parser.add_argument("operation", choices=("setup", "images", "git"))
        arguments_parser.parse_args()


if __name__ == "__main__":
    main()
