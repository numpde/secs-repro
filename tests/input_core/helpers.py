"""Arrange source bytes for direct input-package tests."""

from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from nmr_input.access import SourceAccess
from nmr_input.refs import SourceRef
from nmr_input.session import InputSession

FIXTURES = Path('/fixtures/input')
CONTEXT = 'inspection:one'


class InputCase(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.snapshots = {}
        self.session = InputSession()

    def upload(self, name):
        self.snapshots['upload:sample'] = (FIXTURES / name).read_bytes()

    def archive(self, members):
        contents = BytesIO()
        with ZipFile(contents, 'w') as archive:
            for name, data in members:
                archive.writestr(name, data)
        self.snapshots['upload:sample'] = contents.getvalue()

    def access(self):
        return SourceAccess(self.snapshots, self.root)

    def discover(self, *, member=None, context=CONTEXT):
        return self.session.discover(self.access(), context, SourceRef('upload:sample', member))

    def decode(self, item, *, processing='as_stored'):
        return self.session.resolve(self.access(), CONTEXT, item['id']).decode(self.root, processing=processing)

    def assert_issue_mentions(self, facts, source, *terms):
        self.assertTrue(any(issue['source'] == source and
                            all(term in issue['reason'] for term in terms)
                            for issue in facts['issues']), facts['issues'])
