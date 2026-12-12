import pytest

from .native_macos_guest_root import copy_system, guest_command, inventory


def test_guest_system_image_has_independent_regular_files(tmp_path):
    source = tmp_path / 'system' / 'dyld'
    source.parent.mkdir()
    source.write_bytes(b'original')
    guest = tmp_path / 'guest'
    guest.mkdir()
    target = copy_system(guest, source)
    assert guest in target.parents and not target.is_symlink() and not target.samefile(source)
    source.write_bytes(b'different')
    assert target.read_bytes() == b'original'


def test_external_client_never_inherits_a_privileged_identity(tmp_path):
    command = guest_command(tmp_path, 501, 20, '/app/server', '--legacy-compat')
    assert command[command.index('-u')+1] == '501'
    assert command[command.index('-g')+1] == '20'
    assert command[command.index('-G')+1] == '20'
    assert command[-3:] == [str(tmp_path), '/app/server', '--legacy-compat']
    for owner in ((0, 20), (501, 0)):
        with pytest.raises(ValueError):
            guest_command(tmp_path, *owner, '/app/server')


@pytest.mark.parametrize('name', ['python3.12', 'PyPy', 'libpython3.dylib', 'python3', 'Python.framework/Python'])
def test_guest_inventory_inspects_locations_outside_search_path(tmp_path, name):
    private = tmp_path / 'unlisted' / name
    private.parent.mkdir(parents=True, exist_ok=True)
    private.write_bytes(b'test')
    with pytest.raises(ValueError, match='interpreter'):
        inventory(tmp_path)


def test_external_link_cannot_hide_an_interpreter(tmp_path):
    private = tmp_path / 'outside'
    private.mkdir()
    (private / 'python3').touch()
    root = tmp_path / 'root'
    root.mkdir()
    try:
        (root / 'visible').symlink_to(private, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f'Directory symlinks not available: {exc}')
    with pytest.raises(ValueError, match='unexpected link'):
        inventory(root)
