"""Parser failure cannot turn an unexecuted dependency preparation into success."""

import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[2]


class WheelhouseOperationTests(unittest.TestCase):
    def prepare(self, project):
        temporary = self.enterContext(TemporaryDirectory())
        root = Path(temporary) / 'repository'
        pool = Path(temporary) / 'pool'
        pool.mkdir()
        for name in ('make', 'tools'):
            (root / name).mkdir(parents=True)
        for name in ('make/bootstrap/acquisition/tools/work.py', 'make/bootstrap/acquisition/tools/operator.sh', 'make/wheelhouse.mk',
                     'tools/image_operation_lock.sh', 'tools/retain_uncertain_stage.sh',
                     'tools/wheelhouse_inputs.py'):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, root / name)
        project_path = Path(temporary) / 'project.toml'
        project_path.write_text(project)
        (root / 'tools/wheelhouse_selection.sh').write_text('select_wheelhouse() { wheelhouse_directory=$FIXTURE_POOL; }\n')
        (root / 'tools/wheelhouse.sh').write_text('''capture_wheelhouse() {
    mkdir -p "$2"
    cp "$FIXTURE_PROJECT" "$2/pyproject.toml"
}
wheelhouse_run() {
    touch "$REPOSITORY_ROOT/worker-dispatched"
    printf '{"artifacts":[]}\\n'
}
''')
        makefile = root / 'Makefile'
        makefile.write_text('SHELL := /bin/bash\n.SHELLFLAGS := -eu -o pipefail -c\n.ONESHELL:\n'
                            'REPOSITORY_ROOT := $(CURDIR)\nexport REPOSITORY_ROOT\n'
                            'export SECS_DOCKER_ENDPOINT := unix:///fixture.sock\nPYTHON_BASE := fixture-image\n'
                            'DOCKER_MAKE := $(MAKE) --no-print-directory\n'
                            'include make/wheelhouse.mk\nprovider/wheelhouse/tool:\n\t@true\n')
        for arguments in (['init', '--quiet'], ['add', '.'], ['-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '--quiet', '-m', 'Fixture']):
            subprocess.run(['git', '-C', str(root), *arguments], check=True, capture_output=True)
        environment = os.environ.copy()
        for name in ('MAKEFLAGS', 'MFLAGS', 'GNUMAKEFLAGS', 'MAKEOVERRIDES', 'MAKEFILES', 'MAKELEVEL', 'BASH_ENV', 'ENV'):
            environment.pop(name, None)
        environment.update(FIXTURE_POOL=str(pool), FIXTURE_PROJECT=str(project_path))
        result = subprocess.run(['make', '--no-print-directory', 'wheelhouse/prepare', 'PROFILE=provider'], cwd=root,
                                env=environment, capture_output=True, text=True, timeout=10)
        return root, result

    def test_invalid_captured_project_refuses_without_dispatch_or_success(self):
        root, result = self.prepare('[tool.wheelhouse.sources\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((root / 'worker-dispatched').exists())
        self.assertEqual(list((root / 'tmp').glob('*_prepare')), [])
        (failed,) = (root / 'tmp').glob('*_prepare.failed')
        self.assertEqual(json.loads((failed / 'wheelhouse.json').read_text())['outcome'], 'failure')
        self.assertIn('TOMLDecodeError', (failed / 'logs/build.log').read_text())

    def test_valid_project_without_exact_wheels_is_a_completed_empty_preparation(self):
        root, result = self.prepare('[tool.wheelhouse.sources]\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((root / 'worker-dispatched').exists())
        (completed,) = (root / 'tmp').glob('*_prepare')
        record = completed / 'wheelhouse.json'
        self.assertEqual(json.loads(record.read_text())['results'], [])
        self.assertEqual(record.stat().st_mode & 0o777, 0o600)
