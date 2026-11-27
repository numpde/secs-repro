import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from nmr_input.jcamp import read_jcamp_spectrum
from secs_inference.spectra.secs import prepare_secs_spectrum
from frontend_reference import load_frontend_reference


FIXTURES = Path("/fixtures")
JCAMP_SPECTRUM = (
    FIXTURES / "jcamp/4-chlorobenzylamine/4-chlorobenzylamine.jdx"
)
FRONTEND_REFERENCE = FIXTURES / "frontend/4-chlorobenzylamine.json"
NTUPLES_SPECTRUM = FIXTURES / "jcamp/ethylvinylether/1h.jdx"
NTUPLES_FRONTEND_REFERENCE = FIXTURES / "frontend/ethylvinylether.json"


class JcampFrontendReferenceTest(unittest.TestCase):
    def test_stale_frontend_reference_is_rejected_before_comparison(self):
        reference = json.loads(FRONTEND_REFERENCE.read_text())
        for field in ("reference_lock", "reference_build"):
            with self.subTest(field=field), tempfile.NamedTemporaryFile(
                mode="w", suffix=".json", delete=False
            ) as temporary:
                stale = dict(reference)
                stale[field] = f"sha256:{'0' * 64}"
                json.dump(stale, temporary)
                path = Path(temporary.name)
            try:
                with self.assertRaisesRegex(ValueError, "different reference"):
                    load_frontend_reference(path)
            finally:
                path.unlink()


    def test_processed_xydata_matches_frontend_float32_input(self):
        reference = load_frontend_reference(FRONTEND_REFERENCE)
        source = read_jcamp_spectrum(JCAMP_SPECTRUM)
        actual = prepare_secs_spectrum(source)
        expected = np.asarray(reference["intensities"], dtype=np.float32)

        # Independent JavaScript and NumPy resampling may round the final
        # Float32 value in opposite directions, but not by more than one ULP.
        np.testing.assert_array_max_ulp(actual, expected, maxulp=1)

    def test_processed_ntuples_matches_frontend_float32_input(self):
        reference = load_frontend_reference(NTUPLES_FRONTEND_REFERENCE)
        source = read_jcamp_spectrum(NTUPLES_SPECTRUM)
        actual = prepare_secs_spectrum(source)
        expected = np.asarray(reference["intensities"], dtype=np.float32)

        np.testing.assert_array_max_ulp(actual, expected, maxulp=1)
