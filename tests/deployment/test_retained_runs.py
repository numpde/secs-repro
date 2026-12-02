"""Completed build outputs inform menus; retained dependencies survive cleanup."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
import os
import shutil
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import work
from work import NoRetainedOutput

from work import allocate_run, clean_runs, complete_run, install_timer, latest_output, publish_images, read_record, recent_profiles, retained_run, timer_units, write_record


class RetainedRunTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary)
        self.now = datetime(2026, 12, 2, tzinfo=UTC)
        clock = self.enterContext(patch('work.datetime', wraps=datetime))
        clock.now.side_effect = lambda _zone: self.now

    def publish(self, profile='provider', dependencies=()):
        request = {'profile': profile, 'engine': 'unix:///fixture.sock', 'dependencies': list(dependencies)}
        with retained_run(self.root, 'build', request, 'images.json') as run:
            (run / 'inputs/payload').write_text('captured build input')
            (run / 'logs/build.log').write_text('build output')
            write_record(run / 'images.json', {'images': [{'tag': profile, 'id': 'sha256:fixture'}]})
        self.now += timedelta(seconds=1)
        return run.with_name(run.name.removesuffix('.in-progress'))

    def test_date_ordered_successes_supply_actual_output_suggestions(self):
        first = self.publish()
        second = self.publish('worker-cpu')
        self.assertRegex(first.name, r'^20261202-000000-000000_build$')
        self.assertLess(first.name, second.name)
        self.assertEqual(read_record(second / 'images.json')['outcome'], 'success')
        self.assertEqual(recent_profiles(self.root), ['worker-cpu', 'provider'])

    def test_lost_client_keeps_inputs_unpublished_and_protected(self):
        selected = self.publish()
        with self.assertRaisesRegex(RuntimeError, 'lost engine client'):
            with retained_run(self.root, 'build', {'profile': 'worker-cpu', 'engine': 'unix:///fixture.sock', 'dependencies': []}, 'images.json') as unfinished:
                (unfinished / 'inputs/payload').write_text('engine may still read this')
                raise RuntimeError('lost engine client')
        clean_runs(self.root, now=self.now + timedelta(days=100))
        self.assertTrue(unfinished.exists())
        self.assertTrue(selected.exists())
        self.assertEqual(recent_profiles(self.root), ['provider'])

    def test_completion_order_controls_suggestions_and_selected_run_protection(self):
        request = {'profile': 'provider', 'engine': 'unix:///fixture.sock', 'dependencies': []}
        with retained_run(self.root, 'build', request, 'images.json') as slow:
            self.now += timedelta(seconds=1)
            fast = self.publish()
            worker = self.publish('worker-cpu')
            write_record(slow / 'images.json', {'images': [{'tag': 'provider', 'id': 'sha256:slow'}]})
        slow = slow.with_name(slow.name.removesuffix('.in-progress'))
        self.assertLess(slow.name, fast.name)
        self.assertEqual(recent_profiles(self.root), ['provider', 'worker-cpu'])
        path, facts = latest_output(self.root, 'build', 'unix:///fixture.sock', 'provider')
        self.assertEqual(path, slow / 'images.json')
        self.assertEqual(facts['images'][0]['id'], 'sha256:slow')
        clean_runs(self.root, now=self.now + timedelta(days=31))
        self.assertTrue(slow.exists())
        self.assertTrue(worker.exists())
        self.assertFalse(fast.exists())


    def test_obsolete_payload_expires_then_whole_run_is_removed(self):
        old = self.publish()
        self.now += timedelta(days=8)
        current = self.publish()
        self.assertFalse((old / 'inputs/payload').exists())
        self.assertTrue((old / 'inputs/request.json').exists())
        self.assertTrue((old / 'logs/build.log').exists())
        legacy = self.root / 'tmp/older-layout'
        legacy.mkdir()
        clean_runs(self.root, now=self.now + timedelta(days=31))
        self.assertFalse(old.exists())
        self.assertTrue(current.exists())
        self.assertTrue(legacy.exists())

    def test_selected_output_protects_dependencies_transitively(self):
        first = self.publish()
        self.now += timedelta(days=20)
        second = self.publish(dependencies=[first.name])
        self.now += timedelta(days=20)
        third = self.publish(dependencies=[second.name])
        clean_runs(self.root, now=self.now + timedelta(days=100))
        for run in (first, second, third):
            self.assertTrue((run / 'inputs/payload').exists())

    def test_linked_inputs_block_cleanup_without_touching_external_data(self):
        old = self.publish()
        current = self.publish()
        external = self.root / 'external-inputs'
        (current / 'inputs').rename(external)
        (current / 'inputs').symlink_to(external, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'real operator-owned directory'):
            clean_runs(self.root, now=self.now + timedelta(days=40))
        self.assertTrue(old.exists())
        self.assertEqual((external / 'payload').read_text(), 'captured build input')

    def test_missing_dependency_blocks_the_entire_sweep(self):
        old = self.publish()
        current = self.publish()
        path = current / 'inputs/request.json'
        write_record(path, read_record(path) | {'dependencies': ['missing-run']})
        with self.assertRaisesRegex(ValueError, 'requires missing run'):
            clean_runs(self.root, now=self.now + timedelta(days=40))
        self.assertTrue(old.exists())

    def test_profile_prompt_uses_success_recency_with_static_allowed_choices(self):
        self.publish('worker-cpu')
        self.publish('not-an-allowed-profile')
        make = self.root / 'make'
        make.mkdir()
        source = Path(work.__file__).resolve().parent
        for name in ('operator.sh', 'work.py'):
            shutil.copyfile(source / name, make / name)
        result = subprocess.run(
            ['script', '--quiet', '--return', '--command',
             shlex.join(['bash', '-eu', '-c', 'source "$1"; choose PROFILE "provider worker-cpu worker-cuda" > "$2"', 'bash', str(make / 'operator.sh'), str(self.root / 'selected')]), '/dev/null'],
            input='1\n', text=True, capture_output=True,
            env={'PATH': str(Path(sys.executable).parent) + os.pathsep + '/usr/bin:/bin', 'REPRO_EXPLICIT_INPUTS': ''}, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / 'selected').read_text().strip(), 'worker-cpu')
        self.assertNotIn('not-an-allowed-profile', result.stdout)

    def test_daily_timer_uses_this_checkout_and_preserves_other_definitions(self):
        with patch('work.Path.home', return_value=self.root), patch('work.subprocess.run') as execute:
            install_timer(self.root)
            install_timer(self.root)
        units = self.root / '.config/systemd/user'
        timer = next(units.glob('*.timer'))
        self.assertIn('OnCalendar=daily\nPersistent=true', timer.read_text())
        service = next(units.glob('*.service'))
        self.assertIn(str(self.root / 'make/work.py'), service.read_text())
        self.assertEqual(execute.call_args_list[-1].args[0], ['systemctl', '--user', 'enable', '--now', timer.name])
        service.write_text('operator-owned replacement')
        with patch('work.Path.home', return_value=self.root), patch('work.subprocess.run') as execute:
            with self.assertRaises(FileExistsError):
                install_timer(self.root)
        execute.assert_not_called()
        self.assertEqual(service.read_text(), 'operator-owned replacement')

    def test_other_writers_cannot_replace_trusted_run_directories(self):
        self.publish()
        (self.root / 'tmp').chmod(0o777)
        with self.assertRaisesRegex(ValueError, 'only the operator'):
            clean_runs(self.root)

    def test_timer_arguments_preserve_literal_systemd_special_characters(self):
        unusual = self.root / 'repo $literal%"\\path'
        service = next(value for name, value in timer_units(unusual).items() if name.endswith('.service'))
        self.assertIn('$$literal%%\\"\\\\path', service)

    def cli_repository(self):
        repository = self.root / 'consumer'
        (repository / 'make').mkdir(parents=True)
        script = repository / 'make/work.py'
        shutil.copyfile(Path(work.__file__).resolve(), script)
        environment = {'PATH': str(Path(sys.executable).parent) + os.pathsep + '/usr/bin:/bin'}
        return repository, script, environment

    def run_cli(self, script, environment, *arguments, check=True):
        return subprocess.run([sys.executable, '-B', str(script), *arguments], capture_output=True, text=True, check=check, env=environment, timeout=3)

    def test_bash_binding_publishes_exact_iid_without_changing_stdout_contract(self):
        repository, script, environment = self.cli_repository()
        begin = self.run_cli(script, environment, 'begin', '--operation', 'build', '--profile', 'provider', '--engine', 'unix:///fixture.sock', '--output', 'images.json', '--revision', 'a' * 40)
        run = Path(begin.stdout.strip())
        self.assertEqual(read_record(run / 'inputs/request.json')['revision'], 'a' * 40)
        (run / 'inputs/build').mkdir()
        receipt = run / 'inputs/build/image-id'
        identity = 'sha256:' + 'a' * 64
        receipt.write_text(identity + '\n')
        result = self.run_cli(script, environment, 'publish', str(run), '--image-id-file', str(receipt), '--tag', 'provider:inputs-original', '--tag', 'provider:local')
        self.assertEqual(result.stdout, '')
        self.assertFalse(run.exists())
        completed = run.with_name(run.name.removesuffix('.in-progress'))
        self.assertEqual(read_record(completed / 'images.json')['images'], [{'id': identity, 'tag': 'provider:inputs-original'}, {'id': identity, 'tag': 'provider:local'}])
        self.assertEqual(recent_profiles(repository), ['provider'])
        result = self.run_cli(script, environment, 'output', '--operation', 'build', '--profile', 'provider', '--engine', 'unix:///fixture.sock')
        self.assertEqual(result.stdout, str(completed / 'images.json') + '\n')

    def test_output_selection_never_borrows_another_scope_or_unfinished_run(self):
        self.publish()
        for operation, engine, profile in (('prepare', 'unix:///fixture.sock', 'provider'), ('build', 'unix:///other.sock', 'provider'), ('build', 'unix:///fixture.sock', 'worker-cpu')):
            with self.subTest(operation=operation, engine=engine, profile=profile):
                with self.assertRaisesRegex(NoRetainedOutput, 'no successful retained run'):
                    latest_output(self.root, operation, engine, profile)
        request = {'profile': 'worker-cpu', 'engine': 'unix:///fixture.sock', 'dependencies': []}
        run = allocate_run(self.root, 'build', request, 'images.json')
        with self.assertRaises(NoRetainedOutput):
            latest_output(self.root, 'build', request['engine'], request['profile'])
        complete_run(self.root, run, {'exit_status': 23}, 'failure')
        with self.assertRaises(NoRetainedOutput):
            latest_output(self.root, 'build', request['engine'], request['profile'])

    def test_bash_begin_requires_the_owners_captured_revision_before_effects(self):
        repository, script, environment = self.cli_repository()
        arguments = ['begin', '--operation', 'build', '--profile', 'provider', '--engine', 'unix:///fixture.sock', '--output', 'images.json']
        for revision in ([], ['--revision', 'not-a-commit']):
            result = self.run_cli(script, environment, *arguments, *revision, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('revision', result.stderr)
            self.assertFalse((repository / 'tmp').exists())

    def test_missing_retained_record_is_not_an_absent_output_scope(self):
        completed = self.publish()
        (completed / 'images.json').unlink()
        with self.assertRaises(FileNotFoundError):
            latest_output(self.root, 'build', 'unix:///fixture.sock', 'provider')

    def test_bash_nonimage_owner_completes_its_declared_actual_output(self):
        repository, script, environment = self.cli_repository()
        begun = self.run_cli(script, environment, 'begin', '--operation', 'acquire', '--profile', 'provider', '--engine', 'unix:///fixture.sock', '--output', 'wheelhouse.json', '--revision', 'a' * 40)
        run = Path(begun.stdout.strip())
        facts = {'artifact_entries': [{'filename': 'fixture.whl', 'sha256': 'a' * 64}]}
        write_record(run / 'wheelhouse.json', facts)
        result = self.run_cli(script, environment, 'complete', str(run))
        self.assertEqual(result.stdout, '')
        path, published = latest_output(repository, 'acquire', 'unix:///fixture.sock', 'provider')
        self.assertEqual(path.name, 'wheelhouse.json')
        self.assertEqual(published['artifact_entries'], facts['artifact_entries'])
        self.assertEqual(recent_profiles(repository), ['provider'])

    def test_nonimage_completion_refuses_missing_malformed_or_fifo_outputs(self):
        _repository, script, environment = self.cli_repository()
        for state in ('missing', 'malformed', 'fifo'):
            with self.subTest(state=state):
                begun = self.run_cli(script, environment, 'begin', '--operation', 'check', '--profile', 'provider', '--engine', 'unix:///fixture.sock', '--output', 'wheelhouse.json', '--revision', 'a' * 40)
                run = Path(begun.stdout.strip())
                if state == 'malformed':
                    (run / 'wheelhouse.json').write_text('not JSON')
                elif state == 'fifo':
                    os.mkfifo(run / 'wheelhouse.json', 0o600)
                result = self.run_cli(script, environment, 'complete', str(run), check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(run.is_dir())

    def test_image_build_requires_iid_publication_and_explicit_untagged_choice(self):
        _repository, script, environment = self.cli_repository()
        begun = self.run_cli(script, environment, 'begin', '--operation', 'build', '--profile', 'test-input', '--engine', 'unix:///fixture.sock', '--output', 'images.json', '--revision', 'a' * 40)
        run = Path(begun.stdout.strip())
        write_record(run / 'images.json', {'images': []})
        rejected = self.run_cli(script, environment, 'complete', str(run), check=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn('builder IID receipt', rejected.stderr)
        receipt = run / 'inputs/image-id'
        receipt.write_text('sha256:' + 'a' * 64)
        result = self.run_cli(script, environment, 'publish', str(run), '--image-id-file', str(receipt), '--untagged')
        self.assertEqual(result.stdout, '')
        completed = run.with_name(run.name.removesuffix('.in-progress'))
        self.assertEqual(read_record(completed / 'images.json')['images'], [{'id': 'sha256:' + 'a' * 64, 'tag': None}])

    def test_invalid_iid_stays_unfinished_until_existing_owner_confirms_failure(self):
        repository, script, environment = self.cli_repository()
        begin = self.run_cli(script, environment, 'begin', '--operation', 'build', '--profile', 'provider', '--engine', 'unix:///fixture.sock', '--output', 'images.json', '--revision', 'a' * 40)
        run = Path(begin.stdout.strip())
        receipt = run / 'inputs/image-id'
        receipt.write_text('invalid identity\n')
        result = self.run_cli(script, environment, 'publish', str(run), '--image-id-file', str(receipt), '--tag', 'provider:local', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('must contain one image ID', result.stderr)
        self.assertTrue(run.exists())
        self.assertEqual(recent_profiles(repository), [])
        result = self.run_cli(script, environment, 'fail', str(run), '--exit-status', '23')
        self.assertEqual(result.stdout, '')
        failed = run.with_name(run.name.removesuffix('.in-progress') + '.failed')
        record = read_record(failed / 'images.json')
        self.assertEqual((record['outcome'], record['exit_status']), ('failure', 23))

    def test_another_operations_iid_cannot_be_claimed_as_this_output(self):
        request = {'profile': 'provider', 'engine': 'unix:///fixture.sock', 'dependencies': []}
        run = allocate_run(self.root, 'build', request, 'images.json')
        foreign = self.root / 'other-image-id'
        foreign.write_text('sha256:' + 'a' * 64)
        with self.assertRaisesRegex(ValueError, 'must belong to'):
            publish_images(self.root, run, foreign, ['provider:local'])
        self.assertTrue(run.exists())
        self.assertEqual(recent_profiles(self.root), [])

    def test_iid_whitespace_is_not_silently_normalized(self):
        request = {'profile': 'provider', 'engine': 'unix:///fixture.sock', 'dependencies': []}
        run = allocate_run(self.root, 'build', request, 'images.json')
        receipt = run / 'inputs/image-id'
        for raw in (' sha256:' + 'a' * 64, 'sha256:' + 'a' * 64 + '\n\n', 'sha256:' + 'a' * 64 + '\t', 'sha256:' + 'a' * 64 + '\r\n'):
            with self.subTest(raw=raw):
                receipt.write_text(raw)
                with self.assertRaisesRegex(ValueError, 'one image ID'):
                    publish_images(self.root, run, receipt, ['provider:local'])
        self.assertTrue(run.exists())

    def test_image_publication_cannot_replace_another_operation_output(self):
        request = {'profile': 'provider', 'engine': 'unix:///fixture.sock', 'dependencies': []}
        run = allocate_run(self.root, 'lock', request, 'lock.json')
        receipt = run / 'inputs/image-id'
        receipt.write_text('sha256:' + 'a' * 64)
        with self.assertRaisesRegex(ValueError, 'build run declaring images.json'):
            publish_images(self.root, run, receipt, ['provider:local'])
        self.assertTrue(run.exists())

    def test_fifo_records_and_iid_receipts_are_refused_without_blocking(self):
        _repository, script, environment = self.cli_repository()
        for kind in ('record', 'iid'):
            with self.subTest(kind=kind):
                begin = self.run_cli(script, environment, 'begin', '--operation', 'build', '--profile', 'provider', '--engine', 'unix:///fixture.sock', '--output', 'images.json', '--revision', 'a' * 40)
                run = Path(begin.stdout.strip())
                if kind == 'record':
                    path = run / 'inputs/request.json'
                    path.unlink()
                    arguments = ['profiles']
                    expected = 'bounded operator-owned regular file'
                else:
                    path = run / 'inputs/image-id'
                    arguments = ['publish', str(run), '--image-id-file', str(path), '--tag', 'provider:local']
                    expected = 'bounded operator-owned IID receipt'
                os.mkfifo(path, 0o600)
                result = self.run_cli(script, environment, *arguments, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)

    def test_terminal_timestamp_cannot_be_reallocated_before_effects(self):
        for outcome in ('success', 'failure'):
            with self.subTest(outcome=outcome):
                root = self.root / outcome
                root.mkdir()
                request = {'profile': 'provider', 'engine': 'unix:///fixture.sock', 'dependencies': []}
                run = allocate_run(root, 'build', request, 'images.json')
                complete_run(root, run, {'images': []}, outcome)
                with self.assertRaisesRegex(FileExistsError, 'already allocated'):
                    allocate_run(root, 'build', request, 'images.json')
                self.assertFalse(run.exists())
