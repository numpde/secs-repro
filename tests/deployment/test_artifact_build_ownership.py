"""Image artifacts retain captures while the existing engine owner settles work."""

import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from make.bootstrap.acquisition.tools.work import allocate_run, read_record


ROOT = Path(__file__).resolve().parents[2]


class ArtifactBuildOwnershipTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.root = Path(temporary)
        for name in ('tools', 'make'):
            (self.root / name).mkdir()
        shutil.copyfile(ROOT / 'tools/retain_uncertain_stage.sh', self.root / 'tools/retain_uncertain_stage.sh')
        shutil.copyfile(ROOT / 'tools/image_operation_lock.sh', self.root / 'tools/image_operation_lock.sh')
        (self.root / 'make/bootstrap/acquisition/tools/work.py').parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / 'make/bootstrap/acquisition/tools/work.py', self.root / 'make/bootstrap/acquisition/tools/work.py')
        self.artifact_run = allocate_run(self.root, 'build', {'profile': 'provider', 'engine': 'unix:///fixture.sock', 'dependencies': []}, 'images.json')

    def owner(self, active, status, *, settled=False):
        script = r'''source "$1"
secs_engine_active=$3
run=$2
mkdir -m 700 "$run/inputs/build"
printf retained > "$run/inputs/build/capture"
trap 'retain_artifact_run "$run"' EXIT
if [[ $5 == settled ]]; then
    begin_retained_engine "$run/inputs/build"
    printf 'retired\n' > "$SECS_RETIREMENT_RECEIPT"
fi
exit "$4"
'''
        return subprocess.run(['bash', '-eu', '-c', script, 'bash', str(self.root / 'tools/retain_uncertain_stage.sh'), str(self.artifact_run), str(active), str(status), 'settled' if settled else 'unsettled'], cwd=self.root, capture_output=True, text=True, timeout=10)

    def test_unknown_engine_keeps_the_whole_unfinished_capture(self):
        result = self.owner(1, 143)
        self.assertEqual(result.returncode, 143)
        self.assertIn('retirement is unconfirmed', result.stderr)
        self.assertEqual((self.artifact_run / 'inputs/build/capture').read_text(), 'retained')

    def test_unknown_engine_cannot_return_success(self):
        result = self.owner(1, 0)
        self.assertEqual(result.returncode, 1)
        self.assertTrue(self.artifact_run.exists())

    def test_known_failure_preserves_its_status_and_captured_inputs(self):
        result = self.owner(0, 23)
        self.assertEqual(result.returncode, 23, result.stderr)
        failed = self.artifact_run.with_name(self.artifact_run.name.removesuffix('.in-progress') + '.failed')
        self.assertEqual(read_record(failed / 'images.json')['exit_status'], 23)
        self.assertEqual((failed / 'inputs/build/capture').read_text(), 'retained')

    def test_sdk_retirement_receipt_authorizes_terminal_failure(self):
        result = self.owner(1, 143, settled=True)
        self.assertEqual(result.returncode, 143, result.stderr)
        failed = self.artifact_run.with_name(self.artifact_run.name.removesuffix('.in-progress') + '.failed')
        self.assertEqual(read_record(failed / 'images.json')['exit_status'], 143)
        self.assertEqual(list(self.root.glob('.secs-retirement.*')), [])

    def test_literal_variant_is_refused_before_capture_or_engine_dispatch(self):
        makefile = self.root / 'Makefile'
        makefile.write_text('SHELL := /bin/bash\n.SHELLFLAGS := -eu -o pipefail -c\n.ONESHELL:\n' + f'REPOSITORY_ROOT := {self.root}\ninclude {ROOT}/make/packages.mk\n')
        marker = self.root / 'expanded-variant'
        environment = os.environ.copy()
        for name in ('MAKEFLAGS', 'MFLAGS', 'GNUMAKEFLAGS', 'MAKEOVERRIDES', 'MAKEFILES', 'MAKELEVEL', 'BASH_ENV', 'ENV'):
            environment.pop(name, None)
        result = subprocess.run(['make', '--no-print-directory', '-f', str(makefile), 'packages/image', 'VARIANT=$(shell touch ' + str(marker) + ')'], cwd=self.root, env=environment, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('VARIANT must be cpu or gpu', result.stderr)
        self.assertFalse(marker.exists())
