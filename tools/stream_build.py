"""Stream exactly captured source files and checked wheels to the image builder."""

import argparse
import hashlib
import json
from pathlib import Path
import sys
import tarfile


class HashedReader:
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()

    def read(self, size):
        data = self.stream.read(size)
        self.digest.update(data)
        return data


def identity(manifest):
    return hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def stream(pool, sources, manifest, output):
    entries = [(Path(item['path']), item['destination'], item['sha256'], item['executable'])
               for item in sources]
    entries += [(pool / item['filename'], item['directory'] + '/' + item['filename'], item['sha256'], False)
                for item in manifest]
    with tarfile.open(fileobj=output, mode='w|') as archive:
        for source, destination, checksum, executable in entries:
            with source.open('rb') as contents:
                info = archive.gettarinfo(str(source), arcname=destination)
                if not info.isfile():
                    raise ValueError(f'Cannot export non-regular build input: {source}')
                info.uid = info.gid = info.mtime = 0
                info.uname = info.gname = ''
                info.mode = 0o755 if executable else 0o644
                reader = HashedReader(contents)
                archive.addfile(info, reader)
                if reader.digest.hexdigest() != checksum:
                    raise ValueError(f'Cannot finish build stream: captured input changed: {source}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('identity', 'stream'))
    parser.add_argument('--pool', type=Path)
    parser.add_argument('--sources', type=Path)
    parser.add_argument('--manifest', type=Path, required=True)
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text())
    if args.action == 'identity':
        print(identity(manifest))
    else:
        stream(args.pool, json.loads(args.sources.read_text()), manifest, sys.stdout.buffer)
