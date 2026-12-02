"""E2E records become terminal only after their existing CID owners retire."""

import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[2]


class E2ERunRecordTests(unittest.TestCase):
    def execute(self, target, *, mode='normal', test_status=0):
        temporary = self.enterContext(TemporaryDirectory())
        root = Path(temporary)
        for name in ('make', 'tools', 'cache', 'checkpoint'):
            (root / name).mkdir()
        for name in ('make/bootstrap/acquisition/tools/work.py', 'make/tests.mk', 'tools/image_operation_lock.sh', 'tools/wheelhouse_inputs.py'):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, root / name)
        (root / 'checkpoint/manifest.json').write_text('{"fixture":true}')
        (root / 'model.lock.toml').write_text('fixture model lock')
        (root / 'tools/engine_identity.py').write_text('print("0:0")\n')
        (root / 'tools/retire_images.py').write_text('')
        (root / 'tools/fake_docker.py').write_text('''import json, os
from pathlib import Path
import sys
args = sys.argv[1:]
root = Path.cwd()
def event(value):
    with (root / 'calls.jsonl').open('a') as stream:
        stream.write(json.dumps(value) + '\\n')
if args[0] == 'run':
    receipt = Path(args[args.index('--cidfile') + 1])
    role = receipt.stem
    identity = {'container': 'a', 'worker': 'b', 'controller': 'c'}[role] * 64
    event({'action': 'run', 'role': role, 'id': identity})
    if os.environ['FIXTURE_MODE'] == 'missing-cid':
        raise SystemExit(23)
    receipt.write_text('bad\\n' if os.environ['FIXTURE_MODE'] == 'malformed-cid' else identity + '\\n')
    if '--detach' in args:
        print(identity)
    else:
        print('native fixture stdout')
        print('native fixture stderr', file=sys.stderr)
        raise SystemExit(int(os.environ['FIXTURE_TEST_STATUS']))
elif args[0] == 'rm':
    event({'action': 'rm', 'id': args[-1]})
    if os.environ['FIXTURE_MODE'] == 'controller-removal-fails' and args[-1] == 'c' * 64:
        raise SystemExit(1)
elif args[0] == 'logs':
    print('retained container log')
else:
    raise SystemExit('unexpected external command')
''')
        (root / 'Makefile').write_text('SHELL := /bin/bash\n.SHELLFLAGS := -eu -o pipefail -c\n.ONESHELL:\n'
                                       'REPOSITORY_ROOT := $(CURDIR)\nexport REPOSITORY_ROOT\n'
                                       'export SECS_DOCKER_ENDPOINT := unix:///fixture.sock\n'
                                       'HOST_UID := $(shell id -u)\nHOST_GID := $(shell id -g)\n'
                                       'MOLFORMER_CACHE := $(CURDIR)/cache\nCHECKPOINT_DIRECTORY := $(CURDIR)/checkpoint\n'
                                       'MOLFORMER_LOCK := $(CURDIR)/model.lock.toml\n'
                                       'DOCKER := python3 tools/fake_docker.py\nDOCKER_MAKE := $(MAKE) --no-print-directory\n'
                                       'include make/tests.mk\nprovider/image:\n\t@printf "sha256:' + 'a' * 64 + '\\n"\npackages/cpu/image:\n\t@printf "sha256:' + 'b' * 64 + '\\n"\n')
        for arguments in (['init', '--quiet'], ['add', '.'], ['-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '--quiet', '-m', 'Fixture']):
            subprocess.run(['git', '-C', str(root), *arguments], check=True, capture_output=True)
        environment = os.environ.copy()
        for name in ('MAKEFLAGS', 'MFLAGS', 'GNUMAKEFLAGS', 'MAKEOVERRIDES', 'MAKEFILES', 'MAKELEVEL', 'BASH_ENV', 'ENV'):
            environment.pop(name, None)
        environment.update(FIXTURE_MODE=mode, FIXTURE_TEST_STATUS=str(test_status))
        result = subprocess.run(['make', '--no-print-directory', target], cwd=root, env=environment, capture_output=True, text=True, timeout=10)
        return root, result

    def test_success_keeps_test_streams_and_publishes_after_exact_removal(self):
        for target in ('test/provider/mock-runner/e2e', 'test/provider/e2e'):
            with self.subTest(target=target):
                root, result = self.execute(target)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, 'native fixture stdout\n')
                self.assertIn('native fixture stderr', result.stderr)
                (run,) = (root / 'tmp').glob('*_test')
                self.assertEqual(json.loads((run / 'test.json').read_text())['exit_status'], 0)
                self.assertEqual((run / 'logs/stdout.log').read_text(), result.stdout)
                inputs = json.loads((run / 'inputs/e2e/inputs.json').read_text())
                self.assertEqual(inputs['provider_image'], 'sha256:' + 'a' * 64)
                if target == 'test/provider/e2e':
                    self.assertEqual(inputs['worker_image'], 'sha256:' + 'b' * 64)
                    self.assertEqual(len(inputs['checkpoint_manifest']['sha256']), 64)
                    self.assertEqual(inputs['molformer_cache'], str(root / 'cache'))
                calls = [json.loads(line) for line in (root / 'calls.jsonl').read_text().splitlines()]
                removed = [call['id'] for call in calls if call['action'] == 'rm']
                self.assertEqual(removed, ['a' * 64] if 'mock-runner' in target else ['c' * 64, 'b' * 64])

    def test_native_failure_status_and_logs_survive_confirmed_retirement(self):
        for target in ('test/provider/mock-runner/e2e', 'test/provider/e2e'):
            with self.subTest(target=target):
                root, result = self.execute(target, test_status=23)
                self.assertEqual(result.returncode, 2)
                self.assertIn('Error 23', result.stderr)
                self.assertEqual(result.stdout, 'native fixture stdout\n')
                self.assertIn('native fixture stderr', result.stderr)
                (run,) = (root / 'tmp').glob('*_test.failed')
                self.assertEqual(json.loads((run / 'test.json').read_text())['exit_status'], 23)
                self.assertTrue((run / 'inputs/e2e').is_dir())

    def test_unconfirmed_controller_removal_preserves_worker_and_unfinished_record(self):
        root, result = self.execute('test/provider/e2e', mode='controller-removal-fails')
        self.assertNotEqual(result.returncode, 0)
        (run,) = (root / 'tmp').glob('*_test.in-progress')
        self.assertFalse((run / 'test.json').exists())
        self.assertEqual((run / 'inputs/e2e/test-exit-status').read_text(), '0\n')
        self.assertTrue((run / 'inputs/e2e/worker.cid').is_file())
        self.assertTrue((run / 'inputs/e2e/state').is_dir())
        calls = [json.loads(line) for line in (root / 'calls.jsonl').read_text().splitlines()]
        self.assertEqual([call['id'] for call in calls if call['action'] == 'rm'], ['c' * 64])

    def test_missing_or_malformed_identity_never_removes_by_name_or_publishes(self):
        for mode in ('missing-cid', 'malformed-cid'):
            with self.subTest(mode=mode):
                root, result = self.execute('test/provider/mock-runner/e2e', mode=mode)
                self.assertNotEqual(result.returncode, 0)
                (run,) = (root / 'tmp').glob('*_test.in-progress')
                self.assertFalse((run / 'test.json').exists())
                self.assertEqual((run / 'inputs/e2e/test-exit-status').read_text(), '23\n' if mode == 'missing-cid' else '0\n')
                calls = [json.loads(line) for line in (root / 'calls.jsonl').read_text().splitlines()]
                self.assertFalse(any(call['action'] == 'rm' for call in calls))
