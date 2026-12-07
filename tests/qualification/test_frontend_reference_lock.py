import json
import tempfile
import unittest
from pathlib import Path

from frontend_reference_lock import (
    PRODUCER_INPUTS,
    load_lock,
    lock_id,
    producer_id,
    preparation_facts,
    verify_oracle,
)


VALID_LOCK = {
    "schema_id": "secs.frontend-reference-lock.v1",
    "repository": "https://example.test/reference",
    "revision": "1" * 40,
    "node_image": f"registry.test/node@sha256:{'2' * 64}",
}


class FrontendReferenceLockTest(unittest.TestCase):
    def test_rejects_missing_unknown_and_malformed_authority(self):
        cases = (
            {
                key: value
                for (key, value) in VALID_LOCK.items()
                if key != "revision"
            },
            {**VALID_LOCK, "copied_source_hashes": {}},
            {**VALID_LOCK, "revision": "main"},
            {**VALID_LOCK, "node_image": "node:latest"},
            {**VALID_LOCK, "repository": "git@example.test:reference"},
            {**VALID_LOCK, "revision": None},
        )

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lock.json"

            for document in cases:
                with self.subTest(document=document):
                    path.write_text(json.dumps(document))

                    with self.assertRaises(ValueError):
                        load_lock(path)

    def test_identity_covers_exact_lock_and_producer_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            for relative_path in PRODUCER_INPUTS["frontend"]:
                path = root / relative_path

                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(VALID_LOCK) if path.name.endswith(".json") else relative_path.as_posix())

            (document, contents) = load_lock(root / PRODUCER_INPUTS["frontend"][0])

            self.assertEqual(document, VALID_LOCK)
            self.assertRegex(lock_id(contents), r"^sha256:[0-9a-f]{64}$")
            original = producer_id(root, "frontend")
            producer = root / "tools/generate_frontend_reference.ts"

            producer.write_text(producer.read_text() + "\n"
                "changed")

            self.assertNotEqual(producer_id(root, "frontend"), original)

    def test_preparation_refuses_a_different_node_environment_before_emitting_facts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            captured_repository = Path(temporary_directory) / "repository"
            preparation_run = Path(temporary_directory) / "preparation"

            (preparation_run / "inputs").mkdir(parents=True)

            for relative_path in {
                producer_input_path
                for producer_inputs in PRODUCER_INPUTS.values()
                for producer_input_path in producer_inputs
            }:
                producer_source = captured_repository / relative_path

                producer_source.parent.mkdir(parents=True, exist_ok=True)

                producer_source.write_text(
                    json.dumps(VALID_LOCK) if relative_path.suffix == ".json" else relative_path.as_posix()
                )

            declaration_path = preparation_run / "inputs/declaration.json"

            declaration = {
                "services": {
                    "frontend-reference": {
                        "build": {
                            "additional_contexts": {"node": "docker-image://different-node"},
                        }
                    }
                }
            }

            declaration_path.write_text(json.dumps(declaration))

            with self.assertRaisesRegex(ValueError, "Node image differs"):
                preparation_facts(captured_repository=captured_repository, preparation_run=preparation_run)

            self.assertFalse((preparation_run / "frontend.json").exists())

            declaration['services']['frontend-reference']['build']['additional_contexts']['node'] = (
                f"docker-image://{VALID_LOCK['node_image']}"
            )

            declaration_path.write_text(json.dumps(declaration))

            preparation_facts(captured_repository=captured_repository, preparation_run=preparation_run)
            prepared_facts = json.loads((preparation_run / "frontend.json").read_text())

            self.assertEqual(producer_id(captured_repository, "frontend"), prepared_facts["reference_build_id"])
            self.assertEqual(producer_id(captured_repository, "input"), prepared_facts["input_reference_build_id"])

    def test_oracle_must_match_both_lock_and_producer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lock = root / "lock.json"

            lock.write_text(json.dumps(VALID_LOCK))
            expected_producer = f"sha256:{'3' * 64}"
            oracle = root / "oracle.json"

            valid = {
                "reference_lock": lock_id(lock.read_bytes()),
                "reference_build": expected_producer,
            }

            verify_oracle(lock, expected_producer, self.write_json(oracle, valid))

            for field in ("reference_lock", "reference_build"):
                with self.subTest(field=field):
                    stale = dict(valid)
                    stale[field] = f"sha256:{'0' * 64}"

                    with self.assertRaisesRegex(ValueError, "different reference"):
                        verify_oracle(lock, expected_producer, self.write_json(oracle, stale))

    @staticmethod
    def write_json(path, document):
        path.write_text(json.dumps(document))

        return path


if __name__ == "__main__":
    unittest.main()
