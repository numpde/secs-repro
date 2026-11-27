"""Use discovered scientific data independently of the SECS model policy."""

import json
import sys

import numpy as np

from input_core.helpers import CONTEXT, InputCase
from nmr_input.errors import InputReadError


class InputSessionTests(InputCase):
    def test_jcamp_preserves_source_grid_and_intensity_for_proton_and_carbon(self):
        for name, nucleus in (('proton.jdx', '1H'), ('carbon.jdx', '13C')):
            with self.subTest(name=name):
                self.upload(name)
                item, = self.discover()['representations']
                self.assertEqual(item['metadata']['nucleus'], nucleus)
                decoded = self.decode(item)
                np.testing.assert_array_equal(decoded.spectrum.ppm, np.linspace(10, -2, 257))
                self.assertEqual(decoded.spectrum.intensities.shape, (257,))
                self.assertGreater(decoded.spectrum.intensities.max(), 1)
                self.assertFalse(decoded.from_fid)
                self.assertFalse(decoded.magnitude)
        self.assertFalse(any(name == 'secs_inference' or name.startswith('secs_inference.')
                             for name in sys.modules))
        self.assertNotIn('torch', sys.modules)

    def test_nmrium_replays_saved_shift_once_without_resampling(self):
        self.upload('stored-shift.nmrium')
        item, = self.discover()['representations']
        document = json.loads(self.snapshots['upload:sample'])
        data = document['data']['spectra'][0]['data']
        def array(values):
            return np.asarray([values[str(i)] for i in range(len(values))]
                              if isinstance(values, dict) else values)
        first = self.decode(item).spectrum
        second = self.decode(item).spectrum
        np.testing.assert_array_equal(first.ppm, array(data['x']) + 1)
        np.testing.assert_array_equal(first.intensities, array(data['re']))
        np.testing.assert_array_equal(second.ppm, first.ppm)

    def test_native_resource_selection_decodes_bytes_and_applies_saved_shift(self):
        self.upload('proton.jdx')
        proton, = self.discover()['representations']
        expected = self.decode(proton).spectrum
        self.upload('resource-embedded.nmrium.zip')
        item = next(item for item in self.discover(member='state.json')['representations']
                    if len(item['sources']) == 2)
        observed = self.decode(item).spectrum
        np.testing.assert_array_equal(observed.ppm, expected.ppm + 1)
        np.testing.assert_array_equal(observed.intensities, expected.intensities)

    def test_fid_requires_processing_and_reports_its_outcome(self):
        for name, magnitude in (('fid.jdx', False), ('fid-magnitude.jdx', True)):
            with self.subTest(name=name):
                self.upload(name)
                item, = self.discover()['representations']
                with self.assertRaisesRegex(InputReadError, 'auto processing'):
                    self.decode(item)
                decoded = self.decode(item, processing='auto')
                self.assertTrue(decoded.from_fid)
                self.assertIs(decoded.magnitude, magnitude)
                self.assertEqual(decoded.spectrum.ppm.shape, decoded.spectrum.intensities.shape)
                self.assertNotEqual(decoded.spectrum.ppm.size, 10000)
                self.assertTrue(np.isfinite(decoded.spectrum.intensities).all())

    def test_selection_is_bound_to_its_context_and_source_bytes(self):
        self.upload('proton.jdx')
        item, = self.discover()['representations']
        self.upload('carbon.jdx')
        with self.assertRaisesRegex(InputReadError, 'source bytes changed'):
            self.decode(item)
        self.upload('proton.jdx')
        self.discover(context='inspection:two')
        with self.assertRaisesRegex(InputReadError, 'not issued'):
            self.session.resolve(self.access(), CONTEXT, item['id'])

    def test_returned_metadata_cannot_change_a_registered_choice(self):
        self.upload('proton.jdx')
        item, = self.discover()['representations']
        item['metadata']['dimension'] = 2
        resolved = self.session.resolve(self.access(), CONTEXT, item['id'])
        self.assertEqual(resolved.representation.metadata['dimension'], 1)
        self.assertEqual(self.decode(item).spectrum.ppm.size, 257)
