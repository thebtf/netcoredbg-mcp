"""Observe frozen cold setup and ordinary PATH selection on an installed POSIX pair."""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import tarfile
import urllib.request
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

from .installed_python_reference import DIGEST, RELEASE
from .native_install_metadata import ASSET_FIELDS, DIRECTORY
from .native_install_preservation import environment
from .native_install_runner import admit, archive_member, prepare, require, save, sha256
from .native_installed_pair import owned_evidence

LATEST_URL = "https://api.github.com/repos/samsung/netcoredbg/releases/latest"
RECORDED_TAG = "3.2.0-1092"
# The frozen selector searches for osx-amd64 on either Mac. The PATH control
# instead uses the matching stock slice on each host, including the older Intel pin.
HOSTS = {
    "linux-x64": ("linux-amd64", RECORDED_TAG, "netcoredbg-linux-amd64.tar.gz", "x86_64"),
    "linux-arm64": ("linux-arm64", RECORDED_TAG, "netcoredbg-linux-arm64.tar.gz", "aarch64"),
    "macos-x64": ("osx-amd64", "3.1.3-1062", "netcoredbg-osx-amd64.tar.gz", "x86_64"),
    "macos-arm64": ("osx-amd64", RECORDED_TAG, "netcoredbg-osx-arm64.zip", "arm64"),
}
INCONCLUSIVE = "inconclusive"


def describe(error):
    return f"{type(error).__name__}: {error}"


def recorded_release(tag):
    return json.loads((DIRECTORY / f"{tag}.json").read_bytes())


def live_latest(output, *, source: Path | None = None):
    if source is None:
        request = urllib.request.Request(LATEST_URL, headers={"User-Agent": "netcoredbg-mcp"})
        stream = urllib.request.urlopen(request, timeout=20)
    else:
        stream = source.open("rb")
    with stream:
        raw = stream.read(1024 * 1024 + 1)
    require(len(raw) <= 1024 * 1024, "latest metadata exceeds the observation bound")
    (output / "samsung-latest.json").write_bytes(raw)
    release = json.loads(raw)
    require(isinstance(release["tag_name"], str) and isinstance(release["id"], int)
            and release["draft"] is False and release["prerelease"] is False,
            "latest response is not a published release")
    return {"id": release["id"], "tag_name": release["tag_name"],
            "assets": [{field: asset[field] for field in ASSET_FIELDS} for asset in release["assets"]]}


def cold_failure(label, code, stderr, latest):
    log = stderr.decode("utf-8", "replace")
    if any(marker in log for marker in ("Failed to query GitHub API:", "Download failed: HTTP Error",
                                       "Download failed: <urlopen error")):
        return "inconclusive-network"
    keyword = HOSTS[label][0]
    if latest and code == 1 and not any(keyword in asset["name"] for asset in latest["assets"]):
        warning = f"No matching asset for platform '{keyword}' in release {latest['tag_name']}"
        if any(line.endswith(warning) for line in log.splitlines()):
            return "no-matching-latest-asset"
    return INCONCLUSIVE


def reported_path(stdout):
    server = json.loads(stdout)["mcpServers"]["netcoredbg"]
    value = server.get("env", {}).get("NETCOREDBG_PATH")
    if value is None:
        return None
    require(isinstance(value, str) and Path(value).is_absolute(), "setup did not report an absolute debugger path")
    return Path(value)


def managed_selection(stdout, config, managed):
    require(reported_path(stdout) is None, "cold setup printed an explicit fallback path")
    path = Path(config["netcoredbg"]["path"])
    require(path.is_absolute(), "managed debugger path is not absolute")
    resolved = path.resolve(strict=True)
    require(resolved.is_relative_to(managed.resolve()), "managed debugger resolved outside the cold home")
    return resolved


def image_architecture(description):
    words = description.split(",", 1)[0].split()
    if words[:3] == ["ELF", "64-bit", "LSB"] and "executable" in words:
        if "x86-64" in description:
            return "x86_64"
        if "aarch64" in description:
            return "aarch64"
    if words[:3] == ["Mach-O", "64-bit", "executable"] and words[3:4] in (["x86_64"], ["arm64"]):
        return words[3]
    return None


