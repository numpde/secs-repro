"""SECS consumes the selected private numeric spectrum once before scientific search."""

from hashlib import sha256
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

import numpy as np

from nmr_diagnostics import Sensitivity, render
from nmr_input.errors import SpectrumReadError
from nmr_input.refs import SourceRef
from nmr_input.source import SourceSpectrum
from provider_core.upload_file import UploadFileSet, VerifiedUploadFile
from secs_inference.provider.input_operations import SelectedRepresentation
from secs_inference.provider.outcomes import require_execution_report
from secs_inference.provider.worker_model import (
    InspectInput, PrepareInput, SecsContribution, SecsJobAnalysis, ScientificWorkerConfig,
)
from secs_inference.spectra.secs import prepare_secs_spectrum


JCAMP = Path('/fixtures/jcamp/4-chlorobenzylamine/4-chlorobenzylamine.jdx')
ATTEMPT = 'execution_attempt:sha256:' + '1' * 64


class SelectedSpectrumTests(unittest.TestCase):
    def setUp(self):
        from secs.elucidation import StaticCandidateSource
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.source = self.root / 'source.jdx'
        shutil.copyfile(JCAMP, self.source)
        contents = self.source.read_bytes()
        receipt = VerifiedUploadFile('job:fixture', 'upload:chosen', len(contents),
                                     'sha256:' + sha256(contents).hexdigest(), self.source.name)
        self.files = UploadFileSet('job:fixture', str(self.root), (receipt,), 128 * 1024 * 1024, 256 * 1024 * 1024)
        self.science = SecsContribution(ScientificWorkerConfig('/unused/checkpoint', '/unused/molformer.lock.toml', device='cpu',
            neighbours=8, initial_population_size=2))
        self.science.inference = Mock(embed_spectrum=Mock(return_value=np.array([1., 0.], dtype=np.float32)))
        self.science.candidates = Mock(wraps=StaticCandidateSource([]))
        self.analysis = SecsJobAnalysis(contribution=self.science)
        self.analysis.initialize()
        self.addCleanup(self.analysis.close)
        inventory = self.science.inspect_input(analysis=self.analysis,
            request=InspectInput(self.files, ATTEMPT, SourceRef('upload:chosen'))).value
        spectrum, = [item for item in inventory.representations if item.kind == 'spectrum']
        self.selection = SelectedRepresentation(spectrum.id, 'C7H8ClN',
            {'kind': 'job_specification', 'quote': 'C7H8ClN'}, 'as_stored', 'Use the selected proton spectrum.')

    def prepare(self):
        response = self.science.prepare_input(analysis=self.analysis,
            request=PrepareInput(self.files, ATTEMPT, self.selection))
        self.assertIsNone(response.rejection)

    def execute(self):
        response = self.science.execute_prepared(analysis=self.analysis)
        require_execution_report(response)
        return response

    def test_prepared_input_survives_source_deletion_and_is_consumed_once(self):
        self.prepare()
        expected = self.analysis.prepared.values.copy()
        self.assertFalse(self.analysis.prepared.values.flags.writeable)
        self.science.inference.embed_spectrum.assert_not_called()
        self.source.unlink()
        self.selection.formula_evidence['quote'] = 'C30H62'
        response = self.execute()
        self.assertEqual(response['outcome'], 'no_starting_candidates')
        self.assertEqual(self.science.candidates.propose.call_args.args[1], 'C7H8ClN')
        np.testing.assert_array_equal(self.science.inference.embed_spectrum.call_args.args[0], expected)
        self.assertIsNone(self.analysis.prepared)
        with self.assertRaisesRegex(RuntimeError, 'no unconsumed prepared spectrum'):
            self.execute()
        self.science.inference.embed_spectrum.assert_called_once()

    def test_failed_search_consumes_preparation_without_a_second_execution(self):
        failure = ValueError('private retrieval detail')
        self.science.candidates = Mock(propose=Mock(side_effect=failure))
        self.prepare()
        with self.assertRaises(ValueError) as caught:
            self.execute()
        self.assertIs(caught.exception, failure)
        self.assertIsNone(self.analysis.prepared)
        with self.assertRaisesRegex(RuntimeError, 'no unconsumed prepared spectrum'):
            self.execute()
        self.science.inference.embed_spectrum.assert_called_once()
        self.science.candidates.propose.assert_called_once()

    def test_empty_or_nonfinite_optimizer_output_stays_a_scientific_fault(self):
        from secs.elucidation import OptimizerResult, StaticCandidateSource
        self.science.candidates = StaticCandidateSource(['NCc1ccc(Cl)cc1'])
        for population, reason in (([], 'empty population'), ([('CCO', float('nan'))], 'nonfinite'),
                                   ([('CCO', float('inf'))], 'nonfinite'),
                                   ([('CCO', float('-inf'))], 'nonfinite')):
            with self.subTest(reason=reason):
                self.prepare()
                with patch('secs.elucidation.GraphGAOptimizer.run', return_value=OptimizerResult(population=population)):
                    with self.assertRaisesRegex(RuntimeError, reason):
                        self.execute()

    def test_retrieval_counts_distinguish_empty_index_formula_rejection_and_population_limit(self):
        import faiss
        from secs.elucidation import FaissCandidateSource, OptimizerResult
        for formulas, outcome, matches, starting in (
            ([], 'no_starting_candidates', 0, 0),
            (['C30H62'], 'no_starting_candidates', 0, 0),
            (['C7H8ClN'] * 3, 'analysed', 3, 2),
        ):
            with self.subTest(formulas=formulas):
                index = faiss.IndexFlatIP(2)
                index.add(np.array([[1., 0.]] * len(formulas), dtype=np.float32).reshape(-1, 2))
                self.science.candidates = FaissCandidateSource(index,
                    ['NCc1ccc(Cl)cc1'] * len(formulas), formulas, n_neighbours=8)
                self.prepare()
                optimized = OptimizerResult(population=[('NCc1ccc(Cl)cc1', 1.0)], generations=1, n_evaluated=2)
                with patch('secs.elucidation.GraphGAOptimizer.run', return_value=optimized) as refine:
                    response = self.execute()
                self.assertEqual(response['outcome'], outcome)
                self.assertEqual(response['analysis']['retrieval'], {
                    'index_size': len(formulas), 'neighbours_returned': len(formulas),
                    'formula_matches': matches, 'starting_candidates': starting,
                })
                if starting:
                    refine.assert_called_once()
                    self.assertEqual(len(refine.call_args.args[0]), starting)
                else:
                    refine.assert_not_called()
                    self.assertIn('Graph GA was not run', response['analysis']['search']['explanation'])

    def test_exact_archive_member_prepares_its_issued_bruker_pair(self):
        source = self.root / 'bruker.zip'
        parameters = Path('/fixtures/bruker/F3697/1/pdata/1')
        with ZipFile(source, 'w') as archive:
            for name in ('1r', 'procs'):
                archive.write(parameters / name, 'chosen/pdata/7/' + name)
        data = source.read_bytes()
        files = UploadFileSet('job:fixture', str(self.root), (VerifiedUploadFile(
            'job:fixture', 'upload:chosen', len(data), 'sha256:' + sha256(data).hexdigest(), source.name),),
            128 * 1024 * 1024, 256 * 1024 * 1024)
        selected_source = SourceRef('upload:chosen', 'chosen/pdata/7/1r')
        inventory = self.science.inspect_input(analysis=self.analysis,
            request=InspectInput(files, ATTEMPT, selected_source)).value
        representation, = [item for item in inventory.representations if item.kind == 'spectrum']
        expected = (selected_source, SourceRef('upload:chosen', 'chosen/pdata/7/procs'))
        self.assertEqual(set(representation.sources), set(expected))
        selected = SelectedRepresentation(representation.id, 'C2H6O',
            {'kind': 'job_specification', 'quote': 'C2H6O'}, 'as_stored', 'Use the exact stored Bruker pair.')
        response = self.science.prepare_input(analysis=self.analysis, request=PrepareInput(files, ATTEMPT, selected))
        self.assertIsNone(response.rejection)
        self.assertEqual(set(self.analysis.prepared.sources), set(expected))
        self.assertEqual(self.analysis.prepared.values.shape, (10000,))
        self.assertEqual(self.analysis.prepared.values.dtype, np.dtype('float32'))
        self.assertTrue(np.isfinite(self.analysis.prepared.values).all())

    def test_unusable_spectrum_feedback_names_the_required_variation_window(self):
        with self.assertRaises(SpectrumReadError) as rejected:
            prepare_secs_spectrum(SourceSpectrum(np.array([-2., 10.]), np.zeros(2)))
        self.assertRegex(render(rejected.exception, allowed=frozenset({Sensitivity.PUBLIC})),
                         'from -2 to 10 ppm.*variation')

    def test_preparation_bug_stays_operational(self):
        failure = ValueError('program fault')
        with patch('secs_inference.provider.input_adapter.prepare_secs_spectrum', side_effect=failure):
            with self.assertRaises(ValueError) as caught:
                self.prepare()
        self.assertIs(caught.exception, failure)
        self.assertIsNone(self.analysis.prepared)
