"""State and declared resources share the same archive read budget."""

from copy import deepcopy
import json
from unittest.mock import patch
from zipfile import ZipFile

from input_core.helpers import CONTEXT, FIXTURES, InputCase
from nmr_input.session import InputSession
from nmr_input.refs import SourceRef
from nmr_input.errors import InputReadError
from nmr_input.access import SourceAccess


class ResourceBudgetTests(InputCase):
    def test_exact_native_state_and_resources_share_one_expanded_byte_budget(self):
        with ZipFile(FIXTURES / 'resource-embedded.nmrium.zip') as source:
            state = source.read('state.json')
            proton = source.read('data/authored-proton/proton.jdx')
        self.archive([
            ('state.json', state),
            ('data/authored-proton/proton.jdx', proton),
        ])
        access = SourceAccess({'upload:sample': self.snapshots['upload:sample']}, self.root,
                              max_scope_bytes=len(state) + len(proton) - 1)
        with patch.object(access, '_read_member', wraps=access._read_member) as read:
            facts = InputSession(token_key=b'test' * 8).discover(
                access, CONTEXT, SourceRef('upload:sample', 'state.json'))
        self.assertFalse(facts['complete'])
        resource = {'upload_ref': 'upload:sample', 'member': 'data/authored-proton/proton.jdx'}
        self.assert_issue_mentions(facts, resource, 'expanded members', 'inspection limit')
        self.assertFalse(any(resource in item['sources'] for item in facts['representations']))
        self.assertEqual([call.args[2] for call in read.call_args_list],
                         [SourceRef('upload:sample', 'state.json')],
                         'The over-budget companion must be rejected before decompression')


    def test_failed_companion_reads_still_consume_the_expanded_byte_budget(self):
        with ZipFile(FIXTURES / 'resource-embedded.nmrium.zip') as source:
            document = json.loads(source.read('state.json'))
            proton = source.read('data/authored-proton/proton.jdx')
        second = deepcopy(document['data']['spectra'][0])
        second['id'] = 'second-spectrum'
        second['selector']['root'] = 'second-proton'
        document['data']['spectra'].append(second)
        state = json.dumps(document).encode()
        self.archive([
            ('state.json', state),
            ('data/authored-proton/proton.jdx', proton),
            ('data/second-proton/proton.jdx', proton),
        ])
        access = SourceAccess({'upload:sample': self.snapshots['upload:sample']}, self.root,
                              max_scope_bytes=len(state) + 2 * len(proton) - 1)
        actual_read = access._read_member

        def corrupt_companions(archive, info, source, scope_bytes):
            if source.member == 'state.json':
                return actual_read(archive, info, source, scope_bytes)
            raise InputReadError('Cannot read the selected ZIP member: decoding or integrity checking failed')

        with patch.object(access, '_read_member', side_effect=corrupt_companions) as read:
            facts = InputSession(token_key=b'test' * 8).discover(
                access, CONTEXT, SourceRef('upload:sample', 'state.json'))
        second_resource = SourceRef('upload:sample', 'data/second-proton/proton.jdx')
        self.assertFalse(facts['complete'])
        self.assert_issue_mentions(facts, {'upload_ref': second_resource.upload_ref,
                                           'member': second_resource.member},
                                   'expanded members', 'inspection limit')
        self.assertEqual([call.args[2] for call in read.call_args_list], [
            SourceRef('upload:sample', 'state.json'),
            SourceRef('upload:sample', 'data/authored-proton/proton.jdx'),
        ], 'A failed decompression must reserve its declared bytes before the next companion')
