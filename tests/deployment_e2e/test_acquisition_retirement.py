"""The offline wrapper owns retirement; online work uses shared acquisition."""

import os
from pathlib import Path
import subprocess
from time import monotonic, sleep
import unittest
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[2]
DOCKER = ["docker", "--host", os.environ["SECS_DOCKER_ENDPOINT"]]


class AcquisitionRetirementTests(unittest.TestCase):
    def test_run_preserves_input_output_and_exit_status(self):
        self._check_run_input_output_and_exit_status("", "none")

    def test_online_workers_require_shared_acquisition(self):
        for interface in ("lo", "system"):
            with self.subTest(interface=interface):
                name = "secs-acquisition-refusal-" + uuid4().hex
                environment = os.environ | {"SECS_NETWORK_INTERFACE_INPUT": interface,
                                            "SECS_NETWORK_INTERFACE_ORIGIN": "command line"}
                result = subprocess.run(
                    ["bash", str(ROOT / "tools/docker.sh"), "run", "--rm", "--name", name,
                     "--network", "bridge", "--pull", "never", "--entrypoint", "sh",
                     os.environ["DEPLOYMENT_TEST_IMAGE"], "-c", "exit 79"],
                    cwd=ROOT, env=environment, capture_output=True, timeout=20,
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(result.stderr.strip(), b"Networked workers use the shared acquisition owner.")
                observed = subprocess.run([*DOCKER, "inspect", name], capture_output=True)
                self.assertNotEqual(observed.returncode, 0, "Refused online worker still exists")

    def _check_run_input_output_and_exit_status(self, interface, network):
        image = os.environ["DEPLOYMENT_TEST_IMAGE"]
        environment = os.environ | {"SECS_NETWORK_INTERFACE_INPUT": interface,
                                    "SECS_NETWORK_INTERFACE_ORIGIN": "command line" if interface else "undefined"}
        result = subprocess.run(
            ["bash", str(ROOT / "tools/docker.sh"), "run", "--rm", "-i",
             "--network", network, "--pull", "never", "--entrypoint", "sh", image,
             "-c", "cat; printf failure >&2; exit 7"],
            cwd=ROOT, env=environment, input=b"exact-stream\n", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=20,
        )
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout, b"exact-stream\n")
        self.assertIn(b"failure", result.stderr)

    def test_term_retires_the_running_container(self):
        self._check_term_retires_container("", "none")

    def _check_term_retires_container(self, interface, network):
        image = os.environ["DEPLOYMENT_TEST_IMAGE"]
        name = "secs-acquisition-proof-" + uuid4().hex
        environment = os.environ | {"SECS_NETWORK_INTERFACE_INPUT": interface,
                                    "SECS_NETWORK_INTERFACE_ORIGIN": "command line" if interface else "undefined"}
        process = subprocess.Popen(
            ["bash", str(ROOT / "tools/docker.sh"), "run", "--rm",
             "--name", name, "--network", network, "--pull", "never", "--entrypoint", "sh",
             image, "-c", "sleep 300"],
            cwd=ROOT, env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = monotonic() + 15
            while monotonic() < deadline:
                observed = subprocess.run([*DOCKER, "inspect", "--format", "{{.State.Running}}", name],
                                          capture_output=True, text=True)
                if observed.returncode == 0 and observed.stdout.strip() == "true":
                    break
                if process.poll() is not None:
                    self.fail("Acquisition wrapper exited before its container started")
                sleep(0.1)
            else:
                self.fail("Disposable acquisition container did not start")
            process.terminate()
            try:
                status = process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.fail("Acquisition wrapper did not retire its container after TERM")
            self.assertEqual(status, 143)
            observed = subprocess.run([*DOCKER, "inspect", name], capture_output=True)
            self.assertNotEqual(observed.returncode, 0, "Interrupted acquisition container still exists")
        finally:
            subprocess.run([*DOCKER, "rm", "--force", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