def inspect_image(path, route, evidence, env):
    resolved = path.resolve(strict=True)
    require(resolved.is_file(), f"selected path is not a regular file: {resolved}")
    route["adapter"] = adapter = {"canonicalPath": str(resolved), "sha256": sha256(resolved),
                                   "executable": os.access(resolved, os.X_OK), "architecture": None}
    image = subprocess.run(["/usr/bin/file", "-b", str(resolved)], env=env, capture_output=True, timeout=10)
    (evidence / "adapter-file.stdout").write_bytes(image.stdout)
    (evidence / "adapter-file.stderr").write_bytes(image.stderr)
    adapter.update(fileExit=image.returncode, image=image.stdout.decode("utf-8", "replace").strip())
    require(image.returncode == 0, "file could not identify the selected executable")
    adapter["architecture"] = image_architecture(adapter["image"])
    return adapter


def asset_archive(scratch, tag, asset):
    name, url, size = (asset[key] for key in ("name", "browser_download_url", "size"))
    require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+-[0-9]+", tag)
            and re.fullmatch(r"netcoredbg-[a-z0-9-]+\.(tar\.gz|zip)", name)
            and url in {f"https://github.com/{owner}/netcoredbg/releases/download/{tag}/{name}"
                        for owner in ("Samsung", "samsung")}
            and isinstance(size, int) and 0 < size <= 64 * 1024 * 1024
            and re.fullmatch(r"sha256:[0-9a-f]{64}", asset["digest"] or ""),
            "asset metadata does not identify a digest-pinned Samsung archive")
    archive = scratch / (tag + "-" + name)
    if not archive.exists():
        with TemporaryDirectory(dir=scratch) as staging:
            download = Path(staging) / name
            with urllib.request.urlopen(url, timeout=90) as response, download.open("xb") as stream:
                remaining = size + 1
                while remaining and (chunk := response.read(min(remaining, 256 * 1024))):
                    stream.write(chunk)
                    remaining -= len(chunk)
            require(download.stat().st_size == size and "sha256:" + sha256(download) == asset["digest"],
                    "stock download differs from the recorded asset")
            download.rename(archive)
            return archive
    require(archive.stat().st_size == size and "sha256:" + sha256(archive) == asset["digest"],
            "stock archive differs from the recorded asset")
    return archive


def stock_adapter(label, scratch, output, source):
    _, tag, name, arch = HOSTS[label]
    release = recorded_release(tag)
    asset, = (item for item in release["assets"] if item["name"] == name)
    source["asset"] = {"tag": tag, "releaseId": release["id"], **asset}
    archive = asset_archive(scratch, tag, asset)
    directory = scratch / "stock"
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(directory)
    else:
        with tarfile.open(archive, "r:gz") as bundle:
            bundle.extractall(directory, filter="data")
    adapter, = (item for item in directory.rglob("netcoredbg") if item.is_file() and not item.is_symlink())
    if archive.suffix == ".zip":
        adapter.chmod(0o755)
    observed = inspect_image(adapter, source, output, {})
    require(observed["executable"] and observed["architecture"] == arch, "pinned adapter is not a matching executable")
    member = adapter.relative_to(directory).as_posix()
    source["asset"].update(member=member, memberSha256=archive_member(archive, member))
    require(observed["sha256"] == source["asset"]["memberSha256"], "pinned adapter differs from archive member")
    return adapter.resolve(strict=True)


def capture_setup(entry, work, env, evidence, route):
    argv = [str(entry)]
    if route["route"] == "native-path":
        argv.append("--legacy-compat")
    argv.append("--setup")
    route.update(argv=argv, cwd=str(work), home=env["HOME"], path=env["PATH"],
                 beforePathAdapter=shutil.which("netcoredbg", path=env["PATH"]),
                 code=None, setupError=None, stdout="setup.stdout", stderr="setup.stderr")
    stdout, stderr = b"", b""
    try:
        completed = subprocess.run(argv, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                   capture_output=True, timeout=180)
        stdout, stderr = completed.stdout, completed.stderr
        route["code"] = completed.returncode
    except subprocess.TimeoutExpired as error:
        stdout, stderr = error.stdout or b"", error.stderr or b""
        route["setupError"] = describe(error)
    except OSError as error:
        route["setupError"] = describe(error)
    (evidence / route["stdout"]).write_bytes(stdout)
    (evidence / route["stderr"]).write_bytes(stderr)
    return stdout, stderr


