"""Untrusted source locators cannot escape Job membership or archive identity."""

from provider_core.model_feedback import ModelFeedbackBudgetExceeded
from nmr_diagnostics import render
from secs_inference.provider.input_observation import REJECTION_CODEC
import errno
from stat import S_IFIFO, S_IFLNK
from unittest.mock import patch
import warnings
from zipfile import ZipFile, ZipInfo

from input.helpers import FIXTURES, WorkerCase


class SourceBoundaryTests(WorkerCase):
    def rejected(self, response, *terms):
        self.assertEqual(response['outcome'], 'input_rejected')
        self.assertNotIn('facts', response, 'Source admission failed before an inventory existed')
        self.assert_safe_reason(response['correction'])
        for term in terms:
            self.assertIn(term.lower(), response['correction'].lower())
        self.assertEqual(self.inference.mock_calls, [])
        self.assertEqual(self.candidates.mock_calls, [])

    def test_foreign_and_path_like_upload_references_are_rejected(self):
        self.upload('proton.jdx')
        for ref in ('upload:other-job', str(FIXTURES / 'proton.jdx'), '../../etc/passwd'):
            with self.subTest(source=ref):
                response = self.worker_request('inspect', source={'upload_ref': ref, 'member': None})
                self.assertEqual(response['outcome'], 'input_rejected')
                rejection = REJECTION_CODEC.decode(response['rejection'].encode('utf-8'))
                self.assertEqual(rejection.source.upload_ref, ref)
                self.assertIn('not present', render(rejection.diagnostic))
                self.assertEqual(self.inference.mock_calls, [])
                self.assertEqual(self.candidates.mock_calls, [])

    def test_duplicate_member_names_cannot_select_the_first_entry(self):
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', UserWarning)
            self.archive([('same.jdx', (FIXTURES / 'proton.jdx').read_bytes()),
                          ('same.jdx', (FIXTURES / 'carbon.jdx').read_bytes())])
        response = self.request('inspect', source={'upload_ref': 'upload:sample', 'member': 'same.jdx'})
        self.rejected(response, 'same.jdx', 'matching_member_count=2')

    def test_nonregular_archive_members_are_rejected(self):
        for mode in (S_IFLNK, S_IFIFO):
            with self.subTest(mode=mode):
                path = self.root / 'special.zip'
                member = ZipInfo('spectrum.jdx')
                member.create_system = 3
                member.external_attr = (mode | 0o600) << 16
                with ZipFile(path, 'w') as archive:
                    archive.writestr(member, b'/etc/passwd')
                self.files['upload:sample'] = str(path)
                response = self.request('inspect', source={'upload_ref': 'upload:sample', 'member': 'spectrum.jdx'})
                self.rejected(response, 'regular file')

    def test_storage_fault_is_not_reported_as_bad_scientific_input(self):
        self.upload('proton.jdx')
        failure = OSError(errno.EIO, 'simulated storage failure')
        with patch('nmr_input.access.SourceAccess.open', side_effect=failure):
            with self.assertRaises(OSError) as caught:
                self.request('inspect', source={'upload_ref': 'upload:sample', 'member': None})
        self.assertIs(caught.exception, failure)
        self.assertEqual(self.inference.mock_calls, [])

    def test_lost_bruker_parser_files_stay_operational_through_the_worker(self):
        from nmr_input.bruker import read_bruker_pdata

        for operation in ('inspect', 'prepare'):
            for missing_file in ('1r', 'procs'):
                with self.subTest(operation=operation, missing_file=missing_file):
                    self.archive([
                        ('experiment/1r', (FIXTURES / 'bruker-1r.bin').read_bytes()),
                        ('experiment/procs', (FIXTURES / 'bruker-procs.txt').read_bytes()),
                    ])
                    selected = self.one(self.discover())
                    selection = {
                        'representation_id': selected['id'], 'formula': 'C2H6O',
                        'formula_evidence': {'kind': 'job_specification', 'quote': 'C2H6O'},
                        'processing': 'as_stored', 'explanation': 'Use the selected proton spectrum.',
                    }

                    def remove_parser_file(directory, **options):
                        (directory / missing_file).unlink()
                        return read_bruker_pdata(directory, **options)

                    # Formula evidence is independent of this parser I/O proof;
                    # avoid importing its unrelated resident-model dependencies.
                    with (patch('nmr_input.formats.read_bruker_pdata', side_effect=remove_parser_file),
                          patch.object(self.worker.input_adapter, '_verify_formula_evidence', return_value='C2H6O')):
                        with self.assertRaises(FileNotFoundError) as caught:
                            if operation == 'inspect':
                                self.worker_request('inspect', source={'upload_ref': 'upload:sample', 'member': None})
                            else:
                                self.worker_request('prepare', selection=selection)
                    self.assertEqual(caught.exception.errno, errno.ENOENT)
                    self.assertEqual(self.inference.mock_calls, [])
                    self.assertEqual(self.candidates.mock_calls, [])

    def test_archive_limit_does_not_claim_no_matching_spectrum_exists(self):
        self.archive([(f'note-{i}.txt', b'') for i in range(4097)])
        with patch('nmr_input.access.ZipFile',
                   side_effect=AssertionError('central directory was loaded')):
            response = self.request('inspect', source={'upload_ref': 'upload:sample', 'member': None})
        self.rejected(response, '4096', 'limit')
        self.assertNotIn('no matching', response['correction'].lower())

    def test_many_valid_representations_fail_with_a_bounded_inventory_message(self):
        peak_table = (b'##TITLE=peak table\n##JCAMPDX=5.00\n##DATATYPE=NMR PEAK TABLE\n'
                      b'##.OBSERVE NUCLEUS=^1H\n##NPOINTS=1\n##PEAK TABLE=(XY..XY)\n1,1\n##END=\n')
        self.upload('many.jdx', contents=peak_table * 2048)
        with self.assertRaises(ModelFeedbackBudgetExceeded) as caught:
            self.request('inspect', source={'upload_ref': 'upload:sample', 'member': None})
        self.assertEqual(caught.exception.maximum_bytes, 256 * 1024)
        self.assertGreater(caught.exception.encoded_bytes, caught.exception.maximum_bytes)
