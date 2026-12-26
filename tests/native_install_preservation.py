"""NCD-046 AC-046-2: failures and reruns must not damage a working installation.

Every case starts the received native candidate (and, for parity, the released console
entry) against an owned private store and a sanitized environment. Preservation is
decided by snapped bytes and by the absence of published files, never by a flag the
product reports.

One loopback listener stands in for the network and never forwards anything. In
``refuse`` mode it closes each connection immediately; in ``hold`` mode it signals an
event, then waits while the exact child is stopped under an observed timeout. Nothing is
relayed in either mode, so the held case interrupts the first network exchange and not an
archive body.

For the changed-metadata check, ``tests/fixtures/NativeInstallProbe`` loads the official
record embedded in the received server DLL and changes one digest before validation.
Wrong archive bytes, mid-body cancellation, and an occupied destination exercise the
received installer with in-memory archive responses. No live metadata API is used. This
module validates that artifact and reports it under ``reference`` and ``actual['stage']``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import signal
import stat
import tempfile
import subprocess
import time
from pathlib import Path

from .installed_python_reference import DIGEST, RELEASE
from .native_install_runner import PLATFORMS, admit, require, sha256

CASES = ("contract", "debugger", "bridge", "collision", "reuse", "missing", "interrupt", "enc")
MANAGED = ".netcoredbg-mcp"
PROBE_OUTPUT = "installer-api.json"
PROBE_STAGE = "installed-server-installer-with-in-memory-http"
PROBE_SCENARIOS = ("changed-manifest", "wrong-content", "cancel-after-write", "occupied-target")
# build-netcoredbg-enc.ps1 owns exactly these keys of config.json["netcoredbg"].
ENC_CONFIG_KEYS = ("/netcoredbg/path", "/netcoredbg/source", "/netcoredbg/version")
RUNTIME_ASSEMBLY = "NetCoreDbg.Mcp.Stateless.dll"
# The prebuilt branch prints this line and the -BuildFromSource branch never does
# (scripts/build-netcoredbg-enc.ps1:324-328 versus :307-323).
PREBUILT_MARKER = "Downloading EnC-capable netcoredbg:"
# What the host hands the PowerShell child, read from its source rather than from the
# observer's argv. This is the whole argument list: the build switch is not in it.
HOST_SCRIPT_CALL = {
    "source": "host/NetCoreDbg.Mcp.Stateless/NativeCommandLine.cs — RunEncSetupAsync, process.StartInfo.ArgumentList.Add",
    "arguments": ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "<packaged script>"],
    "note": "the host passes four PowerShell arguments followed by the script path; no switch is passed to the script",
}
STAGE_SOURCE = {
    "fixture": "tests/fixtures/NativeInstallProbe/Program.cs",
    "installedRule": "host/NetCoreDbg.Mcp.Stateless/NativeDebuggerInstaller.cs",
    "responseSource": "in-memory HttpMessageHandler; no debugger, server, shell or endpoint runs",
    "inputMapping": (
        "argv: the received server DLL (NetCoreDbg.Mcp.Stateless.dll beside the apphost), the "
        "card platform label, a fresh scratch directory, and the output path of this artifact"
    ),
}
SECRETS = (
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "ACTIONS_RUNTIME_TOKEN",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "ACTIONS_ID_TOKEN_REQUEST_URL",
    "NPM_TOKEN",
    "AZURE_DEVOPS_EXT_PAT",
)
WINDOWS_VARIABLES = (
    "SystemRoot", "SystemDrive", "windir", "COMSPEC", "PATHEXT", "OS",
    "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER", "NUMBER_OF_PROCESSORS",
    "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "ProgramData",
    "DOTNET_ROOT", "DOTNET_ROOT_X64",
)
POSIX_VARIABLES = ("LANG", "LC_ALL", "TZ", "DOTNET_ROOT")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except (OSError, ValueError):
        return False
    return True


def snapshot(root: Path) -> dict:
    """Record every entry under ``root`` by kind and content."""
    state = {}
    for path in sorted(Path(root).rglob("*")):
        key = path.relative_to(root).as_posix()
        if path.is_symlink():
            state[key] = {"kind": "link", "target": os.readlink(path)}
        elif path.is_dir():
            state[key] = {"kind": "dir"}
        elif path.is_file():
            state[key] = {"kind": "file", "size": path.stat().st_size, "sha256": sha256(path)}
        else:
            state[key] = {"kind": "other"}
    return state


def compare(before: dict, after: dict) -> dict:
    return {
        "added": sorted(set(after) - set(before)),
        "removed": sorted(set(before) - set(after)),
        "changed": sorted(path for path in set(before) & set(after) if before[path] != after[path]),
    }


def assert_untouched(before: dict, after: dict, what: str) -> dict:
    difference = compare(before, after)
    require(not any(difference.values()), f"{what} changed: {difference}")
    return difference


def config_delta(before: dict, after: dict) -> list[str]:
    """Changed JSON Pointers; distinguish absent, null, and values such as true and 1."""
    changes = []

    def visit(left, right, pointer):
        if isinstance(left, dict) and isinstance(right, dict):
            for key in left.keys() | right.keys():
                path = pointer + "/" + key.replace("~", "~0").replace("/", "~1")
                if key not in left or key not in right:
                    changes.append(path)
                else:
                    visit(left[key], right[key], path)
        elif json.dumps(left, sort_keys=True) != json.dumps(right, sort_keys=True):
            changes.append(pointer)

    visit(before, after, "")
    return sorted(changes)


def proxy_variables(url: str) -> dict:
    return {
        "HTTPS_PROXY": url,
        "https_proxy": url,
        "HTTP_PROXY": url,
        "http_proxy": url,
        "ALL_PROXY": url,
        "NO_PROXY": "",
        "no_proxy": "",
    }


class Endpoint:
    """One loopback listener that either refuses or holds; nothing is relayed."""

    def __init__(self, mode: str = "refuse") -> None:
        require(mode in ("refuse", "hold"), f"unknown endpoint mode: {mode}")
        self.mode = mode
        self.connections = 0
        self.connected = asyncio.Event()
        self.connected_at: float | None = None
        self.url = ""
        self._release = asyncio.Event()
        self._server: asyncio.AbstractServer | None = None

    async def __aenter__(self):
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *_exc) -> None:
        self._release.set()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    def variables(self) -> dict:
        return proxy_variables(self.url)

    async def _accept(self, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        if self.connected_at is None:
            self.connected_at = time.monotonic()
        self.connected.set()
        if self.mode == "hold":
            await self._release.wait()
        writer.close()


def environment(store: Path, platform: str, extra: dict | None = None, base=None) -> dict:
    """Build a child environment with an owned home and no inherited credential."""
    source = os.environ if base is None else base
    windows = PLATFORMS[platform][0] == "Windows"
    home, temporary = store / "home", store / "tmp"
    for directory in (home, temporary, home / "AppData/Local", home / "AppData/Roaming"):
        directory.mkdir(parents=True, exist_ok=True)
    allowed = WINDOWS_VARIABLES if windows else POSIX_VARIABLES
    env = {name: source[name] for name in allowed if name in source}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        DOTNET_ADD_GLOBAL_TOOLS_TO_PATH="false",
        TMP=str(temporary),
        TEMP=str(temporary),
        TMPDIR=str(temporary),
        LOCALAPPDATA=str(home / "AppData/Local"),
        APPDATA=str(home / "AppData/Roaming"),
        PYTHONUTF8="1",
        PYTHONNOUSERSITE="1",
    )
    entries = []
    for entry in source.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        candidate = Path(entry)
        if not candidate.is_absolute() or not candidate.is_dir() or inside(candidate, store):
            continue
        if str(candidate) not in entries:
            entries.append(str(candidate))
    env["PATH"] = os.pathsep.join(entries)
    if extra:
        env.update({key: str(value) for key, value in extra.items()})
    return env


def bare_environment(store: Path, platform: str) -> dict:
    """Nothing on PATH and no DOTNET_ROOT: the host's own binary launches without an SDK.

    Only the run that uses this environment decides the claim; a ``--version`` invocation
    says nothing about MCP startup, so no closure over the server route is read into it.
    """
    empty = store / "empty-path"
    empty.mkdir(parents=True, exist_ok=True)
    env = environment(store, platform)
    for name in ("DOTNET_ROOT", "DOTNET_ROOT_X64", "DOTNET_HOST_PATH", "MSBuildSDKsPath"):
        env.pop(name, None)
    env["PATH"] = str(empty)
    return env


def excluded_secrets(base=None) -> list:
    source = os.environ if base is None else base
    return sorted(name for name in SECRETS if name in source)


async def run(executable: Path, args, *, cwd: Path, env: dict, timeout: float = 300,
              stop=None) -> dict:
    """Run one owned child; a failure reaps that exact child without replacing the failure.

    ``process`` is the handle of the child created here, so a reap never reaches a reused
    PID. A child that already reported an exit is not killed again, and an exit that races
    the request is not turned into the reported error: a closed transport raises
    ``ProcessLookupError`` from ``kill()``, which would otherwise replace the original
    exception or ``CancelledError``.
    """
    process = await asyncio.create_subprocess_exec(
        str(executable), *[str(argument) for argument in args],
        cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW,
    )
    stopped = None
    try:
        if stop is not None:
            stopped = await stop(process)
        out, err = await asyncio.wait_for(process.communicate(), timeout)
    except BaseException:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()
        raise
    return {
        "argv": [str(executable), *[str(argument) for argument in args]],
        "code": process.returncode,
        "stdout": out.decode("utf-8", "replace"),
        "stderr": err.decode("utf-8", "replace"),
        "stopped": stopped,
    }


def summary(result: dict, limit: int = 1200) -> str:
    text = ((result.get("stderr") or "") + (result.get("stdout") or "")).strip()
    return text if len(text) <= limit else "..." + text[-limit:]


def script_mode(result: dict, case: str) -> dict:
    """Read the branch the setup script took from the script's own output.

    ``result['argv']`` is what this observer passed to the host, so it cannot show what the
    host handed the PowerShell child. RunEncSetupAsync adds the PowerShell arguments
    followed by the script path and no script switch (see HOST_SCRIPT_CALL). The prebuilt branch
    announces its download (scripts/build-netcoredbg-enc.ps1:327) while the source branch
    never does, so the marker is evidence of the executed branch rather than of argv.
    """
    text = (result.get("stdout") or "") + (result.get("stderr") or "")
    require(PREBUILT_MARKER in text,
            f"{case}: the setup script did not report the prebuilt branch: {summary(result)}")
    return {"branch": "pinned-prebuilt-archive",
            "observed": PREBUILT_MARKER,
            "outputEvidence": "script stdout",
            "script": "scripts/build-netcoredbg-enc.ps1:327",
            "scriptArguments": HOST_SCRIPT_CALL}


def expect(result: dict, code: int, fragment: str, case: str) -> None:
    require(
        result["code"] == code,
        f"{case}: {result['argv'][1:]} exited {result['code']}, expected {code}: {summary(result)}",
    )
    combined = (result.get("stderr") or "") + (result.get("stdout") or "")
    require(fragment in combined, f"{case}: expected {fragment!r}: {summary(result)}")


def store_for(root: Path, name: str) -> Path:
    store = root / name
    require(not store.exists(), f"{name}: the private store already exists: {store}")
    (store / "home").mkdir(parents=True)
    (store / "tmp").mkdir()
    return store


def install_debugger(store: Path, platform: str, payload: bytes) -> Path:
    """Create the managed layout the installer publishes, with an owned payload."""
    name = "netcoredbg.exe" if PLATFORMS[platform][0] == "Windows" else "netcoredbg"
    executable = store / "home" / MANAGED / "netcoredbg" / "netcoredbg" / name
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.write_bytes(payload)
    if name != "netcoredbg.exe":
        executable.chmod(0o755)
    return executable


def shell_profiles(windows: bool) -> tuple[str, ...]:
    if windows:
        return tuple(f"Documents/{shell}/{name}.ps1" for shell in ("PowerShell", "WindowsPowerShell")
                     for name in ("profile", "Microsoft.PowerShell_profile"))
    return (".profile", ".bash_profile", ".bashrc", ".zprofile", ".zshrc")


def seed_profiles(home: Path, windows: bool) -> None:
    content = ('$env:Path = "$HOME/bin;$env:Path"' if windows else 'export PATH="$HOME/bin:$PATH"')
    for name in shell_profiles(windows):
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as stream:
            stream.write(content + "\n")


def profile_state(home: Path, windows: bool) -> dict:
    return {name: sha256(home / name) if (home / name).is_file() else None for name in shell_profiles(windows)}


def persistent_state(home: Path, platform: str) -> dict:
    windows = platform == "windows-x64"
    state = {"profiles": profile_state(home, windows)}
    if windows:
        # Read only the disposable Windows account; HOME overrides do not virtualize HKCU.
        admit(platform)
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", access=winreg.KEY_READ) as key:
                value, kind = winreg.QueryValueEx(key, "Path")
            state["userPath"] = {"present": True, "type": kind,
                                 "sha256": hashlib.sha256(value.encode("utf-16le")).hexdigest()}
        except FileNotFoundError:
            state["userPath"] = {"present": False}
    return state


def client_files(store: Path) -> dict:
    managed = store / "home" / MANAGED
    managed.mkdir(parents=True, exist_ok=True)
    (managed / "keep.txt").write_bytes(b"client-owned-file")
    (managed / "config.json").write_text(
        json.dumps(
            {"netcoredbg": {"custom": {"keep": 1}}, "other": {"keep": True}}, indent=2
        ) + "\n",
        encoding="utf-8",
    )
    return {"managed": managed, "keep": managed / "keep.txt"}


class Recorder:
    """Assemble the request/reference/actual quartet once and retain raw streams."""

    def __init__(self, output: Path) -> None:
        self.output = Path(output)

    def stream(self, name: str, result: dict) -> dict:
        (self.output / f"{name}.stdout.txt").write_text(result["stdout"], encoding="utf-8")
        (self.output / f"{name}.stderr.txt").write_text(result["stderr"], encoding="utf-8")
        return {"code": result["code"], "message": summary(result, 400),
                "argv": result["argv"][1:]}

    def save(self, record: dict) -> Path:
        """Write one case record to its single owned path; a later save replaces it.

        The case JSON is the artifact a consumer loads, so anything added to the record
        after ``record()`` — the persistent-state trace — reaches the same file rather
        than only the returned summary. Only the caller that owns the case writes it.
        """
        path = self.output / f"{record['case']}.json"
        path.write_text(json.dumps(record, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        return path

    def record(self, case: str, *, observed: str, request: dict, reference: dict,
               actual: dict) -> dict:
        require(observed.strip(), f"{case}: no observation")
        return {"case": case, "observed": observed, "request": request,
                "reference": reference, "actual": actual}


async def case_contract(root: Path, output: Path, platform: str, host: Path, reference: Path,
                        store: Path, env: dict) -> dict:
    """Published argument errors, a version launch with no SDK, and released exit-code parity."""
    rec = Recorder(output)
    client_files(store)
    bare_env = bare_environment(store, platform)
    before = snapshot(store / "home" / MANAGED)
    # The released entry accepts only `setup`; the native host documents its switches
    # behind --legacy-compat, which the released entry does not know, so parity drops it.
    probes = (
        ("help", ["--legacy-compat", "--help"], 0, "--legacy-compat"),
        ("short-help", ["--legacy-compat", "-h"], 0, "--legacy-compat"),
        ("version", ["--legacy-compat", "--version"], 0, "netcoredbg-mcp-stateless"),
        ("unknown", ["--legacy-compat", "--nope"], 2, "unrecognized argument: --nope"),
        ("project", ["--legacy-compat", "--project"], 2, "--project requires a path"),
        ("conflict", ["--legacy-compat", "--project", str(root), "--project-from-cwd"],
         1, "--project-from-cwd cannot be used with --project"),
        ("enc", ["--legacy-compat", "--enc"], 2, "--enc must be used with setup or --setup"),
    )
    native, released = {}, {}
    for name, arguments, code, fragment in probes:
        result = await run(host, arguments, cwd=store, env=env, timeout=120)
        expect(result, code, fragment, "contract")
        native[name] = rec.stream(f"contract-{name}", result)
    bare = await run(host, ["--legacy-compat", "--version"], cwd=store,
                     env=bare_env, timeout=120)
    expect(bare, 0, "netcoredbg-mcp-stateless", "contract-bare")
    rec.stream("contract-bare", bare)
    for name in ("unknown", "project", "conflict", "enc"):
        arguments = [item for item in native[name]["argv"] if item != "--legacy-compat"]
        result = await run(reference, arguments, cwd=store, env=env, timeout=120)
        require(result["code"] in (1, 2),
                f"contract: released CLI accepted {arguments}: {summary(result)}")
        released[name] = result["code"]
        rec.stream(f"contract-reference-{name}", result)
    for form, flag, expected in (("help", "--help", "--project-from-cwd"), ("short-help", "-h", "--project-from-cwd"),
                                 ("version", "--version", "0.23.17")):
        result = await run(reference, [flag], cwd=store, env=env, timeout=120)
        expect(result, 0, expected, "released " + form)
        rec.stream(f"contract-reference-{form}", result)
        released[form] = result["code"]
    require(all(native[form]["code"] == code for form, code in released.items()),
            f"released and native CLI exit codes differ: {released}")
    unchanged = assert_untouched(before, snapshot(store / "home" / MANAGED), "contract client store")
    return rec.record(
        "contract",
        observed=(
            f"Help, version and the four invalid argument forms returned the released exit codes "
            f"{released}. In an environment with an empty PATH and no DOTNET_ROOT the received "
            f"host ran only '--legacy-compat --version' and returned {bare['code']}; MCP "
            f"initialize was not run in that environment, so no claim is made here about "
            f"serving the MCP route without an SDK. The {len(before)} prepopulated "
            f"client-store entries stayed byte-identical."
        ),
        request={"native": {name: native[name]["argv"] for name in native},
                 "bareEnvironment": bare["argv"], "secretsExcluded": excluded_secrets()},
        reference={"releaseCommit": RELEASE, "wheelSha256": DIGEST,
                   "cliSha256": sha256(reference), "releasedExitCodes": released},
        actual={"native": native,
                "bareEnvironment": {"code": bare["code"], "argv": bare["argv"][1:],
                                    "PATH": bare_env["PATH"],
                                    "mcpInitialize": "not observed in this environment"},
                "storeDiff": unchanged},
    )


async def case_debugger(root: Path, output: Path, platform: str, host: Path, store: Path,
                        env: dict) -> dict:
    """An explicit debugger that is absent, a directory, or not executable installs nothing."""
    rec = Recorder(output)
    files = client_files(store)
    candidates = {
        "absent": store / "absent-debugger.exe",
        "directory": store / "debugger-directory",
    }
    candidates["directory"].mkdir()
    if PLATFORMS[platform][0] != "Windows":
        plain = store / "not-executable"
        plain.write_bytes(b"#!/bin/sh\nexit 0\n")
        plain.chmod(0o644)
        candidates["notExecutable"] = plain
    before = snapshot(store)
    attempts = {}
    for name, path in candidates.items():
        result = await run(host, ["--legacy-compat", "setup"], cwd=store,
                           env=dict(env, NETCOREDBG_PATH=str(path)), timeout=180)
        expect(result, 1, "no fallback was selected", f"debugger-{name}")
        attempts[name] = rec.stream(f"debugger-{name}", result)
    unchanged = assert_untouched(before, snapshot(store), "debugger client store")
    require(not (files["managed"] / "netcoredbg").exists(), "debugger: a debugger was installed")
    names = ", ".join(sorted(candidates))
    return rec.record(
        "debugger",
        observed=(
            f"All {len(candidates)} invalid explicit debugger paths ({names}) were refused "
            f"with exit 1 and 'no fallback was selected'; no managed debugger appeared and "
            f"the client store stayed byte-identical."
        ),
        request={"NETCOREDBG_PATH": [str(path) for path in candidates.values()],
                 "command": ["--legacy-compat", "setup"], "secretsExcluded": excluded_secrets()},
        reference={"installedRules": "NativeSetup refuses an explicit path that is not executable",
                   "releasedWizard": "reuses NETCOREDBG_PATH only when os.path.isfile"},
        actual={"attempts": attempts, "managedInstallExists": False, "storeDiff": unchanged},
    )


async def case_bridge(root: Path, output: Path, platform: str, host: Path, store: Path,
                      env: dict) -> dict:
    """An explicit bridge that is missing or the wrong kind is refused before install."""
    rec = Recorder(output)
    payload = b"working-debugger-fixture"
    debugger = install_debugger(store, platform, payload)
    files = client_files(store)
    wrong = store / "bridge.txt"
    wrong.write_bytes(b"not a bridge")
    candidates = {"absent": store / "absent-bridge.exe", "wrongKind": wrong}
    before = snapshot(store)
    attempts = {}
    for name, path in candidates.items():
        result = await run(
            host, ["--legacy-compat", "setup"], cwd=store,
            env=dict(env, NETCOREDBG_PATH=str(debugger), FLAUI_BRIDGE_PATH=str(path)),
            timeout=180,
        )
        expect(
            result, 1, "FLAUI_BRIDGE_PATH does not identify an existing bridge",
            f"bridge-{name}",
        )
        attempts[name] = rec.stream(f"bridge-{name}", result)
    unchanged = assert_untouched(before, snapshot(store), "bridge client store")
    require(debugger.read_bytes() == payload, "bridge: debugger bytes changed")
    require(files["keep"].read_bytes() == b"client-owned-file", "bridge: client file changed")
    return rec.record(
        "bridge",
        observed=(
            f"Both explicit bridge inputs ({', '.join(sorted(candidates))}) were refused "
            f"with exit 1 and 'FLAUI_BRIDGE_PATH does not identify an existing bridge'; the "
            f"working debugger, the client file and the configuration kept their exact bytes."
        ),
        request={"FLAUI_BRIDGE_PATH": [str(path) for path in candidates.values()],
                 "debugger": str(debugger), "command": ["--legacy-compat", "setup"],
                 "secretsExcluded": excluded_secrets()},
        reference={
            "installedRules": "NativeSetup refuses an invalid explicit bridge before selection",
            "releasedWizard": "builds the bridge and has no FLAUI_BRIDGE_PATH refusal",
        },
        actual={"attempts": attempts, "storeDiff": unchanged},
    )


async def case_collision(root: Path, output: Path, platform: str, host: Path, store: Path,
                         env: dict) -> dict:
    """A half-written managed directory is never replaced or written into."""
    rec = Recorder(output)
    files = client_files(store)
    partial = files["managed"] / "netcoredbg" / "partial"
    partial.mkdir(parents=True)
    (partial / "netcoredbg.partial").write_bytes(b"interrupted-installer-leftover")
    before = snapshot(store)
    result = await run(host, ["--legacy-compat", "setup"], cwd=store, env=env, timeout=180)
    expect(result, 1, "Installation destination already exists", "collision")
    attempt = rec.stream("collision", result)
    unchanged = assert_untouched(before, snapshot(store), "collision store")
    staging = sorted(path.name for path in files["managed"].glob(".netcoredbg-stage-*"))
    require(not staging, f"collision: staging appeared over the existing install: {staging}")
    return rec.record(
        "collision",
        observed=(
            "An incomplete managed installation was left byte-identical: setup exited 1 with "
            "'Installation destination already exists' and created no staging directory, so a "
            "retry cannot collide with the interrupted attempt."
        ),
        request={"command": ["--legacy-compat", "setup"], "prepopulated": sorted(before),
                 "secretsExcluded": excluded_secrets()},
        reference={
            "installedRules": "NativeDebuggerInstaller.PathOccupied refuses an occupied path",
            "releasedWizard": "tests candidate paths and reuses what it finds",
        },
        actual={"attempt": attempt, "storeDiff": unchanged, "stagingDirectories": staging},
    )


async def case_reuse(root: Path, output: Path, platform: str, host: Path, store: Path,
                     env: dict) -> dict:
    """A prepopulated working debugger is reused with the network unavailable."""
    rec = Recorder(output)
    payload = b"working-debugger-fixture"
    debugger = install_debugger(store, platform, payload)
    client_files(store)
    before = snapshot(store)
    async with Endpoint() as endpoint:
        started = time.monotonic()
        result = await run(host, ["--legacy-compat", "setup"], cwd=store,
                           env=dict(env, **endpoint.variables()), timeout=300)
        elapsed = round(time.monotonic() - started, 3)
    expect(result, 0, "Existing debugger reused; no replacement was installed.", "reuse")
    attempt = rec.stream("reuse", result)
    server = json.loads(result["stdout"])["mcpServers"]["netcoredbg"]
    require(Path(server["command"]).resolve() == host.resolve(), f"reuse: command {server}")
    require(server["args"] == ["--legacy-compat", "--project-from-cwd"],
            f"reuse: unexpected arguments {server['args']}")
    require(Path(server["env"]["NETCOREDBG_PATH"]).resolve() == debugger.resolve(),
            f"reuse: setup selected {server['env'].get('NETCOREDBG_PATH')}")
    if PLATFORMS[platform][0] == "Windows":
        require(Path(server["env"].get("FLAUI_BRIDGE_PATH", "")).is_file(),
                "reuse: the bundled bridge was not configured")
    difference = compare(before, snapshot(store))
    require(not difference["removed"] and not difference["changed"],
            f"reuse: store changed {difference}")
    # snapshot() is store-relative and setup runs with HOME=store/home.
    cache = f"home/{MANAGED}/dbgshim"
    unexpected = [path for path in difference["added"]
                  if path != cache and not path.startswith(f"{cache}/")]
    require(not unexpected, f"reuse: unexpected new paths {unexpected}")
    require(endpoint.connections == 0,
            f"reuse: setup reached the endpoint {endpoint.connections} time(s)")
    require(debugger.read_bytes() == payload, "reuse: debugger bytes changed")
    return rec.record(
        "reuse",
        observed=(
            f"Given a loopback endpoint that refuses every connection, setup reused the "
            f"prepopulated debugger in {elapsed}s and exited 0, emitting a command whose "
            f"NETCOREDBG_PATH points at it; the endpoint recorded 0 connections, the "
            f"{len(before)}-entry client store kept every byte and only "
            f"{len(difference['added'])} dbgshim cache entries were added."
        ),
        request={"command": ["--legacy-compat", "setup"], "debugger": str(debugger),
                 "endpoint": {"kind": "refuse", "connections": endpoint.connections},
                 "secretsExcluded": excluded_secrets()},
        reference={
            "installedRules": "LegacyDebuggerDiscovery.Resolve selects the managed debugger",
            "releasedWizard": "reuses NETCOREDBG_PATH or a managed debugger",
        },
        actual={"attempt": attempt, "config": server, "seconds": elapsed,
                "addedPaths": difference["added"], "storeDiff": difference},
    )


async def case_missing(root: Path, output: Path, platform: str, host: Path, store: Path,
                       env: dict) -> dict:
    """A public download that cannot connect publishes nothing and keeps the store."""
    rec = Recorder(output)
    files = client_files(store)
    before = snapshot(store)
    async with Endpoint() as endpoint:
        result = await run(host, ["--legacy-compat", "setup"], cwd=store,
                           env=dict(env, **endpoint.variables()), timeout=300)
    require(result["code"] == 1, f"missing: exit {result['code']}: {summary(result)}")
    stderr = result["stderr"]
    require("setup failed:" in stderr or "no supported debugger release" in stderr,
            f"missing: unexpected output: {summary(result)}")
    attempt = rec.stream("missing", result)
    require(endpoint.connections > 0,
            f"missing: the child never used the refusing endpoint: {endpoint.connections}")
    unchanged = assert_untouched(before, snapshot(store), "missing store")
    require(not (files["managed"] / "netcoredbg").exists(), "missing: a debugger was published")
    staging = sorted(path.name for path in files["managed"].glob(".netcoredbg-stage-*"))
    require(not staging, f"missing: staging survived a failed download: {staging}")
    return rec.record(
        "missing",
        observed=(
            f"With no debugger available and a loopback endpoint refusing every connection, "
            f"setup exited 1 reporting a failure after {endpoint.connections} refused "
            f"connection(s); no installation was published, no staging directory survived "
            f"and the client store stayed byte-identical."
        ),
        request={"command": ["--legacy-compat", "setup"],
                 "endpoint": {"kind": "refuse", "connections": endpoint.connections},
                 "secretsExcluded": excluded_secrets()},
        reference={"installedRules": "NativeSetup reports a failed download as a failed setup",
                   "releasedWizard": "warns and exits 1 when the download fails"},
        actual={"attempt": attempt, "connections": endpoint.connections,
                "storeDiff": unchanged, "stagingDirectories": staging},
    )


PRIVATE_EXIT_CODE = 0xC0DE01  # Test-only marker: no product path returns this value.
CANCELLATION_FAILURES = ("OperationCanceledException", "TaskCanceledException")


def _interrupt_held_setup(api, handle: int) -> int:
    running = api.GetExitCodeProcess(handle)
    if running != 259 or api.WaitForSingleObject(handle, 0) == api.WAIT_OBJECT_0:
        raise ProcessLookupError("the retained setup already exited")
    try:
        api.TerminateProcess(handle, PRIVATE_EXIT_CODE)
    except PermissionError as error:
        if getattr(error, "winerror", None) == 5 and api.WaitForSingleObject(handle, 0) == api.WAIT_OBJECT_0:
            raise ProcessLookupError("the retained setup exited before interruption") from error
        raise
    return running


def _windows_force(process, executable: Path) -> dict:
    """Force the exact child through a retained handle and prove it by the exit code."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    # The pinned CPython driver retains the Popen creation handle. Never reopen a PID.
    import _winapi
    child = process._transport.get_extra_info("subprocess")
    require(child is not None and child.pid == process.pid, "the spawned child is no longer held")
    handle = int(child._handle)
    buffer = ctypes.create_unicode_buffer(32768)
    size = wintypes.DWORD(len(buffer))
    if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    image = buffer.value
    require(os.path.samefile(image, executable), "the held child is not the installed setup")
    return {"image": image, "wasRunning": _interrupt_held_setup(_winapi, handle)}


