"""Arrange uploaded bytes and observe production boundaries; never decode them."""

from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile, TemporaryDirectory, mkdtemp
import unittest
from unittest.mock import Mock
from zipfile import ZipFile

from provider_core.upload_file import VerifiedUploadFile
from provider_core.validation.upstream.nmr.v1.upload_response import UploadMember, UploadSet
from provider_core.model_feedback import feedback_document
from provider_core.conversation import ToolConversation
from secs_inference.provider.input_observation import INVENTORY_CODEC, REJECTION_CODEC, PREPARATION_CODEC, inspection_feedback, inspection_rejection, preparation_rejection
from nmr_input.refs import SourceRef

from secs_inference.provider.worker_model import ScientificHandler, ScientificWorkerConfig


FIXTURES = Path('/fixtures/input')
ATTEMPT_REF = 'execution_attempt:sha256:' + '1' * 64
OTHER_ATTEMPT_REF = 'execution_attempt:sha256:' + '2' * 64


class WorkerCase(unittest.TestCase):
    def setUp(self):
        self.workspace = TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        self.root = Path(self.workspace.name)
        self.files = {}
        self.inference = Mock()
        self.candidates = Mock()
        self.model_projection = ToolConversation((Mock(),), max_turns=1, secrets=())
        self.worker = ScientificHandler(self.inference, self.candidates,
            ScientificWorkerConfig('unused', 'unused', device='cpu'))

    def upload(self, name, ref='upload:sample', *, contents=None):
        if contents is None:
            path = FIXTURES / name
        else:
            path = Path(mkdtemp(dir=self.root, prefix='upload-')) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(contents.encode() if isinstance(contents, str) else contents)
        self.files[ref] = str(path)
        return ref

    def archive(self, members, ref='upload:sample'):
        path = self.root / f'archive-{len(self.files)}.zip'
        with ZipFile(path, 'w') as archive:
            for name, contents in members:
                archive.writestr(name, contents)
        self.files[ref] = str(path)
        return ref

    def worker_request(self, operation, *, attempt_ref=ATTEMPT_REF, **arguments):
        receipts = {}
        for ref, filename in self.files.items():
            path = Path(filename)
            if path.parent != self.root:
                with NamedTemporaryFile(dir=self.root, prefix="source-", delete=False) as output:
                    destination = Path(output.name)
                shutil.copyfile(path, destination)
                self.files[ref] = str(path := destination)
            contents = path.read_bytes()
            receipts[ref] = asdict(VerifiedUploadFile("job:fixture", ref, len(contents),
                "sha256:" + sha256(contents).hexdigest(), path.name))
        response = self.worker({'operation': operation, 'job_ref': 'job:fixture', 'receipts': receipts,
                            'directory': str(self.root), 'attempt_ref': attempt_ref,
                            'max_upload_bytes': 128 * 1024 * 1024,
                            'max_total_bytes': 256 * 1024 * 1024, **arguments})
        return response

    def request(self, operation, *, attempt_ref=ATTEMPT_REF, **arguments):
        response = self.worker_request(operation, attempt_ref=attempt_ref, **arguments)
        uploads = UploadSet('job:fixture', tuple(UploadMember(ref, 'fixture', Path(filename).stat().st_size, None)
                                                for ref, filename in self.files.items()))
        if response['outcome'] == 'inspected':
            inventory = INVENTORY_CODEC.decode(response['facts'].encode('utf-8'))
            response['facts'] = feedback_document(inspection_feedback(
                inventory, source=SourceRef(**arguments['source']), job_ref='job:fixture', uploads=uploads, secrets=(),
            ))
        elif response['outcome'] == 'input_rejected':
            if operation == 'inspect':
                issue = REJECTION_CODEC.decode(response['rejection'].encode('utf-8'))
                signal = inspection_rejection(issue, source=SourceRef(**arguments['source']),
                    job_ref='job:fixture', uploads=uploads, secrets=())
            else:
                rejection = PREPARATION_CODEC.decode(response['rejection'].encode('utf-8'))
                signal = preparation_rejection(rejection, job_ref='job:fixture', uploads=uploads, secrets=())
            response['correction'] = self.model_projection.correction_text(signal)
            response['rejection_signal'] = signal
        return response

    def search(self, *, attempt_ref=ATTEMPT_REF, selection):
        prepared = self.request('prepare', attempt_ref=attempt_ref, selection=selection)
        if prepared['outcome'] == 'input_rejected':
            return prepared
        return self.worker({'operation': 'execute', 'attempt_ref': attempt_ref,
                            'prepared_handle': prepared['prepared_handle']})

    def discover(self, ref='upload:sample', member=None):
        response = self.request('inspect', source={'upload_ref': ref, 'member': member})
        self.assertEqual(response['outcome'], 'inspected')
        facts = response['facts']
        self.assertTrue('representations' in facts,
            'Discovery must expose representations; current facts: ' + ', '.join(facts))
        self.assertIsInstance(facts['representations'], list)
        self.assertIs(type(facts.get('complete')), bool, 'Discovery must disclose whether its inventory is complete')
        self.assertIsInstance(facts.get('issues'), list)
        for issue in facts['issues']:
            source = issue.get('source')
            self.assertIsInstance(source, dict)
            self.assertEqual(set(source), {'upload_ref', 'member'})
            self.assertIsInstance(source['upload_ref'], str)
            self.assertTrue(source['upload_ref'].strip())
            self.assertEqual(source['upload_ref'], ref)
            self.assertTrue(source['member'] is None or isinstance(source['member'], str))
            if isinstance(source['member'], str):
                self.assertTrue(source['member'].strip())
            self.assertIsInstance(issue['diagnostic']['diagnostic_ref'], str)
            self.assert_safe_reason(issue['diagnostic']['message'])
        self.assertEqual(self.inference.mock_calls, [], 'Discovery started inference')
        self.assertEqual(self.candidates.mock_calls, [], 'Discovery started retrieval')
        return facts

    def assert_safe_reason(self, reason):
        self.assertIsInstance(reason, str)
        self.assertTrue(reason.strip(), 'A diagnostic reason must explain the blocked operation')
        self.assertTrue(all(not line or line.isprintable() for line in reason.split('\n')),
                        'A diagnostic message may contain newlines, but no other control characters')
        self.assertNotIn(str(self.root), reason, 'A diagnostic reason exposed the private workspace path')
        self.assertNotIn(str(FIXTURES), reason, 'A diagnostic reason exposed the internal fixture path')
        for path in self.files.values():
            self.assertNotIn(path, reason, 'A diagnostic reason exposed an acquired source path')

    def assert_issue_mentions(self, facts, source, *evidence):
        issues = [issue for issue in facts['issues'] if issue['source'] == source]
        self.assertTrue(issues, f'No issue was attributed to {source!r}')
        self.assertTrue(any(all(term.lower() in issue['diagnostic']['message'].lower() for term in evidence)
                            for issue in issues),
                        f'One attributed issue must name {evidence!r}')

    def one(self, facts, kind='spectrum', nucleus='1H'):
        matches = [item for item in facts['representations'] if item['kind'] == kind
                   and (nucleus is None or item['metadata'].get('nucleus') == nucleus)]
        self.assertEqual(len(matches), 1, f'Expected one {nucleus} {kind}, found {len(matches)}')
        return matches[0]
