"""A shared wheel pool is selected explicitly and never replaced wholesale."""

import hashlib
from io import BytesIO
import json
import os
import subprocess
import tarfile
import runpy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tools.wheelhouse_inputs import capture, build_context

ROOT = Path(__file__).resolve().parents[2]
stream_context = runpy.run_path(str(ROOT / 'tools/bootstrap/acquisition/acquisition_tool/context.py'))['stream_context']

def standalone_make_environment():
    environment = os.environ.copy()
    environment.pop("MAKELEVEL", None)
    environment.pop("MAKEFLAGS", None)
    return environment

class SharedWheelhouseTests(unittest.TestCase):

    def test_stream_contains_only_selected_bytes_and_rejects_changed_input(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'module.py'
            source.write_bytes(b'value = 1\n')
            wheel = root / 'selected.whl'
            wheel.write_bytes(b'wheel bytes')
            (root / 'private.key').write_bytes(b'not a build input')
            sources = [{'path': str(source), 'destination': 'src/module.py',
                        'sha256': hashlib.sha256(source.read_bytes()).hexdigest(), 'executable': False}]
            wheels = [{'filename': wheel.name, 'directory': 'provider_wheels',
                       'sha256': hashlib.sha256(wheel.read_bytes()).hexdigest()}]
            output = BytesIO()
            (root / 'sources.json').write_text(json.dumps(sources))
            (root / 'manifest.json').write_text(json.dumps(wheels))
            build_context(root, root)
            manifest = json.loads((root / 'context.json').read_text())
            stream_context(manifest, output)
            with tarfile.open(fileobj=BytesIO(output.getvalue())) as archive:
                self.assertEqual(set(archive.getnames()), {'src/module.py', 'provider_wheels/selected.whl'})
                self.assertEqual(archive.extractfile('src/module.py').read(), source.read_bytes())
            for changed in (source, wheel):
                original = changed.read_bytes()
                changed.write_bytes(original + b'changed')
                with self.assertRaises(ValueError):
                    stream_context(manifest, BytesIO())
                changed.write_bytes(original)

    def test_changed_project_cannot_use_an_old_lock(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            repo, pool, stage = root / 'repo', root / 'pool', root / 'stage'
            for path in (repo / 'builds/provider', pool, stage):
                path.mkdir(parents=True)
            tool = pool / 'wheelhouse.pyz'
            tool.write_bytes(b'pinned tool')
            (repo / 'builds/wheelhouse-release.json').write_text(json.dumps({
                'name': tool.name, 'sha256': hashlib.sha256(tool.read_bytes()).hexdigest()}))
            project = repo / 'builds/provider/pyproject.toml'
            project.write_text('original project')
            (project.parent / 'wheelhouse.lock').write_text(json.dumps({
                'project-sha256': hashlib.sha256(project.read_bytes()).hexdigest()}))
            project.write_text('updated dependency')
            with self.assertRaisesRegex(ValueError, 'dependency declaration changed'):
                capture(repo, pool, stage, 'provider')

    def test_package_stream_excludes_generated_bytecode(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            stage, repo = root / 'stage', root / 'repo'
            stage.mkdir()
            for role in ('packages', 'native'):
                (stage / f'{role}.json').write_text('[]')
                (stage / f'{role}.lock').write_text('lock')
            for name in ('containers/packages/Dockerfile', 'pyproject.toml', 'secs/pyproject.toml',
                         'secs/README.md', 'src/module.py', 'src/__pycache__/module.pyc',
                         'secs/src/module.py', 'secs/src/module.pyo'):
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('content')
            subprocess.run(['python3', str(ROOT / 'tools/packages_stream_inputs.py'), str(stage), str(ROOT), 'cpu', '--installer'],
                           capture_output=True, check=True)
            subprocess.run(['python3', str(ROOT / 'tools/packages_stream_inputs.py'), str(stage), str(repo), 'cpu'],
                           capture_output=True, check=True)
            destinations = {item['destination'] for item in json.loads((stage / 'sources.json').read_text())}
            self.assertIn('tools/bootstrap/acquisition/acquisition_tool/installer/wheels/pip-26.2.2-py3-none-any.whl', destinations)
            self.assertEqual(json.loads((stage / 'manifest.json').read_text()), [])
            self.assertIn('src/module.py', destinations)
            self.assertIn('secs/src/module.py', destinations)
            self.assertNotIn('src/__pycache__/module.pyc', destinations)
            self.assertNotIn('secs/src/module.pyo', destinations)

    def test_provider_stream_binds_secret_copier_bytes_to_source_identity(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            stage, repo = root / 'stage', root / 'repo'
            stage.mkdir()
            (stage / 'manifest.json').write_text('[]')
            (stage / 'provider.lock').write_text('lock')
            for name in ('src/nmr_input/__init__.py', 'src/nmr_input/refs.py', 'src/nmr_input/errors.py',
                         'src/secs_inference/__init__.py', 'src/secs_inference/model_failure.py',
                         'src/secs_inference/provider/main.py'):
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('content')
            helper = repo / 'tools/copy_deployment_secrets.py'
            helper.parent.mkdir()
            original = (ROOT / 'tools/copy_deployment_secrets.py').read_bytes()
            installer = subprocess.run(['python3', str(ROOT / 'tools/provider_stream_inputs.py'), str(stage), str(ROOT), '--installer'],
                                       capture_output=True, text=True, check=False)
            self.assertEqual(0, installer.returncode, msg=installer.stderr)
            identities = []
            for content in (original, original + b'\n# Changed image-owned copier.\n'):
                helper.write_bytes(content)
                result = subprocess.run(['python3', str(ROOT / 'tools/provider_stream_inputs.py'), str(stage), str(repo)],
                                        capture_output=True, text=True, check=False)
                self.assertEqual(0, result.returncode, msg=result.stderr)
                identities.append(result.stdout.strip())
                entries = json.loads((stage / 'sources.json').read_text())
                selected = [entry for entry in entries if entry['destination'] == 'tools/copy_deployment_secrets.py']
                self.assertEqual(1, len(selected))
                self.assertEqual(hashlib.sha256(content).hexdigest(), selected[0]['sha256'])
                self.assertEqual(content, Path(selected[0]['path']).read_bytes())
            self.assertNotEqual(identities[0], identities[1])

    def test_unattended_build_requires_an_explicit_pool(self):
        result = subprocess.run(['make', '--no-print-directory', 'provider/image', 'DOCKER_CONTEXT=default'], cwd=ROOT,
                                capture_output=True, text=True, timeout=10, env=standalone_make_environment())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('WHEELHOUSE=', result.stderr)

    def test_pool_cannot_overlap_the_checkout(self):
        with TemporaryDirectory(dir=ROOT) as nested:
            result = subprocess.run(['make', '--no-print-directory', 'provider/image', 'DOCKER_CONTEXT=default', f'WHEELHOUSE={nested}'],
                                    cwd=ROOT, capture_output=True, text=True, timeout=10, env=standalone_make_environment())
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('outside the repository', result.stderr)

if __name__ == '__main__':
    unittest.main()