def latest_asset(label, version, stderr, latest):
    require(latest is not None and latest["tag_name"] == version,
            "managed selection cannot be tied to the observed latest release")
    keyword = HOSTS[label][0]
    lines = stderr.decode("utf-8", "replace").splitlines()
    matches = [item for item in latest["assets"] if keyword in item["name"]
               and any(line.endswith(f"Downloading netcoredbg {version} from {item['browser_download_url']}")
                       for line in lines)]
    require(len(matches) == 1, "cold setup did not identify one matching latest download URL")
    return {"tag": version, "releaseId": latest["id"], **matches[0]}


def cold_result(label, stdout, stderr, latest, managed, env, scratch, evidence, route):
    config_path = managed.parent / "config.json"
    raw = config_path.read_bytes() if config_path.is_file() else None
    if raw is not None:
        (evidence / "managed-config.json").write_bytes(raw)
        route["managedConfig"] = "managed-config.json"
    code = route["code"]
    if code != 0 or raw is None:
        verdict = cold_failure(label, code, stderr, latest)
        if verdict == "no-matching-latest-asset":
            require(not managed.exists() and not config_path.exists() and reported_path(stdout) is None,
                    "no-asset warning was accompanied by an adapter or managed configuration")
        return verdict

    config = json.loads(raw)
    path = managed_selection(stdout, config, managed)
    selected = inspect_image(path, route, evidence, env)
    version = config["netcoredbg"]["version"]
    require(config["netcoredbg"]["source"] == "github", "managed selection did not record a GitHub download")
    route["asset"] = asset = latest_asset(label, version, stderr, latest)
    archive = asset_archive(scratch, version, asset)
    member = path.relative_to(managed.resolve()).as_posix()
    route["asset"].update(member=member, memberSha256=archive_member(archive, member))
    require(selected["sha256"] == route["asset"]["memberSha256"], "selected adapter bytes differ from latest asset member")
    require(selected["executable"] and selected["architecture"], "selected binary is not a recognized executable image")
    return "selected-latest-asset" if selected["architecture"] == HOSTS[label][3] else "selected-other-architecture"


def path_verdict(code, reported, selected, expected, managed):
    if code != 0:
        return INCONCLUSIVE
    keys = ("canonicalPath", "sha256", "architecture")
    if reported is None or selected is None or managed.exists() or any(selected[key] != expected[key] for key in keys):
        return "unexpected-selection"
    return "selected-pinned-path"


def observe_route(label, entry, scratch, output, name, latest, adapter=None, stock=None):
    evidence = output / name
    evidence.mkdir(mode=0o700)
    route = {"route": name, "entry": str(entry), "adapter": None, "asset": None,
             "adapterProcess": None, "error": None, "verdict": INCONCLUSIVE}
    try:
        work = scratch / name
        work.mkdir(mode=0o700)
        empty = work / "empty-path"
        empty.mkdir()
        env = environment(work, label, base={}, extra={"PATH": adapter.parent if adapter else empty,
                                                         "PYTHONDONTWRITEBYTECODE": "1", "LOG_LEVEL": "INFO"})
        home = Path(env["HOME"])
        managed = home / ".netcoredbg-mcp/netcoredbg"
        require(not managed.parent.exists(), "setup home was not cold")
        found = shutil.which("netcoredbg", path=env["PATH"])
        require((adapter is None and not found) or (found and Path(found).resolve() == adapter),
                "ordinary PATH does not isolate the intended adapter input")
        stdout, stderr = capture_setup(entry, work, env, evidence, route)
        if adapter is None:
            route["verdict"] = cold_result(label, stdout, stderr, latest, managed, env, scratch, evidence, route)
        else:
            if stock is None:
                raise ValueError("PATH route has no stock provenance")
            if route["code"] == 0:
                reported = reported_path(stdout)
                route["reportedPath"] = str(reported) if reported else None
                selected = inspect_image(reported, route, evidence, env) if reported else None
                route["verdict"] = path_verdict(route["code"], reported, selected, stock["adapter"], managed)
                if route["verdict"] == "selected-pinned-path":
                    route["asset"] = stock["asset"]
        if route["verdict"] not in {"selected-latest-asset", "selected-pinned-path"}:
            route["error"] = route["setupError"] or route["verdict"]
        route["managedDirectoryPresent"] = managed.exists()
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, tarfile.TarError, zipfile.BadZipFile) as error:
        route["error"] = describe(error)
    save(evidence / "route.json", route)
    return route["verdict"]


