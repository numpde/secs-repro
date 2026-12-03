"""Exercise scientific bodies with real receipts; native tests own SDK lifetime proof."""

from provider_core.diagnostic_reporting import ReportingSettings

from hashlib import sha256
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile, TemporaryDirectory, mkdtemp
import unittest
from unittest.mock import Mock
from zipfile import ZipFile

from nmr_input.errors import InputArgumentsError
from nmr_input.inspection import InspectionIssue
from nmr_input.refs import SourceRef
from provider_core.upload_file import UploadFileSet, VerifiedUploadFile
from provider_core.validation.upstream.nmr.v1.upload_response import UploadMember, UploadSet
from provider_core.model_feedback import feedback_document
from provider_core.conversation import ToolConversation, ToolRejected
from secs_inference.provider.input_observation import inspection_feedback, inspection_rejection, preparation_rejection
from secs_inference.provider.interpreter import _decode_action

from secs_inference.provider.worker_model import (
    InspectInput,
    PrepareInput,
    SecsContribution,
    SecsJobAnalysis,
    ScientificWorkerConfig,
)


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

        self.worker = SecsContribution(
            ScientificWorkerConfig('/unused/checkpoint', '/unused/molformer.lock.toml', device='cpu')
        )

        (self.worker.inference, self.worker.candidates) = (self.inference, self.candidates)
        self.analysis = SecsJobAnalysis(contribution=self.worker)

        self.analysis.initialize()
        self.addCleanup(self.analysis.close)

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
            for (name, contents) in members:
                archive.writestr(name, contents)

        self.files[ref] = str(path)

        return ref

    def file_set(self):
        receipts = []

        for (ref, filename) in self.files.items():
            path = Path(filename)

            if path.parent != self.root:
                with NamedTemporaryFile(dir=self.root, prefix="source-", delete=False) as output:
                    destination = Path(output.name)

                shutil.copyfile(path, destination)
                self.files[ref] = str(path := destination)

            contents = path.read_bytes()

            receipts.append(
                VerifiedUploadFile(
                    "job:fixture",
                    ref,
                    len(contents),
                    "sha256:" + sha256(contents).hexdigest(),
                    path.name
                )
            )

        return UploadFileSet('job:fixture', str(self.root), tuple(receipts), 128 * 1024 * 1024, 256 * 1024 * 1024)

    def membership(self):
        return UploadSet(
            'job:fixture',
            tuple(
                UploadMember(ref, 'fixture', Path(filename).stat().st_size, None)
                for (ref, filename) in self.files.items()
            ),
        )

    def inspect_raw(self, *, source, attempt_ref=ATTEMPT_REF):
        return self.worker.inspect_input(
            analysis=self.analysis,
            request=InspectInput(self.file_set(), attempt_ref, SourceRef(**source))
        ).value

    def inspect_source(self, *, source, attempt_ref=ATTEMPT_REF):
        result = self.inspect_raw(source=source, attempt_ref=attempt_ref)

        if isinstance(result, InspectionIssue):
            return inspection_rejection(
                result,
                source=SourceRef(**source),
                job_ref='job:fixture',
                uploads=self.membership(),
                secrets=(),
                reporting=ReportingSettings(),
            )

        return feedback_document(
            inspection_feedback(
                result,
                source=SourceRef(**source),
                job_ref='job:fixture',
                uploads=self.membership(),
                secrets=(),
                reporting=ReportingSettings(),
            )
        )

    def prepare_selection(self, *, selection, attempt_ref=ATTEMPT_REF):
        try:
            selected = _decode_action('select_representation', selection)
        except InputArgumentsError as error:
            return ToolRejected(error)

        result = self.worker.prepare_input(
            analysis=self.analysis,
            request=PrepareInput(self.file_set(), attempt_ref, selected)
        )

        if result.rejection is not None:
            return preparation_rejection(
                result.rejection,
                job_ref='job:fixture',
                uploads=self.membership(),
                secrets=(),
                reporting=ReportingSettings(),
            )

        return result

    def correction(self, rejection):
        self.assertIsInstance(rejection, ToolRejected)

        return self.model_projection.correction_text(rejection)

    def search(self, *, attempt_ref=ATTEMPT_REF, selection):
        prepared = self.prepare_selection(attempt_ref=attempt_ref, selection=selection)

        if isinstance(prepared, ToolRejected):
            return prepared

        return self.worker.execute_prepared(analysis=self.analysis)

    def discover(self, ref='upload:sample', member=None):
        facts = self.inspect_source(source={'upload_ref': ref, 'member': member})

        self.assertIsInstance(facts, dict)
        self.assertIs(type(facts.get('complete')), bool, 'Discovery must disclose whether its inventory is complete')
        self.assertIsInstance(facts.get('representations'), list)
        self.assertIsInstance(facts.get('issues'), list)

        for issue in facts['issues']:
            source = issue['source']

            self.assertEqual(source['upload_ref'], ref)
            self.assertIsInstance(issue['diagnostic']['diagnostic_ref'], str)
            self.assert_safe_reason(issue['diagnostic']['message'])

        self.assertEqual(self.inference.mock_calls, [], 'Discovery started inference')
        self.assertEqual(self.candidates.mock_calls, [], 'Discovery started retrieval')

        return facts

    def assert_safe_reason(self, reason):
        self.assertIsInstance(reason, str)
        self.assertTrue(reason.strip(), 'A diagnostic reason must explain the blocked operation')

        self.assertTrue(
            all(
                ((not line) or line.isprintable())
                for line in reason.split('\n')
            ),
            'A diagnostic message may contain newlines, but no other control characters',
        )

        self.assertNotIn(str(self.root), reason, 'A diagnostic reason exposed the private workspace path')
        self.assertNotIn(str(FIXTURES), reason, 'A diagnostic reason exposed the internal fixture path')

        for path in self.files.values():
            self.assertNotIn(path, reason, 'A diagnostic reason exposed an acquired source path')

    def assert_issue_mentions(self, facts, source, *evidence):
        issues = [issue for issue in facts['issues'] if issue['source'] == source]

        self.assertTrue(issues, f'No issue was attributed to {source!r}')

        self.assertTrue(
            any(
                all(
                    (term.lower() in issue['diagnostic']['message'].lower())
                    for term in evidence
                )
                for issue in issues
            ),
            f'One attributed issue must name {evidence!r}',
        )

    def one(self, facts, kind='spectrum', nucleus='1H'):
        matches = [
            item
            for item in facts['representations']
            if (item['kind'] == kind) and ((nucleus is None) or (item['metadata'].get('nucleus') == nucleus))
        ]

        self.assertEqual(len(matches), 1, f'Expected one {nucleus} {kind}, found {len(matches)}')

        return matches[0]
