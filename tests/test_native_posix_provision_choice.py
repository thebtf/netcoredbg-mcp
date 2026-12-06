"""Data-only checks for the provision-choice evidence. No peer or network runs."""

import json
from pathlib import Path

import pytest

from . import native_posix_provision_choice as choice


def snippet(path=None):
    env = {"NETCOREDBG_PATH": str(path)} if path is not None else {}
    return json.dumps({"mcpServers": {"netcoredbg": {"env": env}}}).encode()


@pytest.mark.parametrize("label", ["macos-x64", "macos-arm64"])
def test_mac_latest_route_limitation_requires_observed_wheel_warning(label):
    latest = {"tag_name": "3.2.0-1092", "assets": [{"name": "netcoredbg-osx-arm64.zip"}]}
    log = b"WARNING - No matching asset for platform 'osx-amd64' in release 3.2.0-1092\n"
    assert choice.cold_failure(label, 1, log, latest) == "no-matching-latest-asset"
    assert choice.cold_failure(label, 1, log, None) == "inconclusive"
    assert choice.cold_failure(label, 0, log, latest) == "inconclusive"
    assert choice.cold_failure(label, 1, log.replace(b"1092", b"1062"), latest) == "inconclusive"
    assert choice.cold_failure(label, 1, log, {**latest, "assets": [{"name": "netcoredbg-osx-amd64.tar.gz"}]}) == "inconclusive"


def test_missing_asset_in_snapshot_does_not_turn_network_error_into_limitation():
    latest = {"tag_name": "3.2.0-1092", "assets": []}
    log = b"Failed to query GitHub API: HTTP Error 403: rate limit exceeded\n"
    assert choice.cold_failure("macos-x64", 1, log, latest) == "inconclusive-network"
    assert choice.cold_failure("macos-x64", 1, b"Download failed: <urlopen error [Errno 104] Connection reset>\n", latest) == "inconclusive-network"


def test_linux_attribution_binds_the_logged_url_to_the_live_release_and_platform():
    latest = choice.recorded_release("3.2.0-1092")
    url = "https://github.com/Samsung/netcoredbg/releases/download/3.2.0-1092/netcoredbg-linux-arm64.tar.gz"
    log = f"INFO - Downloading netcoredbg 3.2.0-1092 from {url}\n".encode()
    selected = choice.latest_asset("linux-arm64", "3.2.0-1092", log, latest)
    assert (selected["releaseId"], selected["id"], selected["browser_download_url"]) == (344761429, 457716392, url)
    with pytest.raises(ValueError, match="latest release"):
        choice.latest_asset("linux-arm64", "3.1.3-1062", log, latest)
    with pytest.raises(ValueError, match="download URL"):
        choice.latest_asset("linux-x64", "3.2.0-1092", log, latest)
    with pytest.raises(ValueError, match="download URL"):
        choice.latest_asset("linux-arm64", "3.2.0-1092", log.replace(b"Samsung", b"other"), latest)


def test_path_selection_requires_the_pinned_path_and_no_fallback():
    adapter = Path(__file__).resolve()
    stock = adapter.parent
    managed = adapter / "not-a-directory"
    expected = {"canonicalPath": str(adapter.resolve()), "sha256": choice.sha256(adapter), "architecture": "x86_64"}
    selected = choice.reported_path(snippet(adapter))
    assert choice.path_verdict(0, selected, expected, expected, managed) == "selected-pinned-path"
    assert choice.path_verdict(1, selected, expected, expected, managed) == "inconclusive"
    assert choice.path_verdict(0, selected, {**expected, "sha256": "wrong"}, expected, managed) == "unexpected-selection"
    assert choice.path_verdict(0, selected, {**expected, "canonicalPath": str(stock / "other")}, expected, managed) == "unexpected-selection"
    assert choice.path_verdict(0, None, None, expected, managed) == "unexpected-selection"
    assert choice.path_verdict(0, selected, expected, expected, stock) == "unexpected-selection"


def test_frozen_managed_selection_ignores_a_printed_fallback_path():
    path = Path(__file__).resolve()
    managed = path.parent
    config = {"netcoredbg": {"source": "github", "version": "3.2.0-1092", "path": str(path)}}
    stdout = snippet()
    assert choice.managed_selection(stdout, config, managed) == path.resolve()
    with pytest.raises(ValueError, match="fallback"):
        choice.managed_selection(snippet(path), config, managed)
    with pytest.raises(ValueError, match="outside"):
        choice.managed_selection(stdout, {"netcoredbg": {**config["netcoredbg"], "path": str(managed.parent)}}, managed)


@pytest.mark.parametrize(("description", "architecture"), [
    ("ELF 64-bit LSB pie executable, x86-64", "x86_64"),
    ("ELF 64-bit LSB pie executable, ARM aarch64", "aarch64"),
    ("Mach-O 64-bit executable x86_64", "x86_64"),
    ("Mach-O 64-bit executable arm64", "arm64"),
    ("Mach-O universal binary with 2 architectures: [x86_64] [arm64]", None),
    ("POSIX shell script, ASCII text executable", None),
])
def test_only_a_single_native_image_slice_is_reported(description, architecture):
    assert choice.image_architecture(description) == architecture
