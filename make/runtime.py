"""Run SECS deployments with the shared Compose lifecycle."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from make.deployment import compose_argv

ROOT = Path(__file__).resolve().parents[1]


class Runtime:
    def __init__(self, host, deployment):
        if not host:
            raise ValueError('Select a local Docker host socket explicitly for runtime operations')

        self.environment = {key: value for (key, value) in os.environ.items() if not key.startswith(('COMPOSE_', 'BUILDX_')) and (key not in ('DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH'))}
        self.docker = ['docker', '--host', host]
        self.deployment = deployment
        self.directory = ROOT / 'deployments' / deployment

        if deployment and (not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', deployment) or not self.directory.is_dir()):
            raise ValueError(f'Cannot select DEPLOYMENT={deployment!r}: choose an existing deployments directory')

    def run(self, command, **kwargs):
        try:
            return subprocess.run(command, cwd=ROOT, env=self.environment, check=True, **kwargs)
        except subprocess.CalledProcessError as error:
            if error.stderr:
                print(error.stderr, file=sys.stderr, end='')

            raise

    def compose(self):
        if not self.deployment:
            raise ValueError('Select DEPLOYMENT explicitly for Compose operations')

        return self.docker + compose_argv(ROOT, self.deployment)

    def config(self):
        return json.loads(self.run(self.compose() + ['config', '--format', 'json'], capture_output=True, text=True).stdout)



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('config', 'status', 'logs'))
    parser.add_argument('--host', required=True)
    parser.add_argument('--deployment', required=True)
    options = parser.parse_args()
    runtime = Runtime(options.host, options.deployment)
    if options.action == 'config':
        print(json.dumps(runtime.config(), indent=2))
    elif options.action == 'status':
        runtime.run(runtime.compose() + ['ps', '--all'])
    elif options.action == 'logs':
        runtime.run(runtime.compose() + ['logs', '--follow', '--tail', '100'])


if __name__ == '__main__':
    main()
