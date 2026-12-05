import asyncio
from zipfile import ZipFile

import pytest

from .native_live_edit_runner import installed_reference_compiler, require_progress

NATIVE_EDITS = "edit 123 1000000000 0 17\nedit 123 1000000000 1 31\nedit 123 1000000000 2 47\n"


def test_live_edit_accepts_both_deltas_from_original_fixture():
    require_progress(NATIVE_EDITS, "edit", (123, 100.0), (17, 31, 47))


@pytest.mark.parametrize(
    ("witness", "rejection"),
    [
        (NATIVE_EDITS.replace("1000000000 2", "1000000001 2"), "different fixture"),
        (NATIVE_EDITS.replace("2 47", "2 31"), "expected delta"),
        (NATIVE_EDITS.replace("123 1000000000 2", "231 1000000000 2"), "different fixture"),
        (NATIVE_EDITS.replace("edit 123 1000000000 2 47\n", ""), "Missing or repeated"),
    ],
)
def test_live_edit_rejects_restarted_or_unchanged_fixture(witness, rejection):
    with pytest.raises(ValueError, match=rejection):
        require_progress(witness, "edit", (123, 100.0), (17, 31, 47))


def test_wheel_compiler_rejects_source_not_from_the_released_archive(tmp_path):
    entry = tmp_path / "env/Scripts/netcoredbg-mcp.exe"
    member = "netcoredbg_mcp/tools/enc_compiler/EncCompiler.csproj"
    compiler = entry.parent.parent / "Lib/site-packages" / member
    compiler.parent.mkdir(parents=True)
    compiler.write_bytes(b"not published")
    wheel = tmp_path / "published.whl"
    with ZipFile(wheel, "x") as archived:
        archived.writestr(member, b"published source")
    with pytest.raises(ValueError, match="differs from the wheel"):
        asyncio.run(
            installed_reference_compiler(entry, wheel, tmp_path / "not-run", {}, tmp_path, tmp_path)
        )
