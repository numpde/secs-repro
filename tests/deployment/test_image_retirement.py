import datetime
import json
import io
import os
from contextlib import redirect_stderr
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

from tools import retire_images as retirement

NOW = datetime.datetime(2026, 11, 3, tzinfo=datetime.timezone.utc)


def image(number, input_number, *, tags=None, digests=None, age=48, role="cpu"):
    key = retirement.LABELS[role]
    label = {key: f"{input_number:064x}"}

    if role != "provider":
        label["io.secs-repro.packages.variant"] = role

    name = "provider" if role == "provider" else "packages-" + role

    return {
        "Id": "sha256:" + f"{number:064x}",
        "Config": {"Labels": label},
        "RepoTags": [f"secs-repro/{name}:inputs-{input_number:064x}"] if tags is None else tags,
        "RepoDigests": digests or [],
        "Created": (NOW - datetime.timedelta(hours=age)).isoformat(),
    }


class ImageRetirementTests(unittest.TestCase):
    def test_timed_out_removal_reports_uncertain_outcome(self):
        with mock.patch.object(retirement.subprocess, "run", side_effect=subprocess.TimeoutExpired("docker", 30)):
            with self.assertRaisesRegex(retirement.Refused, "outcome is unconfirmed"):
                retirement.docker("image", "rm", "--no-prune", "sha256:" + "a" * 64)

    def test_image_work_holds_the_checkout_lock(self):
        helper = pathlib.Path(retirement.ROOT) / "tools/image_operation_lock.sh"

        with tempfile.TemporaryDirectory() as checkout:
            command = 'source "$1"; hold_image_operation_lock "$2"; flock -xn "$2" true'
            result = subprocess.run(["bash", "-c", command, "lock-test", str(helper), checkout], capture_output=True)

        self.assertNotEqual(result.returncode, 0)

    def test_automatic_retirement_defers_to_an_active_borrower(self):
        checkout = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(retirement, 'ROOT', checkout))
        self.enterContext(retirement.checkout_image_lease(checkout, exclusive=True))
        with mock.patch.object(retirement, 'retire') as retire:
            self.assertEqual(0, retirement.main(['--automatic']))
            retire.assert_not_called()
            with redirect_stderr(io.StringIO()) as diagnostic:
                self.assertEqual(1, retirement.main([]))
            self.assertIn('another build or deployment is active', diagnostic.getvalue())

    def test_success_cleanup_releases_lock_and_keeps_image_stdout_clean(self):
        helper = pathlib.Path(retirement.ROOT) / "tools/image_operation_lock.sh"

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            python = root / "python3"

            python.write_text('#!/bin/bash\n'
                'flock -xn "$PWD" echo retired\n')

            python.chmod(0o755)
            command = 'set -eu; source "$1"; hold_image_operation_lock "$2"; retire_images_after_operation "$2"; echo image-id'

            result = subprocess.run(
                ["bash", "-c", command, "lock-test", str(helper), directory],
                env={**os.environ, "PATH": str(root) + os.pathsep + os.environ["PATH"]},
                capture_output=True,
                text=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "image-id\n")
            self.assertEqual(result.stderr, "retired\n")

    def test_retires_recent_obsolete_images_but_preserves_consumers_and_aliases(self):
        current = image(1, 1, tags=["secs-repro/packages-cpu:local"])
        old = image(2, 2)
        pinned = image(3, 3)
        recent = image(4, 4, age=23)
        foreign = image(5, 5, tags=["other/image:keep"])
        digest = image(6, 6, digests=["other/image@sha256:" + "f" * 64])
        current_input = image(7, 1)
        images = [current, old, pinned, recent, foreign, digest, current_input]

        self.assertEqual(retirement.select(images, {pinned["Id"]}), [old["Id"], recent["Id"]])

    def test_missing_current_moving_tag_preserves_role(self):
        self.assertEqual(retirement.select([image(2, 2)], set()), [])

    def test_invalid_package_variant_is_not_owned_as_provider(self):
        current = image(1, 1, tags=["secs-repro/provider:local"], role="provider")
        invalid = image(2, 2, tags=[], role="cpu")
        invalid["Config"]["Labels"]["io.secs-repro.packages.variant"] = "provider"

        self.assertEqual(retirement.select([current, invalid], set()), [])

    def test_retained_build_receipt_protects_the_recorded_image(self):
        for prefix in ("secs-package-inputs", "secs-provider-inputs", "secs-input-tests"):
            with self.subTest(prefix=prefix), tempfile.TemporaryDirectory() as directory:
                stage = pathlib.Path(directory) / (prefix + ".test")

                stage.mkdir()
                identifier = "sha256:" + "a" * 64

                (stage / "image-id").write_text(identifier + "\n")

                with (
                    mock.patch.object(retirement, "STAGE_ROOT", pathlib.Path(directory)),
                    mock.patch.object(retirement, "ROOT", pathlib.Path(directory)),
                ):
                    self.assertEqual(retirement.staged_images(), {identifier})

    def test_unfinished_engine_runs_refuse_before_docker_regardless_of_iid(self):
        from make.bootstrap.acquisition.tools.work import allocate_run

        for engine in ('unix:///fixture.sock', None):
            for receipt in (None, 'sha256:' + 'a' * 64, 'incomplete'):
                with self.subTest(engine=engine, receipt=receipt), tempfile.TemporaryDirectory() as temporary:
                    root = pathlib.Path(temporary)

                    run = allocate_run(
                        root,
                        'build',
                        {'profile': 'provider', 'engine': engine, 'dependencies': []},
                        'images.json'
                    )

                    if receipt is not None:
                        (run / 'inputs/image-id').write_text(receipt)

                    with (
                        mock.patch.object(retirement, 'ROOT', root),
                        mock.patch.dict(os.environ, {'SECS_DOCKER_ENDPOINT': 'unix:///fixture.sock'}),
                        mock.patch.object(retirement, 'docker') as docker,
                        redirect_stderr(io.StringIO()) as diagnostic,
                    ):
                        self.assertEqual(1, retirement.main([]))

                    self.assertIn('unfinished', diagnostic.getvalue())
                    docker.assert_not_called()

    def test_completed_artifact_is_not_a_legacy_image_pin(self):
        from make.bootstrap.acquisition.tools.work import allocate_run, complete_run

        for outcome in ('success', 'failure'):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as temporary:
                root = pathlib.Path(temporary)

                run = allocate_run(
                    root,
                    'build',
                    {'profile': 'provider', 'engine': 'unix:///fixture.sock', 'dependencies': []},
                    'images.json',
                )

                complete_run(root, run, {'images': [{'id': 'sha256:' + 'a' * 64, 'tag': 'provider:local'}]}, outcome)

                with (
                    mock.patch.object(retirement, 'ROOT', root),
                    mock.patch.object(retirement, 'STAGE_ROOT', root / 'no-legacy-stages'),
                ):
                    self.assertEqual(set(), retirement.staged_images())

    def test_missing_alias_metadata_refuses_before_selection(self):
        current = image(1, 1, tags=["secs-repro/packages-cpu:local"])
        old = image(2, 2)

        del old["RepoDigests"]

        with self.assertRaises(retirement.Refused):
            retirement.select([current, old], set())

    def test_invalid_container_inventory_prevents_removal(self):
        checkout = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(retirement, 'ROOT', checkout))
        with (
            mock.patch.object(retirement, "pins", return_value=set()),
            mock.patch.object(retirement, "staged_images", return_value=set()),
            mock.patch.object(retirement, "docker", return_value="bad-container\n") as docker,
        ):
            with self.assertRaises(retirement.Refused):
                retirement.retire()

            docker.assert_called_once_with("ps", "--all", "--quiet", "--no-trunc")

    def test_rechecks_aliases_before_removing_an_image(self):
        checkout = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(retirement, 'ROOT', checkout))
        current = image(1, 1, tags=["secs-repro/packages-cpu:local"])
        old = image(2, 2)
        changed = dict(old, RepoTags=["someone/retained:tag"])
        removals = []

        def fake_docker(*args):
            if args[:2] == ("image", "ls"):
                return current["Id"] + "\n" + old["Id"] + "\n"

            if args[:2] == ("image", "inspect"):
                return json.dumps([changed] if len(args) == 3 else [current, old])

            if args[:2] == ("image", "rm"):
                removals.append(args)

            return ""

        with (
            mock.patch.object(retirement, "pins", return_value=set()),
            mock.patch.object(retirement, "staged_images", return_value=set()),
            mock.patch.object(retirement, "docker", side_effect=fake_docker),
        ):
            retirement.retire()

        self.assertEqual(removals, [])


if __name__ == "__main__":
    unittest.main()
