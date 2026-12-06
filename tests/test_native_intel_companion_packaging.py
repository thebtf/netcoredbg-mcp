"""Exercise the Intel build publisher with tiny pinned inputs and private destinations."""

import hashlib
import importlib.util
import io
import json
import os
import tarfile
import zipfile
from pathlib import Path

import pytest

BUILDER = Path(__file__).resolve().parents[1] / 'tools/native-bundle/prepare_intel_net8_debugger.py'
SPEC = importlib.util.spec_from_file_location('prepare_intel_net8_debugger', BUILDER)
assert SPEC is not None and SPEC.loader is not None
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)

STOCK = {'netcoredbg': b'stock debugger', 'libdbgshim.dylib': b'stock shim'}
MODES = {'netcoredbg': 0o755, 'libdbgshim.dylib': 0o644}
SHIM = b'official companion shim'
NOTICE = b'test upstream license'
MEMBER = 'runtimes/osx-x64/native/libdbgshim.dylib'


def pin(data, mode=0o644):
    return {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(), 'mode': mode}


def build_stock(path, *, duplicate=False):
    with tarfile.open(path, 'w:gz') as archive:
        folder = tarfile.TarInfo('netcoredbg')
        folder.type = tarfile.DIRTYPE
        archive.addfile(folder)
        files = list(STOCK.items())
        if duplicate:
            files.append(('netcoredbg', STOCK['netcoredbg']))
        for name, content in files:
            file = tarfile.TarInfo(f'netcoredbg/{name}')
            file.mode, file.size = MODES[name], len(content)
            archive.addfile(file, io.BytesIO(content))


def write_pin(path, data):
    path.write_text(json.dumps(data), encoding='utf-8')


@pytest.fixture
def trial(tmp_path, monkeypatch):
    inputs = tmp_path / 'inputs'
    inputs.mkdir()
    output = tmp_path / 'publish'
    output.mkdir()
    build_stock(inputs / 'stock.tar.gz')
    with zipfile.ZipFile(inputs / 'shim.nupkg', 'w') as archive:
        archive.writestr(MEMBER, SHIM)
    (inputs / 'LICENSE.txt').write_bytes(NOTICE)
    package = (inputs / 'shim.nupkg').read_bytes()
    manifest = {
        'directory': 'intel-companion', 'archive': pin((inputs / 'stock.tar.gz').read_bytes()),
        'stockFiles': {name: pin(data, MODES[name]) for name, data in STOCK.items()},
        'shimPackage': {'size': len(package), 'sha512': hashlib.sha512(package).hexdigest(),
                        'member': MEMBER, 'file': pin(SHIM)},
        'notices': {'LICENSE.txt': pin(NOTICE)},
    }
    manifest_file = tmp_path / 'manifest.json'
    write_pin(manifest_file, manifest)
    monkeypatch.setattr(builder, 'MANIFEST', manifest_file)
    return inputs, output, manifest_file, manifest


def test_prepare_keeps_stock_adapter_unchanged_and_reuses_verified_output_offline(trial):
    inputs, output, _, manifest = trial
    original = (inputs / 'stock.tar.gz').read_bytes()
    installed = builder.prepare(output, inputs)
    assert installed == output / manifest['directory']
    assert {file.name: file.read_bytes() for file in installed.iterdir()} == {
        'netcoredbg': STOCK['netcoredbg'], 'libdbgshim.dylib': SHIM, 'LICENSE.txt': NOTICE,
    }
    if os.name != 'nt':
        assert (installed / 'netcoredbg').stat().st_mode & 0o777 == 0o755
        assert (installed / 'libdbgshim.dylib').stat().st_mode & 0o777 == 0o644
    assert (inputs / 'stock.tar.gz').read_bytes() == original
    assert builder.prepare(output, output / 'no-cached-inputs') == installed
    assert list(output.iterdir()) == [installed]


def test_prepare_refuses_duplicate_members_even_with_the_expected_archive_digest(trial):
    inputs, output, manifest_file, manifest = trial
    archive = inputs / 'stock.tar.gz'
    build_stock(archive, duplicate=True)
    manifest['archive'] = pin(archive.read_bytes())
    write_pin(manifest_file, manifest)
    with pytest.raises(ValueError, match='unexpected debugger archive member'):
        builder.prepare(output, inputs)
    assert not list(output.iterdir())


@pytest.mark.parametrize('which', ['shim.nupkg', 'stock.tar.gz'])
def test_wrong_publisher_bytes_leave_no_partial_install(trial, which):
    inputs, output, _, _ = trial
    with (inputs / which).open('r+b') as source:
        first = source.read(1)
        source.seek(0)
        source.write(bytes([first[0] ^ 1]))
    with pytest.raises(ValueError, match='does not match the publisher pin'):
        builder.prepare(output, inputs)
    assert not list(output.iterdir())


def test_wrong_shim_member_is_not_admitted_by_the_package_digest_alone(trial):
    inputs, output, manifest_file, manifest = trial
    with zipfile.ZipFile(inputs / 'shim.nupkg', 'w') as archive:
        archive.writestr(MEMBER, SHIM.swapcase())
    package = (inputs / 'shim.nupkg').read_bytes()
    manifest['shimPackage'].update(size=len(package), sha512=hashlib.sha512(package).hexdigest())
    write_pin(manifest_file, manifest)
    with pytest.raises(ValueError, match=r'libdbgshim\.dylib does not match the publisher pin'):
        builder.prepare(output, inputs)
    assert not list(output.iterdir())


@pytest.mark.parametrize('incomplete', [True, False])
def test_occupied_or_changed_destination_is_never_replaced(trial, incomplete):
    inputs, output, _, manifest = trial
    occupied = output / manifest['directory']
    if incomplete:
        occupied.mkdir()
        (occupied / 'owner-file').write_bytes(b'preserve this')
    else:
        builder.prepare(output, inputs)
        (occupied / 'netcoredbg').write_bytes(STOCK['netcoredbg'].swapcase())
    before = {item.name: item.read_bytes() for item in occupied.iterdir()}
    with pytest.raises(ValueError, match='occupied Intel debugger destination|wrong published bytes'):
        builder.prepare(output, inputs)
    assert {item.name: item.read_bytes() for item in occupied.iterdir()} == before
    assert list(output.iterdir()) == [occupied]
