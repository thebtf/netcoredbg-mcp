"""Build-time only: stage the pinned Intel .NET 8 debugger next to the apphost."""

import argparse
import hashlib
import json
import os
import shutil
import stat
import tarfile
import tempfile
import zipfile
from pathlib import Path
from urllib.request import urlopen

MANIFEST = Path(__file__).resolve().parents[2] / 'host/NetCoreDbg.Mcp.Stateless/IntelNet8Debugger.json'
SHIM = 'libdbgshim.dylib'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def copy_verified(source, output, pin):
    size = pin['size']
    algorithm = 'sha512' if 'sha512' in pin else 'sha256'
    digest = hashlib.new(algorithm)
    with output.open('xb') as destination:
        while data := source.read(min(size + 1, 256 * 1024)):
            size -= len(data)
            require(size >= 0, f'{output.name} exceeds its pinned size')
            digest.update(data)
            destination.write(data)
    require(size == 0 and digest.hexdigest() == pin[algorithm], f'{output.name} does not match the publisher pin')
    if 'mode' in pin:
        output.chmod(pin['mode'])


def acquire(name, stage, pin, inputs):
    target = stage / name
    stream = (inputs / name).open('rb') if inputs is not None else urlopen(pin['url'], timeout=25)
    with stream:
        copy_verified(stream, target, pin)
    return target


def extract_stock(archive, directory, expected):
    with tarfile.open(archive, 'r:gz') as source:
        remaining = set(expected)
        seen_root = False
        for member in source:
            if not seen_root and member.name == 'netcoredbg' and member.isdir():
                seen_root = True
                continue
            name = member.name.removeprefix('netcoredbg/')
            require(seen_root and name in remaining and member.name == f'netcoredbg/{name}' and member.isfile(),
                    f'unexpected debugger archive member: {member.name}')
            require(member.size == expected[name]['size'] and member.mode == expected[name]['mode'],
                    f'unexpected debugger archive metadata: {name}')
            data = source.extractfile(member)
            if data is None:
                raise ValueError(f'no debugger archive data for {name}')
            with data:
                copy_verified(data, directory / name, expected[name])
            remaining.remove(name)
        require(seen_root and not remaining, 'incomplete debugger archive')


def verify_layout(directory, files):
    require(not directory.is_symlink() and directory.is_dir() and set(p.name for p in directory.iterdir()) == set(files),
            'refusing to overwrite an incomplete or occupied Intel debugger destination')
    for name, pin in files.items():
        path = directory / name
        metadata = path.lstat()
        require(stat.S_ISREG(metadata.st_mode) and metadata.st_size == pin['size'], f'wrong published file: {name}')
        require(os.name == 'nt' or stat.S_IMODE(metadata.st_mode) == pin['mode'], f'wrong published mode: {name}')
        with path.open('rb') as stream:
            require(hashlib.file_digest(stream, 'sha256').hexdigest() == pin['sha256'], f'wrong published bytes: {name}')


def prepare(output, inputs=None):
    pins = json.loads(MANIFEST.read_bytes())
    destination = output / pins['directory']
    stock = pins['stockFiles']
    shim = pins['shimPackage']
    notices = pins['notices']
    expected = {**stock, SHIM: shim['file'], **notices}
    if destination.exists() or destination.is_symlink():
        verify_layout(destination, expected)
        return destination
    with tempfile.TemporaryDirectory(prefix='.intel-net8-build-', dir=output) as temp:
        temp = Path(temp)
        stage = temp / 'adapter'
        stage.mkdir()
        extract_stock(acquire('stock.tar.gz', temp, pins['archive'], inputs), stage, stock)
        nupkg = acquire('shim.nupkg', temp, shim, inputs)
        with zipfile.ZipFile(nupkg) as source:
            member, = [entry for entry in source.infolist() if entry.filename == shim['member']]
            require(member.file_size == shim['file']['size'], 'unexpected Microsoft shim member size')
            with source.open(member) as data:
                copy_verified(data, temp / SHIM, shim['file'])
        (temp / SHIM).replace(stage / SHIM)
        for name, pin in notices.items():
            acquire(name, stage, pin, inputs)
        verify_layout(stage, expected)
        shutil.copytree(stage, destination)
    return destination


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('publish_directory', type=Path)
    parser.add_argument('--inputs', type=Path, help='read pinned build inputs from an offline directory')
    args = parser.parse_args()
    print(prepare(args.publish_directory, args.inputs))
