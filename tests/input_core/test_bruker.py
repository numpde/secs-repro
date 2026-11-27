"""Bruker decoding rejects unusable scientific metadata and point counts."""

import unittest
from unittest.mock import patch

import numpy as np

from nmr_input.bruker import read_bruker_pdata


class BrukerReaderTests(unittest.TestCase):
    def test_reader_rejections_explain_required_metadata_and_point_count(self):
        cases = (
            ({"AXNUC": "13C", "PPARMOD": 0}, np.ones(2), ("AXNUC=1H", "PPARMOD=0")),
            ({"AXNUC": "1H", "PPARMOD": 0, "SI": 4}, np.ones(2), ("point count", "SI")),
        )
        for procs, points, evidence in cases:
            with self.subTest(evidence=evidence), patch(
                    "nmr_input.bruker.ng.bruker.read_pdata", return_value=({"procs": procs}, points)):
                with self.assertRaises(ValueError) as caught:
                    read_bruker_pdata("unused", required_nucleus="1H")
            for fact in evidence:
                self.assertIn(fact, str(caught.exception))
