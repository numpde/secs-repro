"""The actual offline SDK worker owns namespace, status and input retirement."""

import json
import os
from pathlib import Path
import subprocess
import unittest

from make.bootstrap.acquisition.tools.work import retained_run, write_record

ROOT = Path(__file__).resolve().parents[2]


class AcquisitionOfflineTests(unittest.TestCase):
    def test_offline_worker_preserves_streams_status_and_retirement_proof(self):
        image = os.environ['DEPLOYMENT_TEST_IMAGE']
        revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
        request = {'profile': 'acquisition-offline', 'engine': os.environ['SECS_DOCKER_ENDPOINT'],
                   'revision': revision, 'dependencies': []}
        worker = r'''
import json, os, socket, sys
from pathlib import Path
Path('/evidence/observed.json').write_text(json.dumps({'interfaces': [name for _, name in socket.if_nameindex()], 'uid': os.getuid(), 'gid': os.getgid()}))
print('offline worker stdout')
print('offline worker stderr', file=sys.stderr)
sys.exit(int(sys.argv[1]))
'''
        launcher = r'''set -euo pipefail
source tools/retain_uncertain_stage.sh
source tools/acquisition.sh
stage=$2/input
trap 'retain_uncertain_stage "$stage"' EXIT
begin_retained_engine "$2/results"
grants=(--read-only --cap-drop ALL --security-opt no-new-privileges:true
    --pids-limit 32 --cpus 1 --memory 256m --memory-swap 256m
    --mount "type=bind,src=$stage,dst=/evidence" --entrypoint python3)
application=(-I -B -c "$3" "$4")
if secs_acquire offline "$1" grants application; then status=0; else status=$?; fi
printf '%s\n' "$status" > "$2/results/native-status"
if [[ -f $stage/observed.json ]]; then
    stat -c '%u:%g' "$stage/observed.json" > "$2/results/host-owner"
    cp "$stage/observed.json" "$2/results/observed.json"
fi
if [[ -f $SECS_RETIREMENT_RECEIPT ]]; then cp "$SECS_RETIREMENT_RECEIPT" "$2/results/retired"; fi
exit "$status"
'''
        with retained_run(ROOT, 'qualification', request, 'test.json') as run:
            (run / 'inputs/launcher.sh').write_text(launcher)
            observations = []
            for status in (0, 23):
                with self.subTest(status=status):
                    evidence = run / 'inputs' / f'case-{status}'
                    (evidence / 'input').mkdir(parents=True, mode=0o700)
                    (evidence / 'results').mkdir(mode=0o700)
                    environment = os.environ.copy()
                    for name in ('SECS_NETWORK_INTERFACE_INPUT', 'SECS_NETWORK_INTERFACE_ORIGIN', 'NETWORK_INTERFACE'):
                        environment.pop(name, None)
                    process = subprocess.Popen(['bash', '-c', launcher, 'bash', image, str(evidence), worker, str(status)],
                                               cwd=ROOT, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    try:
                        stdout, stderr = process.communicate(timeout=60)
                    except subprocess.TimeoutExpired:
                        process.terminate()
                        try:
                            stdout, stderr = process.communicate(timeout=20)
                        except subprocess.TimeoutExpired:
                            self.fail(f'Offline acquisition launcher {process.pid} did not retire after TERM; preserve {run}')
                        self.fail(f'Offline acquisition timed out; launcher exited {process.returncode} after TERM: {stderr}')
                    for channel, contents in (('stdout', stdout), ('stderr', stderr)):
                        path = run / 'logs' / f'case-{status}.{channel}.log'
                        path.write_text(contents)
                        path.chmod(0o600)
                    self.assertEqual(process.returncode, status, stderr)
                    self.assertEqual(stdout, 'offline worker stdout\n')
                    self.assertIn('offline worker stderr', stderr)
                    observed = json.loads((evidence / 'results/observed.json').read_text())
                    self.assertEqual(observed['interfaces'], ['lo'])
                    self.assertEqual((evidence / 'results/host-owner').read_text().strip(), f'{os.getuid()}:{os.getgid()}')
                    self.assertEqual((evidence / 'results/retired').read_text(), 'retired\n')
                    self.assertFalse((evidence / 'input').exists())
                    observations.append({'status': status, 'interfaces': observed['interfaces'], 'retired': True})
            write_record(run / 'test.json', {'image': image, 'cases': observations})
