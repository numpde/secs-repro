"""SECS preparation assertions for the reviewed Cheminfo corpus."""

import numpy as np

from input.helpers import WorkerCase
from input_core.cheminfo import COFFEE, CORPUS, DATA, PROCESSED, CheminfoFixtures


class CheminfoCase(CheminfoFixtures, WorkerCase):
    def selection(self, item, *, processing='as_stored', formula='C22H36O7'):
        """Build a selection; the default formula is arbitrary test Job input."""
        return {'representation_id': item['id'], 'formula': formula,
                'formula_evidence': {'kind': 'job_specification', 'quote': formula},
                'processing': processing, 'explanation': 'Use the explicitly selected uploaded data.'}

    def assert_prepared(self, response, item, *, from_fid=False):
        """Check executable input and provenance with empty retrieval, without a numerical reference."""
        self.assertEqual(response['outcome'], 'no_starting_candidates')
        preparation = response['analysis']['preparation']
        self.assertEqual(preparation['representation_id'], item['id'])
        self.assertEqual(preparation['sources'], item['sources'])
        self.assertIs(preparation['from_fid'], from_fid)
        self.assertIs(type(preparation['magnitude']), bool)
        if not from_fid:
            self.assertIs(preparation['magnitude'], False)
        self.inference.embed_spectrum.assert_called_once()
        values = self.inference.embed_spectrum.call_args.args[0]
        self.assertEqual(values.shape, (10000,))
        self.assertEqual(values.dtype, np.float32)
        self.assertTrue(np.isfinite(values).all())
        self.assertAlmostEqual(float(values.min()), 0.)
        self.assertAlmostEqual(float(values.max()), 1.)
        self.assertGreater(np.count_nonzero(values), 1)
        self.candidates.propose.assert_called_once()

    def assert_rejected(self, response, *keywords):
        self.assertEqual(response['outcome'], 'input_rejected')
        self.assert_safe_reason(response['reason'])
        for keyword in keywords:
            self.assertIn(keyword.lower(), response['reason'].lower())
        self.assertEqual(self.inference.mock_calls, [])
        self.assertEqual(self.candidates.mock_calls, [])
