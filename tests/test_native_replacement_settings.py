from __future__ import annotations

import hashlib
import zipfile

import pytest

from . import native_replacement_bootstrap as bootstrap


@pytest.mark.parametrize("add_help, expected_help", [(True, {"-h", "--help"}), (False, set())])
def test_published_cli_settings_include_positional_choices_and_automatic_help(
    tmp_path, monkeypatch, add_help, expected_help
):
    wheel = tmp_path / "cli.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(
            "netcoredbg_mcp/__main__.py",
            "import argparse, os\n"
            f"parser = argparse.ArgumentParser(add_help={add_help!r})\n"
            "parser.add_argument('command', nargs='?', choices=['setup'])\n"
            "parser.add_argument('--setup', action='store_true')\n"
            "os.environ.get('LOG_LEVEL')\n",
        )
    monkeypatch.setattr(bootstrap, "DIGEST", hashlib.sha256(wheel.read_bytes()).hexdigest())
    rows = bootstrap.release_settings(wheel)["cli"]
    assert {row["name"] for row in rows} == {"setup", "--setup"} | expected_help
    assert next(row["source"] for row in rows if row["name"] == "setup").endswith(":3")
