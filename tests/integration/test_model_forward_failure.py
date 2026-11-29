"""Only an actual model forward exception receives the owned failure fact."""

import unittest
from unittest.mock import Mock

import numpy as np
import torch

from secs_inference.model import ModelExecutionFailed, SecsInference
from nmr_diagnostics import Sensitivity, render, snapshot


class ModelForwardFailureTests(unittest.TestCase):
    def test_spectrum_and_smiles_forward_failures_keep_original_cause(self):
        for modality in ("h_nmr", "smiles"):
            with self.subTest(modality=modality):
                original = RuntimeError("private model payload")
                model = Mock()
                model.encode_modality.side_effect = original
                tokenizer = Mock(return_value={"input_ids": torch.tensor([[1]]), "attention_mask": torch.tensor([[1]])})
                inference = SecsInference(model, tokenizer, torch.device("cpu"), torch.float32, 2, 1, 1)
                with self.assertRaises(ModelExecutionFailed) as caught:
                    if modality == "h_nmr":
                        inference.embed_spectrum(np.array([1, 2], dtype=np.float32))
                    else:
                        inference.embed_smiles(["C"])
                self.assertIs(caught.exception.__cause__, original)
                self.assertEqual(caught.exception.modality, modality)
                self.assertEqual(caught.exception.stage, "forward")
                self.assertNotIn("private model payload", str(caught.exception))
                captured = snapshot(caught.exception)
                operator_view = render(captured, allowed=frozenset({Sensitivity.PUBLIC, Sensitivity.OPERATOR}))
                self.assertIn(f"modality='{modality}'", operator_view)
                self.assertIn("stage='forward'", operator_view)
                self.assertNotIn(modality, render(captured))
                self.assertNotIn("private model payload", operator_view)

    def test_preparation_and_result_conversion_are_not_forward_failures(self):
        model = Mock()
        tokenizer = Mock(side_effect=ValueError("tokenizer refused input"))
        inference = SecsInference(model, tokenizer, torch.device("cpu"), torch.float32, 2, 1, 1)
        with self.assertRaises(ValueError):
            inference.embed_spectrum(np.array([0, 0], dtype=np.float32))
        with self.assertRaisesRegex(ValueError, "tokenizer refused"):
            inference.embed_smiles(["C"])
        model.encode_modality.assert_not_called()
        model.encode_modality.return_value = object()
        with self.assertRaises(AttributeError):
            inference.embed_spectrum(np.array([1, 2], dtype=np.float32))

    def test_device_completion_failure_is_distinct_from_forward_failure(self):
        for modality in ("h_nmr", "smiles"):
            with self.subTest(modality=modality):
                original = RuntimeError("private completion detail")
                embedding = Mock()
                if modality == "h_nmr":
                    embedding.squeeze.return_value.float.return_value.cpu.side_effect = original
                else:
                    embedding.float.return_value.cpu.side_effect = original
                model = Mock()
                model.encode_modality.return_value = embedding
                tokenizer = Mock(return_value={"input_ids": torch.tensor([[1]]), "attention_mask": torch.tensor([[1]])})
                inference = SecsInference(model, tokenizer, torch.device("cpu"), torch.float32, 2, 1, 1)
                with self.assertRaises(ModelExecutionFailed) as caught:
                    if modality == "h_nmr":
                        inference.embed_spectrum(np.array([1, 2], dtype=np.float32))
                    else:
                        inference.embed_smiles(["C"])
                self.assertEqual((caught.exception.modality, caught.exception.stage), (modality, "completion"))
                self.assertIs(caught.exception.__cause__, original)


if __name__ == "__main__":
    unittest.main()
