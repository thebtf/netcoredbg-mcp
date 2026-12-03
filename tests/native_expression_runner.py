"""Build two installed peers for the NCD-008 diagnostic on a disposable CI worker."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
import zlib
from pathlib import Path

from .installed_python_reference import DIGEST, RELEASE, TESTS, fetch_wheel, install_reference, release_dependencies
from .native_expression_consumer import SCENARIO_TIMEOUT, WATCHDOG_GRACE

REPO = TESTS.parent
ADAPTERS = {
    "windows-x64": ("netcoredbg-win64.zip", "3c410a45fa502415203a94fcb88654af65bf8e3dac158a5527a722e7a6b9274a"),
    "linux-x64": ("netcoredbg-linux-amd64.tar.gz", "080eb3b2d2152465f599d3b33d1ee6e747794e11cc0a3773ec689f5e5f2c5afa"),
}


def check(ok, why):
    if not ok:
        raise ValueError(why)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fetch(url, destination):
    with urllib.request.urlopen(url, timeout=90) as response, destination.open("xb") as output:
        shutil.copyfileobj(response, output)


def run(*args, cwd=REPO, timeout=600):
    subprocess.run(args, check=True, cwd=cwd, timeout=timeout)


def bundle(root, windows):
    staging = root / "publish"
    if windows:
        run("dotnet", "msbuild", "tools/native-bundle/NativeBundle.proj", "-restore", "-target:Publish", "-p:Configuration=Release", f"-p:NativeBundleOutput={staging}", "-nr:false")
        archive = shutil.make_archive(str(root / "candidate"), "zip", staging)
    else:
        run("dotnet", "publish", "host/NetCoreDbg.Mcp.Stateless/NetCoreDbg.Mcp.Stateless.csproj", "-c", "Release", "-r", "linux-x64", "--self-contained", "true", "-p:NativeBundleRuntime=true", "-o", staging)
        archive = shutil.make_archive(str(root / "candidate"), "gztar", staging)
    installed = root / "installed"
    if windows:
        with zipfile.ZipFile(archive) as package:
            package.extractall(installed)
    else:
        with tarfile.open(archive, "r:gz") as package:
            package.extractall(installed, filter="data")
    name = "NetCoreDbg.Mcp.Stateless" + (".exe" if windows else "")
    check(digest(installed / name) == digest(staging / name), "installed host differs from the published host")
    check((installed / ("coreclr.dll" if windows else "libcoreclr.so")).is_file(), "self-contained CLR is missing")
    return Path(archive), installed / name


def main():
    env = os.environ
    windows = os.name == "nt"
    label = "windows-x64" if windows else "linux-x64"
    check((windows or sys.platform == "linux") and platform.machine().lower() in ("amd64", "x86_64"), "wrong platform")
    check(env.get("GITHUB_ACTIONS") == "true" and env.get("RUNNER_ENVIRONMENT") == "github-hosted" and env.get("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp", "requires this repository's disposable hosted worker")
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip()
    check(sha == env["GITHUB_SHA"], "checkout differs from run source")
    root = Path(env["RUNNER_TEMP"]).resolve(strict=True) / f"expression-{env['GITHUB_RUN_ID']}-{env['GITHUB_RUN_ATTEMPT']}"
    root.mkdir()
    evidence = root / "evidence"
    evidence.mkdir()
    package, native = bundle(root, windows)
    fixture_dir = root / "fixture"
    run("dotnet", "publish", TESTS / "fixtures/NativeExpressionApp/NativeExpressionApp.csproj", "-c", "Debug", "-o", fixture_dir)
    fixture = fixture_dir / "NativeExpressionApp.dll"

    asset, pinned = ADAPTERS[label]
    archive = root / asset
    fetch(f"https://github.com/Samsung/netcoredbg/releases/download/3.2.0-1092/{asset}", archive)
    check(digest(archive) == pinned, "stock debugger archive differs from its pinned release")
    stock = root / "stock"
    if windows:
        with zipfile.ZipFile(archive) as source:
            source.extractall(stock)
    else:
        with tarfile.open(archive, "r:gz") as source:
            source.extractall(stock, filter="data")
    (adapter,) = [f for f in stock.rglob("netcoredbg.exe" if windows else "netcoredbg") if f.is_file()]

    wheel = fetch_wheel(root)
    python, reference = install_reference(root / "oracle", wheel, release_dependencies(root))
    corpus = TESTS / "fixtures/native_expression_cases.json"
    golden = TESTS / "fixtures/native_expression_expected.json"
    shutil.copyfile(corpus, evidence / "corpus.json")
    with (evidence / "golden.json").open("xb") as output:
        subprocess.run([python, "-I", TESTS / "native_expression_reference.py", corpus], cwd=root,
                       check=True, stdout=output, timeout=60)
    captured = json.loads((evidence / "golden.json").read_bytes())
    check(captured == json.loads(golden.read_bytes()), "replayed CPython differs from versioned observations")
    aliases = root / "NameAliases.txt"
    fetch("https://www.unicode.org/Public/15.0.0/ucd/NameAliases.txt", aliases)
    generated = root / "unicode.generated"
    run(python, "-I", REPO / "scripts/generate_python_unicode.py", generated, aliases, cwd=root)
    embedded = REPO / "host/NetCoreDbg.Mcp.CodeSearch.Core/PythonUnicode15.bin"
    left, right = generated.read_bytes(), embedded.read_bytes()
    check(left[:12] == right[:12] and zlib.decompress(left[12:]) == zlib.decompress(right[12:]), "managed Unicode tables differ from pinned CPython and UCD")
    inputs = {"card": "NCD-008", "sourceSha": sha, "platform": label, "runId": int(env["GITHUB_RUN_ID"]), "attempt": int(env["GITHUB_RUN_ATTEMPT"]), "runnerImage": env["ImageVersion"], "referenceCommit": RELEASE, "wheelSha256": DIGEST, "hostSha256": digest(native), "packageSha256": digest(package), "debuggerSha256": digest(adapter), "fixtureSha256": digest(fixture), "unicodePayloadSha256": hashlib.sha256(zlib.decompress(right[12:])).hexdigest()}
    inputs["assemblies"] = {
        key: {"name": filename, "sha256": digest(native.parent / filename)}
        for key, filename in (("core", "NetCoreDbg.Mcp.CodeSearch.Core.dll"), ("stateless", "NetCoreDbg.Mcp.Stateless.dll"))
    }
    (evidence / "inputs.json").write_text(json.dumps(inputs, indent=2), encoding="utf-8")
    probe_dir = root / "expression-probe"
    run("dotnet", "build", TESTS / "fixtures/NativeExpressionProbe/NativeExpressionProbe.csproj", "-c", "Release", "-o", probe_dir)
    engine = subprocess.run(["dotnet", probe_dir / "NativeExpressionProbe.dll", native.parent, corpus, evidence / "engine.json"],
                            cwd=root, timeout=90, check=False)
    result_dir = evidence / "consumer"
    watchdog = int(SCENARIO_TIMEOUT + WATCHDOG_GRACE)
    try:
        run(sys.executable, "-m", "tests.native_expression_consumer", "--reference", reference, "--candidate", native, "--debugger", adapter, "--fixture", fixture, "--corpus", corpus, "--golden", evidence / "golden.json", "--scratch", root / "journeys", "--output", result_dir, "--platform-label", label, timeout=watchdog)
    except subprocess.TimeoutExpired:
        check(False, f"consumer exceeded the {watchdog}s watchdog; its own scenario budget is {SCENARIO_TIMEOUT:.0f}s and its partial evidence is under {result_dir}")
    manifest = json.loads((result_dir / "manifest.json").read_bytes())
    print(label, json.dumps(manifest["summary"], sort_keys=True), flush=True)
    check(engine.returncode == 0, "installed engine probe failed; both peers' observed evidence is retained")
    check(manifest["routesComplete"] is True and manifest["cleanupComplete"] is True,
          "installed routes or cleanup are incomplete; inspect the retained evidence")
    observed = json.loads((evidence / "engine.json").read_bytes())
    check(observed["assemblies"] == inputs["assemblies"] and observed["sourceSha256"] == captured["sourceSha256"],
          "installed probe assembly or corpus provenance differs")
    from .native_expression_consumer import differences
    for family in ("regex", "jsonpath"):
        delta = differences(captured[family], observed[family])
        check(not delta, f"installed {family} differs from CPython at {delta}")


if __name__ == "__main__":
    main()