def matching_stop_request(attempts: list[dict], exit_code: int | None) -> dict | None:
    """Find a returned request consistent with the wait status, without inferring delivery."""
    expected = {-signal.SIGTERM: "terminate", -getattr(signal, "SIGKILL", 9): "kill"}.get(exit_code)
    if expected is None:
        return None
    return next((row for row in reversed(attempts) if row["signal"] == expected
                 and row["outcome"] == "returned"), None)


async def stop_on_connection(process, executable: Path, endpoint: Endpoint, *,
                             grace: float = 10.0, windows: bool | None = None,
                             force=None) -> dict:
    """Stop the exact child once the endpoint sees its connection.

    Windows verifies its retained handle and private exit code. POSIX records only
    what asyncio reported before each request, whether it returned, and the wait
    status observed later; a normal return does not prove that a signal was delivered.

    ``windows`` and ``force`` exist so the two platform paths can be exercised with
    inert fakes; production callers pass neither.
    """
    windows = os.name == "nt" if windows is None else windows
    force = _windows_force if force is None else force
    started = time.monotonic()
    try:
        await asyncio.wait_for(endpoint.connected.wait(), 180)
    except (TimeoutError, asyncio.TimeoutError):
        # The retained child may already have exited; a refused request is not a failure
        # of this observation, so the exit is awaited instead of signalled again.
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()
        return {"connected": False, "reason": "no connection within 180s"}
    observed = endpoint.connected_at if endpoint.connected_at is not None else time.monotonic()
    detail = {"connected": True, "connections": endpoint.connections, "pid": process.pid,
              "secondsFromStart": round(time.monotonic() - started, 3),
              "attempts": []}

    def record(signal_name: str | None, running: bool, at: float,
               requested: bool = True, noted: str | None = None) -> None:
        detail["attempts"].append({"signal": signal_name, "wasRunning": running,
                                   "requested": requested,
                                   "reported": "running" if running else "exited",
                                   "note": noted,
                                   "secondsFromConnect": round(at - observed, 3)})

    async def reaped_within(seconds: float) -> bool:
        try:
            await asyncio.wait_for(process.wait(), seconds)
            return True
        except (TimeoutError, asyncio.TimeoutError):
            return False

    if windows:
        # An ordinary exit is also 1 on Windows, so the observer forces a private code
        # through the retained handle of this exact child; the returned evidence proves
        # the handle was running (259) and named the expected image. A handle that already
        # reports an exit is never forced, and a race is reaped instead of retried.
        attempt_at = time.monotonic()
        forced = False
        if process.returncode is not None:
            record("terminate", False, attempt_at)
            await process.wait()
        else:
            try:
                detail.update(force(process, executable), forced=True)
            except ProcessLookupError:
                record("terminate", False, attempt_at, noted="no-op: the child exited as the force was made")
                await process.wait()
            else:
                forced = True
                record("terminate", True, attempt_at,
                       noted="retained handle terminated with the observer's private code")
                if not await reaped_within(grace) and process.returncode is None:
                    killed_at = time.monotonic()
                    try:
                        process.kill()
                    except ProcessLookupError:
                        record("kill", False, killed_at, noted="no-op: the child exited as the request was made")
                    else:
                        record("kill", True, killed_at)
                    await reaped_within(grace)
        detail["forced"] = forced
        detail["secondsFromConnect"] = round(attempt_at - observed, 3)
        detail["observedExit"] = process.returncode
        # Only the private code proves the force ended this child; any other exit is an
        # ambiguity and no mechanism is claimed.
        credited = forced and detail["observedExit"] == PRIVATE_EXIT_CODE
        detail["attributed"] = credited
        detail["signal"] = "terminate" if credited else None
        detail["evidence"] = {
            "mechanism": "retained-handle-private-exit-code" if forced else None,
            "wasRunning": detail.get("wasRunning"),
            "image": detail.get("image"),
            "observedExit": process.returncode,
            "attributedSignal": detail["signal"],
        }
        return detail

    def request_posix(name: str) -> bool:
        before = process.returncode
        at = None
        if before is not None:
            outcome = "not-requested"
        else:
            at = round(time.monotonic() - observed, 3)
            try:
                (process.terminate if name == "terminate" else process.kill)()
            except ProcessLookupError:
                outcome = "no-process"
            else:
                outcome = "returned"
        detail["attempts"].append({"signal": name, "beforeReturnCode": before,
                                   "outcome": outcome, "requestSecondsFromConnect": at})
        return outcome == "returned"

    if request_posix("terminate") and not await reaped_within(grace) and process.returncode is None:
        request_posix("kill")
    if process.returncode is None:
        await reaped_within(grace)
    exit_code = process.returncode
    detail.update(matchingRequest=matching_stop_request(detail["attempts"], exit_code),
                  observedExit=exit_code, delivery="unverified",
                  exitObservedSecondsFromConnect=(round(time.monotonic() - observed, 3)
                                                  if exit_code is not None else None))
    return detail


