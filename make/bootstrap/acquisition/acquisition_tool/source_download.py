"""Download pinned bootstrap source using the reviewed maintenance package.

Release publication has its own owner under operations/release. This maintenance
command needs only Python's standard library and a public HTTPS download.
"""

import argparse
import json
import pathlib
import tempfile
import os
import re
import subprocess
import sys
import tarfile
from urllib.parse import urlsplit

from acquisition_tool import source_update
from acquisition_tool.context import materialize_git
from acquisition_tool.adapters.public_release import download_asset
from acquisition_tool.dns import capture_dns_servers
from provider_core.bound_http_proxy import bound_proxy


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

            subprocess.run(
                ['podman', '--remote=false', 'pull', '--authfile', str(authentication_path), image_reference],
                env=command_environment,
                check=True,
            )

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


def update(*, source_directory: pathlib.Path, pin_file: pathlib.Path, interface: str) -> dict:
    """Install or replace source through the maintenance package's importer."""

    source_directory = pathlib.Path(source_directory).absolute()

    replace_existing = source_update.admit_destination(source_directory)
    release_pin = source_update.read_pin(pin_file)

    asset_name = (
        f"acquisition-owner-{release_pin['version']}.tar.gz"  # machine-string: acquisition source asset filename
    )

    source_published = False

    try:
        with tempfile.TemporaryDirectory(prefix="provider-tools-release-") as download_directory:
            archive_path = pathlib.Path(download_directory) / asset_name
            captured_pin = pathlib.Path(download_directory) / "release-pin.json"

            # The offline importer must use the pin selected before the transfer
            captured_pin.write_text(json.dumps(release_pin), encoding="ascii")

            release_tag = f"v{release_pin['version']}"  # machine-string: selected release tag

            with bound_proxy(interface, dns_servers=capture_dns_servers(interface)) as proxy_port:
                download_asset(
                    "numpde/nmr-provider-tools",
                    release_tag,
                    asset_name,
                    archive_path,
                    timeout_seconds=60,
                    proxy_port=proxy_port,
                )

            # The source is published only after the last route handler joins.
            release_manifest = source_update._import_admitted_destination(
                source=source_directory,
                pin=source_update.read_pin(captured_pin),
                archive=archive_path,
                replace_existing=replace_existing,
            )

            source_published = True
    except BaseException as download_failure:
        if source_published:
            download_failure.add_note(
                f"Acquisition source was published at {source_directory=}; release-download cleanup failed."
            )

        raise

    return release_manifest


def main() -> None:
    """Acquire declared public inputs through one explicitly selected interface."""

    if sys.argv[1:2] == ['images']:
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

        arguments_parser.add_argument("--source-dir", type=pathlib.Path, required=True)
        arguments_parser.add_argument("--pin-file", type=pathlib.Path, required=True)

        arguments_parser.add_argument(
            "--interface",
            required=True,
            help="Named host interface for DNS and source transfer."
        )

        arguments = arguments_parser.parse_args()

        update(source_directory=arguments.source_dir, pin_file=arguments.pin_file, interface=arguments.interface)


if __name__ == "__main__":
    main()