def installed_inputs(label, install_root):
    receipt_path = install_root / "evidence/inputs.json"
    if not receipt_path.exists():
        _, receipt = prepare(label, fixture=None)
    else:
        receipt = json.loads(receipt_path.read_bytes())
    require(receipt["platform"] == label and receipt["sourceSha"] == os.environ["GITHUB_SHA"],
            "installed inputs belong to a different source or platform")
    require(receipt["wheelSha256"] == DIGEST, "installed reference receipt is not frozen at 0.23.17")
    for field in ("wheel", "package", "host", "server", "reference"):
        path = Path(receipt[field]).resolve(strict=True)
        require(path.is_file() and path.is_relative_to(install_root), f"invalid installed input: {field}")
        if field != "reference":
            require(sha256(path) == receipt[field + "Sha256"], f"installed input changed: {field}")
    require(archive_member(Path(receipt["package"]), Path(receipt["host"]).name) == receipt["hostSha256"]
            and archive_member(Path(receipt["package"]), Path(receipt["server"]).name) == receipt["serverSha256"],
            "installed native host or server does not match the received package")
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=HOSTS)
    parser.add_argument("--native-path-only", action="store_true")
    args = parser.parse_args()
    label = args.platform
    install_root = admit(label)
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and getattr(os, "getuid")() == getattr(os, "geteuid")() != 0, "requires an unprivileged hosted dispatch")
    run_id, attempt = (int(os.environ[key]) for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    output = owned_evidence("010-provision-choice", label, run_id, attempt)
    output.mkdir(mode=0o700)
    scope = "native-path-only" if args.native_path_only else "provision-choice-only"
    summary = {"card": "NCD-010", "scope": scope, "platform": label, "runId": run_id,
               "attempt": attempt, "sourceSha": os.environ["GITHUB_SHA"], "hostMachine": platform.machine(),
               "runnerImage": os.environ["ImageOS"] + ":" + os.environ["ImageVersion"],
               "frozenRelease": RELEASE, "frozenWheelSha256": DIGEST, "samsungLatestUrl": LATEST_URL,
               "frozenAssetKeyword": HOSTS[label][0], "manualRoute": "not rerun; separate NCD-046 evidence",
               "adapterExecution": "none requested; setup selection and static executable inspection only",
               "recordedLatest": recorded_release(RECORDED_TAG), "liveLatest": None,
               "latestError": None, "inputsError": None, "stockError": None, "routes": {}}
    if not args.native_path_only:
        try:
            summary["liveLatest"] = live_latest(output)
        except (OSError, ValueError, KeyError, TypeError) as error:
            summary["latestError"] = describe(error)
    try:
        inputs = installed_inputs(label, install_root)
        save(output / "inputs.json", inputs)
        with TemporaryDirectory(prefix="choice-", dir=output.parent) as work:
            scratch = Path(work).resolve(strict=True)
            reference, native = (Path(inputs[field]) for field in ("reference", "host"))
            path_routes = [("native-path", native)]
            if not args.native_path_only:
                summary["routes"]["frozen-cold"] = observe_route(
                    label, reference, scratch, output, "frozen-cold", summary["liveLatest"])
                path_routes.insert(0, ("frozen-path", reference))
            stock = {}
            try:
                adapter = stock_adapter(label, scratch, output, stock)
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, tarfile.TarError, zipfile.BadZipFile) as error:
                summary["stockError"] = describe(error)
                for name, entry in path_routes:
                    verdict = "not-run-stock-unavailable"
                    summary["routes"][name] = verdict
                    evidence = output / name
                    evidence.mkdir(mode=0o700)
                    save(evidence / "route.json", {"route": name, "entry": str(entry), "verdict": verdict,
                                                   "code": None, "adapter": None, "adapterProcess": None,
                                                   "error": summary["stockError"]})
            else:
                for name, entry in path_routes:
                    summary["routes"][name] = observe_route(label, entry, scratch, output, name, None, adapter, stock)
            save(output / "stock.json", stock)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        summary["inputsError"] = describe(error)
    save(output / "summary.json", summary)
    print(json.dumps({"evidence": str(output), "routes": summary["routes"]}))
    routes = summary["routes"]
    if routes.get("native-path") != "selected-pinned-path":
        return 1
    return int(not args.native_path_only and (routes.get("frozen-path") != "selected-pinned-path"
               or routes.get("frozen-cold") not in {"selected-latest-asset", "no-matching-latest-asset", "selected-other-architecture"}))


if __name__ == "__main__":
    raise SystemExit(main())