def interrupt_temp(root: Path):
    # A long runner path truncates the diagnostic socket basename on Darwin.
    # mkdtemp creates an exclusive 0700 directory; only the exact child's entries are admitted.
    return tempfile.TemporaryDirectory(prefix="ncd-i-", dir=root if os.name == "nt" else "/tmp")


async def case_interrupt(root: Path, output: Path, platform: str, host: Path, store: Path,
                         env: dict) -> dict:
    """A setup stopped during its first network exchange publishes nothing."""
    rec = Recorder(output)
    files = client_files(store)
    before = snapshot(store)
    # A forced exit may leave the CLR's own socket/FIFOs in the OS temp directory.
    # Give this one process a private temp, record those entries before cleanup,
    # and still require the entire client store to be unchanged.
    with interrupt_temp(root) as directory:
        temp = Path(directory)
        async with Endpoint("hold") as endpoint:
            child_env = {**env, **endpoint.variables(),
                         'TEMP': directory, 'TMP': directory, 'TMPDIR': directory}
            result = await run(host, ["--legacy-compat", "setup"], cwd=store,
                               env=child_env, timeout=300,
                               stop=lambda process: stop_on_connection(process, host, endpoint))
        pid = (result["stopped"] or {}).get("pid")
        entries = []
        for path in temp.iterdir():
            mode = path.lstat().st_mode
            require((stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)) and
                    path.name.startswith((f"dotnet-diagnostic-{pid}-", f"clr-debug-pipe-{pid}-")),
                    f"unexpected entry after interrupted setup: {path.name}")
            entries.append({'name': path.name, 'kind': 'fifo' if stat.S_ISFIFO(mode) else 'socket'})
    require(not temp.exists(), "the isolated runtime temp was not removed")
    stopped = result["stopped"] or {}
    require(stopped.get("connected") is True,
            f"interrupt: the child never contacted the held endpoint: {stopped}")
    if os.name == "nt":
        # The observer terminated the retained handle of this exact child with a private code.
        require(stopped.get("forced") is True and stopped.get("wasRunning") == 259,
                f"interrupt: the held child was not running when the stop was issued: {stopped}")
        require(stopped.get("attributed") is True and stopped.get("signal") == "terminate",
                f"interrupt: the private exit code was not attributed to the forced request: {stopped}")
        require(result["code"] == PRIVATE_EXIT_CODE,
                f"interrupt: the setup did not exit with the private code: {result['code']}")
    else:
        matched = stopped.get("matchingRequest")
        require(isinstance(matched, dict) and matched in stopped["attempts"]
                and matched == matching_stop_request(stopped["attempts"], result["code"]),
                f"interrupt: no requested signal matches the observed setup exit: {stopped}")
        require(stopped["observedExit"] == result["code"] and stopped["delivery"] == "unverified",
                f"interrupt: inconsistent request or wait status: {stopped}")
    attempt = rec.stream("interrupt", result)
    require(not (files["managed"] / "netcoredbg").exists(),
            "interrupt: a stopped setup published a debugger")
    difference = assert_untouched(before, snapshot(store), "interrupt store")
    staging = sorted(path.name for path in files["managed"].glob(".netcoredbg-stage-*"))
    require(not staging, f"interrupt: staging survived the stop: {staging}")
    if os.name == "nt":
        description = (f"The observer forced the retained setup handle {stopped['secondsFromConnect']}s "
                       f"after connection and observed its private exit code {result['code']}")
    else:
        matched = stopped["matchingRequest"]
        description = (f"The observer requested {matched['signal']} at +{matched['requestSecondsFromConnect']}s "
                       f"from connection and observed wait status {result['code']} at "
                       f"+{stopped['exitObservedSecondsFromConnect']}s; delivery is not independently known")
    return rec.record(
        "interrupt",
        observed=(
            f"{description}; no debugger was published, no staging directory remained "
            f"and the client store stayed byte-identical. Nothing was relayed, so this interrupts "
            f"the first network exchange rather than an archive body."
        ),
        request={"command": ["--legacy-compat", "setup"],
                 "endpoint": {"kind": "hold", "connections": endpoint.connections},
                 "secretsExcluded": excluded_secrets()},
        reference={"installedRules": "NativeSetup publishes only after a verified download",
                   "releasedWizard": "leaves the chosen path untouched on a failed download"},
        actual={"attempt": attempt, "stop": stopped, "storeDiff": difference,
                **({"forcedTermination": {"mechanism": "retained-handle-private-exit-code",
                    "privateExitCode": PRIVATE_EXIT_CODE, "terminatedImage": stopped["image"],
                    "wasRunning": stopped["wasRunning"], "signal": stopped["signal"],
                    "observedExit": result["code"], "attempts": stopped["attempts"],
                    "evidence": stopped["evidence"], "secondsFromConnect": stopped["secondsFromConnect"],
                }} if os.name == "nt" else {}),
                "runtimeTempBeforeCleanup": entries, "runtimeTempRemoved": True,
                "stagingDirectories": staging},
    )


