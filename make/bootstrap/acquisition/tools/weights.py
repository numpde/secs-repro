"""Project captured checkpoint declarations into the acquisition worker grant."""

import argparse
import hashlib
from pathlib import Path
from work import read_record, write_record


def prepare(run):
    composition = read_record(run / 'inputs/compose.json')
    bake = read_record(run / 'inputs/bake.json')
    download = composition['services']['download']
    # The declaration owns resources and volume access; acquisition owns networking.
    del download['network_mode']
    del download['depends_on']
    volume = composition['volumes']['checkpoints']['name']
    overlay = run / 'inputs/worker.json'
    write_record(overlay, {'services': {'worker-online': download},
                          'volumes': {'checkpoints': {'external': True, 'name': volume}}})
    write_record(run / 'weights.json', {'volume': volume,
                 'configuration_sha256': hashlib.sha256(overlay.read_bytes()).hexdigest()})
    return bake['target']['provider']['args']['PYTHON_BASE']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', type=Path)
    print(prepare(parser.parse_args().run))


if __name__ == '__main__':
    main()