async def case_enc(root: Path, output: Path, platform: str, host: Path, store: Path,
                   env: dict) -> dict:
    """The packaged EnC setup runs only in the private store and never builds from source."""
    rec = Recorder(output)
    files = client_files(store)
    managed = files["managed"]
    script = Path(host).parent / "scripts" / "build-netcoredbg-enc.ps1"
    require(script.is_file(), f"enc: the installed host does not ship {script}")
    if PLATFORMS[platform][0] == "Windows":
        previous = managed / "netcoredbg" / "netcoredbg.exe"
        previous.parent.mkdir(parents=True, exist_ok=True)
        previous.write_bytes(b"previous-debugger")
        before = snapshot(store)
        config_before = json.loads((managed / "config.json").read_text(encoding="utf-8-sig"))
        result = await run(host, ["--legacy-compat", "setup", "--enc"], cwd=store, env=env,
                           timeout=900)
        expect(result, 0, "EnC-capable netcoredbg installed:", "enc")
        attempt = rec.stream("enc", result)
        # The observer's argv is not the script's arguments; the script's own output is.
        mode = script_mode(result, "enc")
        executable = managed / "netcoredbg" / "netcoredbg.exe"
        hook = managed / "netcoredbg" / "ncdbhook.dll"
        require(executable.is_file() and executable.stat().st_size > 100000,
                "enc: no installed debugger")
        require(hook.is_file() and hook.stat().st_size > 0, "enc: ncdbhook.dll is missing")
        require(executable.read_bytes() != b"previous-debugger",
                "enc: the debugger was not replaced")
        backups = sorted(managed.glob("netcoredbg.backup-*"))
        require(len(backups) == 1, f"enc: expected one retained backup, found {backups}")
        require((backups[0] / "netcoredbg.exe").read_bytes() == b"previous-debugger",
                "enc: the previous installation was not retained")
        config = json.loads((managed / "config.json").read_text(encoding="utf-8-sig"))
        require(config["other"] == {"keep": True},
                f"enc: unrelated configuration changed: {config}")
        require(config["netcoredbg"]["custom"] == {"keep": 1}, f"enc: keys lost: {config}")
        require(config["netcoredbg"]["version"] == "3.1.3-1062-enc.2",
                f"enc: unexpected version {config['netcoredbg']['version']}")
        require(config["netcoredbg"]["source"] == "thebtf/netcoredbg",
                f"enc: unexpected source {config['netcoredbg'].get('source')}")
        require(Path(config["netcoredbg"]["path"]).resolve() == executable.resolve(),
                f"enc: wrong configured path {config['netcoredbg']['path']}")
        require(files["keep"].read_bytes() == b"client-owned-file", "enc: client file changed")
        changed_keys = config_delta(config_before, config)
        require(sorted(changed_keys) == sorted(ENC_CONFIG_KEYS),
                f"enc: configuration changed beyond {list(ENC_CONFIG_KEYS)}: {changed_keys}")
        difference = compare(before, snapshot(store))
        return rec.record(
            "enc",
            observed=(
                f"The packaged setup --enc installed the pinned 3.1.3-1062-enc.2 debugger "
                f"({executable.stat().st_size} bytes, {hook.stat().st_size}-byte ncdbhook.dll) "
                f"into the private store, retained the previous installation at "
                f"{backups[0].name} with its exact bytes, rewrote only the three owned "
                f"configuration keys and kept unrelated configuration and the client file "
                f"unchanged."
            ),
            request={"command": ["--legacy-compat", "setup", "--enc"], "store": str(managed),
                     "secretsExcluded": excluded_secrets()},
            reference={
                "release": "thebtf/netcoredbg 3.1.3-1062-enc.2",
                "installedRules": "build-netcoredbg-enc.ps1 installs a pinned prebuilt archive",
            },
            actual={"outcome": "pinned prebuilt EnC debugger installed", "attempt": attempt,
                    "scriptMode": mode,
                    "installed": {"executable": str(executable),
                                  "executableBytes": executable.stat().st_size,
                                  "executableSha256": sha256(executable),
                                  "hookBytes": hook.stat().st_size},
                    "retainedBackup": str(backups[0]), "configuration": config["netcoredbg"],
                    "changedConfigKeys": changed_keys, "allowedConfigKeys": list(ENC_CONFIG_KEYS),
                    "configurationBefore": config_before["netcoredbg"],
                    "addedPaths": difference["added"], "changedPaths": difference["changed"],
                    "removedPaths": difference["removed"]},
        )

    before = snapshot(store)
    cli = await run(host, ["--legacy-compat", "setup", "--enc"], cwd=store, env=env, timeout=300)
    cli_state = rec.stream("enc-cli", cli)
    expect(cli, 1, "The prebuilt Edit and Continue debugger requires Windows x64.", "enc")
    require(not (managed / "netcoredbg").exists(),
            "enc: a non-Windows EnC installation appeared")
    unchanged = assert_untouched(before, snapshot(store), "enc store")
    # This run observes the returned refusal and the unchanged store. No script ran, so no
    # script output exists here and none is claimed; that the refusal precedes dispatch, and
    # that the host adds only the arguments in HOST_SCRIPT_CALL to PowerShell, are
    # read from NativeCommandLine.cs, not proved by this invocation.
    detail = {"outcome": "the host returned a platform refusal and the store is unchanged",
              "cli": cli_state, "storeDiff": unchanged,
              "hostArgvObserved": cli["argv"][1:],
              "noBuildFlagSource": HOST_SCRIPT_CALL,
              "earlyReturnSource": "host/NetCoreDbg.Mcp.Stateless/NativeCommandLine.cs — RunEncSetupAsync: the Windows x64 guard "
                                   "returns the refusal before the script is resolved or started"}
    observed = (
        f"On {platform} the packaged setup --enc exited {cli['code']} returning "
        f"'{summary(cli).strip()}'; the private store kept its bytes and no debugger appeared. "
        f"This run observed the host's own argv {cli['argv'][1:]} and the returned refusal, not "
        f"the arguments of a PowerShell child: no script ran on this platform. That the host "
        f"passes the script only {HOST_SCRIPT_CALL['arguments']} is source evidence "
        f"({HOST_SCRIPT_CALL['source']}), so no claim is made about a child this observation "
        f"did not start."
    )
    return rec.record(
        "enc",
        observed=observed,
        request={"command": ["--legacy-compat", "setup", "--enc"],
                 "privateStore": str(managed), "secretsExcluded": excluded_secrets()},
        reference={
            "release": "thebtf/netcoredbg 3.1.3-1062-enc.2 is a Windows x64 archive",
            "installedRules": "NativeCommandLine refuses EnC off Windows x64; the script "
                              "refuses a prebuilt install off Windows and never builds from source",
        },
        actual=detail,
    )


def read_persistent(home: Path, platform: str) -> tuple[dict | None, str | None]:
    """Read the after-state without letting its own failure replace the case's failure."""
    try:
        return persistent_state(home, platform), None
    except BaseException as error:
        return None, f"{type(error).__name__}: {error}"


def write_persistent(output: Path, case: str, before: dict, after: dict | None,
                     error: str | None) -> Path:
    """Save the before/after pair at the one path the case JSON and the summary name."""
    path = output / f"{case}-profiles.json"
    body = {"before": before, "after": after}
    if error is not None:
        body["observationError"] = error
    path.write_text(json.dumps(body, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return path


def write_case_failure(output: Path, case: str, error: BaseException, records: list,
                       trace: Path | None, snapshot_error: str | None) -> Path:
    """Record the primary failure and, separately, a failed after-state observation."""
    path = output / f"{case}-failure.json"
    body = {"case": case, "error": f"{type(error).__name__}: {error}",
            "completedCases": [row["case"] for row in records]}
    if trace is not None:
        body["persistentStateTrace"] = trace.name
    if snapshot_error is not None:
        body["persistentStateError"] = snapshot_error
    path.write_text(json.dumps(body, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return path


async def observe_case(root: Path, output: Path, platform: str, name: str, observe,
                       completed: list) -> dict:
    """Observe one case and always leave its before/after record on disk.

    The after-state is read whether the case returned or raised, because the artifacts a
    failed attempt left behind are the evidence a partial run needs. The case's own error
    stays the reported one; a failing after-state observation is saved beside it.
    """
    try:
        store = store_for(root, name)
        child_env = environment(store, platform)
        home = Path(child_env["HOME"])
        seed_profiles(home, platform == "windows-x64")
        before = persistent_state(home, platform)
    except BaseException as error:
        write_case_failure(output, name, error, completed, None, None)
        raise
    try:
        record = await observe(store, child_env)
    except BaseException as error:
        after, snapshot_error = read_persistent(home, platform)
        trace = write_persistent(output, name, before, after, snapshot_error)
        write_case_failure(output, name, error, completed, trace, snapshot_error)
        raise
    after, snapshot_error = read_persistent(home, platform)
    trace = write_persistent(output, name, before, after, snapshot_error)
    record["actual"]["persistentStateTrace"] = trace.name
    # Saved after the reference is added and before the comparison, so the case JSON on disk
    # carries the reference and a mismatch still leaves the record behind.
    Recorder(output).save(record)
    try:
        require(snapshot_error is None,
                f"{name}: the persistent state could not be read again: {snapshot_error}")
        require(before == after, f"{name}: persistent PATH or shell profiles changed")
    except BaseException as error:
        write_case_failure(output, name, error, completed, trace, snapshot_error)
        raise
    return record


def supplied_entries(output: Path) -> list:
    """The only file a parent may place in the raw output directory."""
    entries = sorted(path.name for path in Path(output).iterdir())
    require(entries == [PROBE_OUTPUT],
            f"output must carry only the supplied {PROBE_OUTPUT}: {entries}")
    return entries


def read_probe(output: Path, platform: str, host: Path) -> dict:
    """Validate the installer stage artifact and bind it to the received server assembly."""
    source = output / PROBE_OUTPUT
    require(source.is_file() and source.stat().st_size > 0,
            f"missing installer stage artifact: {source}")
    evidence = json.loads(source.read_text(encoding="utf-8"))
    for key in ("stage", "platform", "serverAssembly", "serverAssemblySha256", "tag", "asset",
                "pinnedSize", "pinnedSha256", "observations"):
        require(key in evidence, f"installer stage artifact lacks '{key}'")
    require(evidence["stage"] == PROBE_STAGE,
            f"unexpected installer stage: {evidence['stage']}")
    require(evidence.get("platform") == platform,
            f"stage platform {evidence.get('platform')} != {platform}")
    assembly = Path(evidence["serverAssembly"]).resolve(strict=True)
    expected = (Path(host).parent / RUNTIME_ASSEMBLY).resolve(strict=True)
    require(assembly == expected, f"stage loaded {assembly}, expected the received {expected}")
    observed = sha256(assembly)
    require(evidence["serverAssemblySha256"] == observed,
            f"stage hash {evidence['serverAssemblySha256']} != {observed}")
    require(isinstance(evidence["pinnedSize"], int) and evidence["pinnedSize"] > 0,
            "no pinned size")
    require(len(evidence["pinnedSha256"]) == 64, "no pinned digest")
    if platform != 'windows-x64':
        channel = evidence.get('localChannel') or {}
        require(channel.get('connected') is True and channel.get('privateDirectories') == 2
                and channel.get('distinctDirectories') is True
                and channel.get('remainingDirectories') == 0,
                'private Unix channel connection, independence or cleanup was not observed')
        require(channel.get('directoryModes') == ['700', '700'],
                f'not every channel directory was private: {channel.get("directoryModes")}')
    scenarios = [row["scenario"] for row in evidence["observations"]]
    require(len(scenarios) == len(set(scenarios)),
            f"stage artifact repeats a scenario row: {scenarios}")
    rows = {row["scenario"]: row for row in evidence["observations"]}
    require(tuple(sorted(rows)) == tuple(sorted(PROBE_SCENARIOS)),
            f"stage scenarios {sorted(rows)} != {list(PROBE_SCENARIOS)}")
    for scenario, row in rows.items():
        require(row["metadataRequests"] == 0, f"stage {scenario}: cold setup queried release metadata")
        require(row["clientBefore"] == row["clientAfter"],
                f"stage {scenario}: the unrelated client file changed")
        require(not [name for name in row["remaining"] if ".netcoredbg-stage-" in name],
                f"stage {scenario}: staged bytes survived: {row['remaining']}")
        require(bool(row["failure"]), f"stage {scenario}: no failure was observed")
        require(row["Message"].strip(), f"stage {scenario}: empty failure message")
    changed = rows["changed-manifest"]
    require(changed["failure"] == "InvalidDataException",
            f"stage changed-manifest: {changed['failure']}")
    require(changed["originalDigest"] == "sha256:" + evidence["pinnedSha256"]
            and changed["suppliedDigest"] == "sha256:" + "0" * 64
            and changed["originalDigest"] != changed["suppliedDigest"] and changed["archiveRequests"] == 0
            and changed["remaining"] == [], f"stage changed-manifest: {changed}")
    wrong = rows["wrong-content"]
    require(wrong["failure"] == "InvalidDataException", f"stage wrong-content: {wrong['failure']}")
    require(wrong["archiveRequests"] == 1 and wrong["bytesRead"] == evidence["pinnedSize"]
            and wrong["remaining"] == [], f"stage wrong-content: {wrong}")
    cancel = rows["cancel-after-write"]
    # Only a cancellation may report this scenario: a validation error would prove the
    # staged acquisition ended for a different reason. Exactly one archive request must
    # have been made: zero would accept a row that never downloaded as partial proof.
    require(cancel["failure"] in CANCELLATION_FAILURES,
            f"stage cancel-after-write: {cancel['failure']} is not a cancellation")
    require(cancel.get("archiveRequests") == 1,
            f"stage cancel-after-write: {cancel.get('archiveRequests')} archive requests")
    require(cancel["stageObserved"] is True
            and 0 < cancel["bytesRead"] < evidence["pinnedSize"]
            and cancel["remaining"] == [], f"stage cancel-after-write: {cancel}")
    occupied = rows["occupied-target"]
    require(occupied["failure"] == "IOException", f"stage occupied-target: {occupied['failure']}")
    require(occupied["remaining"] == ["netcoredbg"]
            and occupied["metadataRequests"] == 0 and occupied["archiveRequests"] == 0
            and occupied["occupiedBefore"] == occupied["occupiedAfter"],
            f"stage occupied-target: {occupied}")
    return {
        "artifact": PROBE_OUTPUT,
        **evidence,
        "serverAssembly": str(assembly),
        "serverAssemblySha256Observed": observed,
        "inputMapping": STAGE_SOURCE["inputMapping"],
        "source": STAGE_SOURCE,
        "outcomes": {scenario: row["failure"] for scenario, row in rows.items()},
    }


async def verify_working_install(working, output, platform, host, project, sdk):
    from .native_install_journey import exchange, installed_intel_companion, private_env

    before_run = working["routes"]["emitted"]
    require(before_run["launchMarkers"] == ["from-tool", "from-profile"] and before_run["remaining"] == [],
            "no prior working installed client")
    store = Path(working["clientStore"])
    work = store.parent
    home = work / "home"
    seed_profiles(home, platform == "windows-x64")
    env = private_env(work, platform, sdk, host, native=True)
    adapter = Path(working["adapter"])
    # The registration runs the apphost, whose host loads this DLL from its own directory.
    server_assembly = Path(host).parent / RUNTIME_ASSEMBLY
    require(server_assembly.is_file(),
            f"the installed client has no {RUNTIME_ASSEMBLY} beside its apphost")

    def state():
        return {"home": snapshot(home), "persistent": persistent_state(home, platform),
                "registration": sha256(store), "apphost": sha256(host),
                "serverAssembly": sha256(server_assembly), "adapter": sha256(adapter)}

    before = state()
    require(before["adapter"] == working["adapterSha256"], "the previously working adapter is not present")
    failure = await run(host, ["--legacy-compat", "setup"], cwd=work,
                        env={**env, "NETCOREDBG_PATH": str(work / "no-such-debugger")}, timeout=120)
    recorder = Recorder(output)
    attempt = recorder.stream("working-rejected", failure)
    expect(failure, 1, "no fallback was selected", "working-rejected")
    after = state()
    (output / "working-state.json").write_text(json.dumps({"before": before, "after": after}, indent=2), encoding="utf-8")
    require(before == after, "rejected setup changed the working install, registration, home or persistent PATH")
    config = json.loads(store.read_bytes())["mcpServers"]["netcoredbg"]
    app = Path(before_run["root"])
    replay = await exchange("working-after-emitted", host, config, Path(working["clientCwd"]), env, app, app,
                            app / project.name, output, native=True, launches=((False, "from-tool"),),
                            expected_adapter=installed_intel_companion(platform, host))
    require(replay["launchMarkers"] == ["from-tool"] and replay["remaining"] == [], "working entry did not recover")
    record = recorder.record(
        "working-after-rejection",
        observed="The same installed client debugged again after rejected setup.",
        request={"store": str(store), "originalTrace": "../AC-046-1/" + before_run["trace"]},
        reference={"priorNativeLaunch": before_run},
        actual={"attempt": attempt, "replay": replay,
                "state": "working-state.json",
                "serverAssembly": str(server_assembly),
                "serverAssemblySha256": before["serverAssembly"]},
    )
    recorder.save(record)
    return record


def exit_codes(record: dict) -> list:
    """Every exit code a case recorded, whatever its shape."""
    actual = record["actual"]
    codes = []
    for key in ("native", "attempts"):
        for entry in (actual.get(key) or {}).values():
            codes.append(entry["code"])
    for key in ("attempt", "cli", "script"):
        entry = actual.get(key)
        if isinstance(entry, dict):
            codes.append(entry["code"])
    return codes


async def capture(root: Path, output: Path, platform: str, host: Path, reference: Path,
                  wheel: Path, project: Path, sdk: Path, *, working: dict) -> dict:
    """Observe AC-046-2 on one platform; raise after retaining partial evidence."""
    admit(platform)
    require(platform in PLATFORMS, f"unknown platform label: {platform}")
    root, output = Path(root), Path(output)
    require(root.is_dir() and not any(root.iterdir()),
            f"root must be a fresh empty directory: {root}")
    require(output.is_dir(), f"output must be a directory: {output}")
    supplied_entries(output)
    host, reference = Path(host).resolve(strict=True), Path(reference).resolve(strict=True)
    wheel, project, sdk = (Path(item).resolve(strict=True) for item in (wheel, project, sdk))
    require(wheel.is_file() and sdk.is_file(), "the wheel and the .NET SDK must be files")
    stage = read_probe(output, platform, host)

    def observe_contract(store, env):
        return case_contract(root, output, platform, host, reference, store, env)

    def observe_debugger(store, env):
        return case_debugger(root, output, platform, host, store, env)

    def observe_bridge(store, env):
        return case_bridge(root, output, platform, host, store, env)

    def observe_collision(store, env):
        return case_collision(root, output, platform, host, store, env)

    def observe_reuse(store, env):
        return case_reuse(root, output, platform, host, store, env)

    def observe_missing(store, env):
        return case_missing(root, output, platform, host, store, env)

    def observe_interrupt(store, env):
        return case_interrupt(root, output, platform, host, store, env)

    def observe_enc(store, env):
        return case_enc(root, output, platform, host, store, env)

    dispatch = {
        "contract": observe_contract,
        "debugger": observe_debugger,
        "bridge": observe_bridge,
        "collision": observe_collision,
        "reuse": observe_reuse,
        "missing": observe_missing,
        "interrupt": observe_interrupt,
        "enc": observe_enc,
    }
    require(tuple(dispatch) == CASES, "case list and dispatch differ")
    records = []
    for name in CASES:
        records.append(await observe_case(root, output, platform, name, dispatch[name], records))

    records.append(await verify_working_install(working, output, platform, host, project, sdk))
    sdk_run = await run(sdk, ["--version"], cwd=root,
                        env=environment(root / "sdk", platform), timeout=120)
    require(sdk_run["code"] == 0, f"the build SDK is unusable: {summary(sdk_run)}")
    Recorder(output).stream("sdk", sdk_run)
    staging = sorted(path.name for path in root.rglob(".netcoredbg-stage-*"))
    require(not staging, f"unclaimed staging directories remain: {staging}")

    by_case = {record["case"]: record for record in records}
    enc_outcome = by_case["enc"]["actual"]["outcome"]
    codes = sorted({code for record in records for code in exit_codes(record)})
    return {
        "observed": (
            f"{platform}: the received host refused unsupported arguments, an invalid explicit "
            f"debugger and an invalid bridge, returning {codes}; a half-written managed "
            f"directory kept its bytes; offline reuse exited 0 against a refusing endpoint; a "
            f"refused public download and a setup stopped at its first connection published "
            f"nothing. EnC: {enc_outcome}. The installer stage observed "
            f"{len(stage['observations'])} faults ({', '.join(stage['outcomes'])}) on the "
            f"received server assembly with no staged bytes remaining. Existing shell profiles and "
            f"persistent PATH were preserved; the previously working emitted entry debugged again after rejected setup."
        ),
        "request": {
            "host": str(host),
            "hostSha256": sha256(host),
            "reference": str(reference),
            "wheel": str(wheel),
            "project": str(project),
            "sdk": str(sdk),
            "sdkVersion": sdk_run["stdout"].strip(),
            "platform": platform,
            "cases": [record["case"] for record in records],
            "caseRequests": {record["case"]: record["request"] for record in records},
        },
        "reference": {
            "releasedCli": str(reference),
            "releasedCliSha256": sha256(reference),
            "releaseCommit": RELEASE,
            "wheelSha256": DIGEST,
            "releasedExitCodes": by_case["contract"]["reference"]["releasedExitCodes"],
            "stage": {key: stage[key] for key in
                      ("stage", "platform", "serverAssembly", "serverAssemblySha256",
                       "serverAssemblySha256Observed", "tag", "asset", "pinnedSize",
                       "pinnedSha256")},
        },
        "actual": {
            "cases": [{"case": record["case"], "observed": record["observed"],
                       "actual": record["actual"]} for record in records],
            "stage": {
                **STAGE_SOURCE,
                "artifact": stage["artifact"],
                "scenarios": [row["scenario"] for row in stage["observations"]],
                "outcomes": stage["outcomes"],
                "observations": stage["observations"],
            },
            "platformOutcomes": {record["case"]: record["actual"].get("outcome", "observed")
                                 for record in records},
            "stagingLeftovers": staging,
            "ownedRoot": str(root),
            "evidence": str(output),
        },
        "ownedCleanup": True,
    }
