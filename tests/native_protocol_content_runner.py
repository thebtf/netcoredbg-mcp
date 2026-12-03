"""Run the installed prompt/resource content diagnostic once on one hosted runner.

This is the only entry point that drives :mod:`tests.native_protocol_content`
against two installed peers. It builds the candidate self-contained from this
checkout (the repository ``NativeBundle.proj`` on Windows, ``dotnet publish`` for
``linux-x64`` on Linux), installs the pinned released wheel into a fresh
environment with :func:`tests.installed_python_reference.install_reference`, hashes
and extracts the candidate package into a fresh install outside the checkout, then
launches each peer alone under private homes, with a verified stock adapter available and
no Python on the candidate's PATH. Only the two installed server children this
module starts are observed and stopped.

The archive is a diagnostic, not a receipt: a read-only content slice can report
its own gaps and still leave the product ``NOT_QUALIFIED``. This module never
prints or writes an ``NCD-043`` ``PRODUCT_WORKS`` receipt or label.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

import psutil

from . import native_protocol_active as active_stage
from . import native_protocol_content as content
from . import native_protocol_negotiation as negotiation
from . import native_protocol_subscriptions as subscriptions
from .installed_python_reference import (
    DIGEST,
    RELEASE,
    WHEEL,
    fetch_wheel,
    install_reference,
    release_counts,
    release_dependencies,
)
from .installed_reference_consumer import PROTOCOL, require

CARD = "NCD-043"
SLICE = "read-only prompt and resource content (AC-043-2 component)"
HOSTS = {"windows-x64": "NetCoreDbg.Mcp.Stateless.exe", "linux-x64": "NetCoreDbg.Mcp.Stateless"}
RIDS = {"windows-x64": "win-x64", "linux-x64": "linux-x64"}
RUNNERS = {"windows-x64": ("Windows", "win32"), "linux-x64": ("Linux", "linux")}
FAMILIES = ("tools", "prompts", "resources", "resourceTemplates")
FIXTURE = b"public class ContentMarker {}\n"
BUILD_TIMEOUT = 2400
SESSION_TIMEOUT = 300
EOF_TIMEOUT = 20
STREAM_LIMIT = 4 * 1024 * 1024
TAIL_BYTES = 4096
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
PYTHON_NAMES = frozenset({"python", "python3", "python.exe", "python3.exe"})


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def save(path: Path, value) -> None:
    data = json.dumps(
        value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")
    require(len(data) <= MAX_ARTIFACT_BYTES, f"{path.name} exceeds the artifact size bound")
    with path.open("xb") as stream:
        stream.write(data + b"\n")


def tail_text(path: Path, limit: int = TAIL_BYTES) -> dict:
    """The bounded end of one captured stream, plus the size it had."""
    require(path.is_file(), f"missing diagnostic stream {path.name}")
    size = path.stat().st_size
    with path.open("rb") as stream:
        stream.seek(max(0, size - limit))
        data = stream.read(limit)
    return {"bytes": size, "tail": data.decode("utf-8", errors="replace")}


def command(argv: list[str], cwd: Path, timeout: int) -> None:
    result = subprocess.run(argv, cwd=cwd, timeout=timeout, capture_output=True)
    if result.returncode != 0:
        output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
        raise ValueError(f"{argv[:2]} failed with {result.returncode}:\n{output[-4000:]}")


# ── admission and owned scratch ──────────────────────────────────────────


def scratch_root(platform_key: str, run_id: int, attempt: int) -> Path:
    """The one scratch directory this run may create and remove."""
    return _runner_temp() / f"ncd-043-content-{platform_key}-{run_id}-{attempt}"


def evidence_root(platform_key: str, run_id: int, attempt: int) -> Path:
    """The archive this run writes; it outlives the scratch so it can be uploaded."""
    return _runner_temp() / f"ncd-043-evidence-{platform_key}-{run_id}-{attempt}"


def _runner_temp() -> Path:
    temp = os.environ.get("RUNNER_TEMP") or ""
    require(bool(temp) and Path(temp).is_dir(), "the runner reports no temporary directory")
    return Path(temp).resolve()


def admission(platform_key: str, checkout: Path, source_sha: str) -> dict:
    """Refuse to run anywhere but an isolated hosted runner at the given source."""
    runner_os, sys_platform = RUNNERS[platform_key]
    require(
        os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted",
        "an isolated GitHub-hosted runner is required",
    )
    require(os.environ.get("RUNNER_OS") == runner_os, f"the runner is not {runner_os}")
    require(os.environ.get("RUNNER_ARCH", "").upper() == "X64", "the runner is not x64")
    require(sys.platform == sys_platform, f"this platform is not {platform_key}")
    require(platform.machine().lower() in {"amd64", "x86_64"}, "the machine is not x86-64")
    head = subprocess.check_output(
        ["git", "rev-parse", "--verify", "HEAD"], cwd=checkout, text=True, encoding="utf-8"
    ).strip()
    require(
        re.fullmatch("[0-9a-f]{40}", source_sha) is not None and head == source_sha,
        "the checkout is not the run source",
    )
    image = ":".join(
        filter(None, (os.environ.get("ImageOS", ""), os.environ.get("ImageVersion", "")))
    )
    require(bool(image), "the runner image is not reported")
    return {
        "card": CARD,
        "platform": platform_key,
        "sourceSha": source_sha,
        "runnerImage": image,
        "runnerOs": runner_os,
        "runnerArch": os.environ["RUNNER_ARCH"],
        "ownedChildren": 2,
    }


# ── candidate package ────────────────────────────────────────────────────


def build(platform_key: str, checkout: Path, scratch: Path) -> Path:
    """Build the self-contained candidate and package it as one hashed ZIP."""
    target = scratch / "bundle"
    require(not target.exists(), "the candidate build output already exists")
    if platform_key == "windows-x64":
        command(
            [
                "dotnet",
                "msbuild",
                "tools/native-bundle/NativeBundle.proj",
                "-restore",
                "-target:Publish",
                "-p:Configuration=Release",
                f"-p:NativeBundleOutput={target}",
                "-nr:false",
            ],
            checkout,
            BUILD_TIMEOUT,
        )
    else:
        command(
            [
                "dotnet",
                "publish",
                "host/NetCoreDbg.Mcp.Stateless/NetCoreDbg.Mcp.Stateless.csproj",
                "-c",
                "Release",
                "-r",
                RIDS[platform_key],
                "--self-contained",
                "true",
                "-p:NativeBundleRuntime=true",
                "-o",
                str(target),
            ],
            checkout,
            BUILD_TIMEOUT,
        )
    host = target / HOSTS[platform_key]
    require(host.is_file(), f"the candidate build produced no {HOSTS[platform_key]}")
    package = scratch / f"netcoredbg-mcp-native-{platform_key}.zip"
    with zipfile.ZipFile(package, "x") as archive:
        for path in sorted(target.rglob("*")):
            if path.is_dir():
                continue
            name = path.relative_to(target).as_posix()
            require("\\" not in name, "the candidate build produced a non-portable member name")
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o100755 if path == host else 0o100644) << 16
            with path.open("rb") as source, archive.open(info, "w") as member:
                shutil.copyfileobj(source, member)
    return package


def stock_adapter(platform_key: str, work: Path) -> Path:
    archive_name, expected, executable = {
        "windows-x64": ("netcoredbg-win64.zip", "3c410a45fa502415203a94fcb88654af65bf8e3dac158a5527a722e7a6b9274a", "netcoredbg.exe"),
        "linux-x64": ("netcoredbg-linux-amd64.tar.gz", "080eb3b2d2152465f599d3b33d1ee6e747794e11cc0a3773ec689f5e5f2c5afa", "netcoredbg"),
    }[platform_key]
    download = work / archive_name
    url = "https://github.com/Samsung/netcoredbg/releases/download/3.2.0-1092/" + archive_name
    with urllib.request.urlopen(url, timeout=90) as response, download.open("xb") as target:
        shutil.copyfileobj(response, target)
    require(sha256(download) == expected, "stock debugger archive digest differs")
    root = work / "stock"
    root.mkdir()
    if platform_key == "windows-x64":
        with zipfile.ZipFile(download) as archive:
            archive.extractall(root)
    else:
        with tarfile.open(download, "r:gz") as archive:
            archive.extractall(root, filter="data")
    found = [path for path in root.rglob(executable) if path.is_file() and os.access(path, os.X_OK)]
    require(len(found) == 1, "the stock archive has no unique executable")
    return found[0]


def unpack(package: Path, root: Path, host: str) -> Path:
    """Extract the hashed package into a fresh install and return its executable."""
    root.mkdir()
    with zipfile.ZipFile(package) as archive:
        for member in archive.infolist():
            path = PurePosixPath(member.filename)
            require(
                not path.is_absolute() and ".." not in path.parts and "\\" not in member.filename,
                "invalid native package path",
            )
            require(
                (member.external_attr >> 16) & 0o170000 != 0o120000,
                "unexpected link in the native package",
            )
        archive.extractall(root)
    executable = root / host
    require(executable.is_file(), f"the extracted install has no {host}")
    if os.name != "nt":
        executable.chmod(0o755)
    return executable


def packaged_host_sha(package: Path, host: str) -> str:
    with zipfile.ZipFile(package) as archive:
        with archive.open(host) as member:
            return hashlib.file_digest(member, "sha256").hexdigest()


# ── peer environment ─────────────────────────────────────────────────────


def environment(workspace: Path, executable: Path, adapter: Path) -> dict:
    """Private homes and a PATH drawn only from the install, the .NET host and the system."""
    env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
    env.update(
        dict.fromkeys(
            ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "TMPDIR"),
            str(workspace),
        )
    )
    path = [str(executable.parent)]
    host = dotnet_host()
    if host is not None:
        path.append(str(host.parent))
    if os.name == "nt":
        path.append(str(Path(env["SystemRoot"]) / "System32"))
    env.update(
        PATH=os.pathsep.join(path),
        NETCOREDBG_PATH=str(adapter),
        PYTHONUTF8="1",
        PYTHONNOUSERSITE="1",
    )
    for name in ("DOTNET_ROOT", "DOTNET_ROOT_X64"):
        if name in os.environ:
            env[name] = os.environ[name]
    return env


def dotnet_host() -> Path | None:
    """The .NET host this runner installed, so a framework-dependent target can launch."""
    found = shutil.which("dotnet")
    return Path(found).resolve() if found else None


def require_no_python(env: dict) -> list[str]:
    """Refuse a candidate PATH that would expose an interpreter to the native host."""
    directories = [directory for directory in env["PATH"].split(os.pathsep) if Path(directory).is_dir()]
    found = sorted(
        str(Path(directory) / entry)
        for directory in directories
        for entry in os.listdir(directory)
        if entry.casefold() in PYTHON_NAMES
    )
    require(not found, f"the candidate PATH exposes Python: {found}")
    return directories


# ── one installed peer ───────────────────────────────────────────────────


async def capture(
    executable: Path,
    arguments: list[str],
    fixture: Path,
    workspace: Path,
    env: dict,
    stderr: Path,
    evidence: Path,
    active: dict | None = None,
) -> dict:
    """Record a whole content capture from one installed peer over its own frames.

    ``evidence`` is where a failed capture leaves the wire it already recorded, so
    a refusal or a crash stays diagnosable instead of becoming one error string.

    ``active`` is the prepared owned console fixture. When it is supplied, the
    active stage runs *after* the read-only content capture on the same
    connection, so idle evidence is already recorded and its own claim about a
    debugger never covers this stage's launch.
    """
    workspace.mkdir(parents=True)
    command_line = [str(executable), *arguments, "--project", str(fixture)]
    with stderr.open("wb") as diagnostics:
        process = await asyncio.create_subprocess_exec(
            *command_line,
            cwd=workspace,
            env=env,
            stdin=-1,
            stdout=-1,
            stderr=diagnostics,
            limit=STREAM_LIMIT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        owner = psutil.Process(process.pid)
        observed = {owner}
        failure = None
        wire = subscriptions.NotificationWire(process)
        try:
            async with asyncio.timeout(SESSION_TIMEOUT):
                init = await wire.request(
                    "initialize",
                    {
                        "protocolVersion": PROTOCOL,
                        "clientInfo": {"name": "content-diagnostic", "version": "1"},
                        "capabilities": {},
                    },
                )
                require(
                    init.get("protocolVersion") == PROTOCOL,
                    f"protocol negotiation returned {init.get('protocolVersion')!r}",
                )
                await wire.send(method="notifications/initialized", params={})
                live = await subscriptions.capture(wire, fixture / "Marker.cs")
                idle = subscriptions.summarize(live, wire.frames, fixture / "Marker.cs")
                save(evidence.with_name(executable.name + "-subscriptions.json"), {
                    "capture": live, "frames": wire.frames, "observed": idle,
                })
                catalog = {"initialize": init, "order": {}, "pages": {}}
                for method, field, key in content.FAMILIES:
                    (
                        catalog[field],
                        catalog["order"][field],
                        catalog["pages"][field],
                    ) = await wire.catalog(method, field, key)
                supplied = {
                    "prompts": catalog["prompts"],
                    "resources": catalog["resources"],
                    "resourceTemplates": {uri: {"uriTemplate": uri} for uri in catalog["order"]["resourceTemplates"]},
                    "tools": catalog["tools"],
                }
                record = await content.capture(wire, supplied)
                binding = content.verify_capture(record, wire.exchanges)
                idle_children = sorted(child.name() for child in owner.children(recursive=True))
                stage = None
                if active is not None:
                    stage = await active_stage.observe(wire, active)
                    save(evidence.with_name(executable.name + "-active.json"), {
                        "capture": stage,
                        "deliveries": stage.get("deliveries"),
                        "unbound": stage.get("unbound"),
                        "afterUnsubscribe": stage.get("afterUnsubscribe"),
                        "binding": stage.get("binding"),
                        "cleanup": stage.get("cleanup"),
                    })
                observed.update(owner.children(recursive=True))
                children = sorted(child.name() for child in observed if child.pid != owner.pid)
                stdin, stdout = process.stdin, process.stdout
                if stdin is None or stdout is None:
                    raise ValueError("missing stdio pipes")
                stdin.close()
                await stdin.wait_closed()
                residue = await asyncio.wait_for(stdout.read(TAIL_BYTES), EOF_TIMEOUT)
                require(
                    stdout.at_eof(),
                    "the peer wrote more stdout after the content capture; the residue bound was hit",
                )
                code = await asyncio.wait_for(process.wait(), EOF_TIMEOUT)
                _, alive = await asyncio.to_thread(psutil.wait_procs, observed, timeout=5)
                require(
                    not residue.strip() and code == 0 and not alive,
                    f"unclean EOF: residue={residue[:200]!r} code={code} alive={len(alive)}",
                )
        except BaseException as error:
            failure = failure_record(executable.name, error, wire, stderr, observed, owner)
            raise
        finally:
            if owner.is_running():
                observed.update(owner.children(recursive=True))
            killed = []
            try:
                for child in observed:
                    try:
                        if child.is_running():
                            child.kill()
                            killed.append(child.pid)
                    except psutil.NoSuchProcess:
                        pass
                await asyncio.wait_for(process.wait(), EOF_TIMEOUT)
            finally:
                if failure is not None:
                    _, alive = await asyncio.to_thread(psutil.wait_procs, observed, timeout=5)
                    failure["eof"].update(forced=bool(killed), signalled=killed, remaining=[p.pid for p in alive], exit_code=process.returncode)
                    save(evidence, failure)
    require((fixture / "Marker.cs").read_bytes() == FIXTURE, "the owned fixture changed during the run")
    return {
        "command": command_line,
        "arguments": arguments,
        "protocol": init["protocolVersion"],
        "catalog": catalog,
        "subscriptions": idle,
        "capture": record,
        "binding": binding,
        "active": stage,
        "exchanges": wire.exchanges,
        "frames": wire.frames,
        "eof": {
            "exit_code": code,
            "remaining_observed_processes": len(alive),
            "stdout_residue": residue.decode("utf-8", errors="replace"),
            "forced": False,
            "natural": True,
        },
        "idleChildren": {
            "names": idle_children,
            "debuggerStarted": any(name.startswith("netcoredbg") for name in idle_children),
        },
        "children": {
            "count": len(children),
            "names": children,
            "debuggerStarted": any(name.startswith("netcoredbg") for name in children),
        },
    }


def failure_record(label, error, wire, stderr, observed, owner) -> dict:
    """Keep the wire a failed side already recorded, so a gap stays diagnosable."""
    if owner.is_running():
        observed.update(owner.children(recursive=True))
    return {
        "label": label,
        "error": f"{type(error).__name__}: {error}",
        "exchanges": list(getattr(wire, "exchanges", [])),
        "frames": list(getattr(wire, "frames", []) or []),
        "observedProcesses": sorted(child.pid for child in observed),
        "streams": {"stderr": tail_text(stderr)},
        "eof": {"natural": False, "forced": None},
    }


def verify_frames(side: dict, label: str) -> dict:
    """Rebuild every stored exchange from the peer's own recorded frame text.

    This does not trust the stored exchanges. It re-parses the stdio lines and
    requires each stored request and reply to be byte-equal to the frame the peer
    actually saw, so a record edited behind the wire cannot survive it, and a frame
    the peer never recorded cannot be cited.
    """
    sent, received = {}, {}
    client_notifications: list[str] = []
    server_requests: list[str] = []
    server_messages = 0
    for frame in side["frames"]:
        direction, text = frame["direction"], frame["text"]
        require(direction in ("sent", "received"), f"{label} frame has an unknown direction")
        require(
            text.endswith("\n") and len(text.encode("utf-8")) <= STREAM_LIMIT,
            f"{label} frame is not a bounded line",
        )
        message = json.loads(text)
        require(message.get("jsonrpc") == "2.0", f"{label} frame is not JSON-RPC")
        key = message.get("id")
        if key is None:
            require("method" in message, f"{label} frame has neither id nor method")
            if direction == "sent":
                client_notifications.append(message["method"])
            else:
                server_messages += 1
            continue
        require(type(key) is int, f"{label} frame has no integer request id")
        if direction == "received" and "method" in message:
            server_requests.append(message["method"])
            continue
        table = sent if direction == "sent" else received
        require(key not in table, f"{label} frames repeat request id {key}")
        if direction == "sent":
            require("method" in message, f"{label} request frame has no method")
        else:
            require(
                ("result" in message) != ("error" in message),
                f"{label} reply has no single outcome",
            )
        table[key] = message
    require(bool(sent) and sent.keys() == received.keys(), f"{label} frames pair no request")
    require(
        client_notifications.count("notifications/initialized") == 1,
        f"{label} did not send exactly one initialized notification",
    )
    for exchange in side["exchanges"]:
        key = exchange["request"].get("id")
        require(key in sent and key in received, f"{label} stored exchange {key} has no frame")
        require(
            content.encoded(sent[key]) == content.encoded(exchange["request"]),
            f"{label} request {key} is not the frame text the peer saw",
        )
        require(
            content.encoded(received[key]) == content.encoded(exchange["response"]),
            f"{label} reply {key} is not the frame text the peer saw",
        )
    return {
        "requests": len(sent),
        "replies": len(received),
        "clientNotifications": client_notifications,
        "serverRequests": server_requests,
        "serverMessages": server_messages,
    }


# ── comparison ───────────────────────────────────────────────────────────


def differences(report: dict) -> dict:
    """The meaningful differences this slice reports, all read from the report.

    A resource refused by *both* installed peers is a shared idle characteristic,
    not a candidate regression, so it is named apart from a one-sided refusal. It
    remains an observed refusal, not an observation of live thread data.
    """
    references = report["references"]
    refused = [row for row in report["resources"] if row["error"] is not None]
    return {
        "findings": list(report["findings"]),
        "blockingReferences": list(references["blocking"]),
        "releasedUnresolved": sorted(references["released_unresolved"]),
        "candidateRegressions": sorted(references["candidate_regressions"]),
        "candidateNewReferences": sorted(references["candidate_new_references"]),
        "candidateOnlyReferences": sorted(references["candidate_only"]),
        "noticeAlteredPrefixLengths": list(report["notice"]["altered_prefix_lengths"]),
        "promptsNeverAnswered": [row["key"] for row in report["prompts"] if not row["present"]],
        "promptsBodyDiffering": [
            row["key"] for row in report["prompts"] if row["present"] and not row["body_match"]
        ],
        "resourcesNeverAnswered": [
            row["uri"] for row in report["resources"] if not row["present"]
        ],
        "resourcesRefusedBothSides": {
            row["uri"]: row["error"]
            for row in refused
            if row["error"]["reference"] is not None and row["error"]["candidate"] is not None
        },
        "resourcesRefusedOneSide": {
            row["uri"]: row["error"]
            for row in refused
            if (row["error"]["reference"] is None) != (row["error"]["candidate"] is None)
        },
        "resourcesValueDiffering": [
            row["uri"]
            for row in report["resources"]
            if row["present"] and row["error"] is None and not row["value_match"]
        ],
    }


def gap_summary(stamp: dict, hashes: dict, error: Exception) -> dict:
    """A run that stopped before comparison still records what it reached and why.

    A refused or crashed side is a real gap in this slice, so it is archived as a
    diagnostic with no product claim rather than presented as an incomplete pass.
    """
    return {
        "card": CARD,
        "slice": SLICE,
        "platform": stamp["platform"],
        "sourceSha": stamp["sourceSha"],
        "runnerImage": stamp["runnerImage"],
        "runId": stamp["runId"],
        "attempt": stamp["attempt"],
        "contentComplete": False,
        "productStatus": "NOT_QUALIFIED",
        "receipt": None,
        "receiptNote": (
            "The diagnostic stopped before comparison; this archive records the gap and "
            "issues no receipt or label for NCD-043."
        ),
        "gap": {"error": f"{type(error).__name__}: {error}"},
        "hashes": hashes,
        "protocol": PROTOCOL,
        "limits": list(content.LIMITATIONS),
    }


def summarize(stamp: dict, hashes: dict, counts: dict, report: dict, frames: dict) -> dict:
    return {
        "card": CARD,
        "slice": SLICE,
        "platform": stamp["platform"],
        "sourceSha": stamp["sourceSha"],
        "runnerImage": stamp["runnerImage"],
        "runId": stamp["runId"],
        "attempt": stamp["attempt"],
        "contentComplete": report["complete"],
        "productStatus": "NOT_QUALIFIED",
        "receipt": None,
        "receiptNote": (
            "This read-only content slice archives its own gaps as a diagnostic; it issues no "
            "product-works receipt or label for NCD-043, and it does not qualify the product."
        ),
        "counts": counts,
        "report": content.report_summary(report),
        "differences": differences(report),
        "hashes": hashes,
        "frames": frames,
        "protocol": PROTOCOL,
        "limits": list(content.LIMITATIONS),
    }


# ── run ──────────────────────────────────────────────────────────────────


def run(args: argparse.Namespace, checkout: Path) -> dict:
    scratch = scratch_root(args.platform, args.run_id, args.attempt)
    output = evidence_root(args.platform, args.run_id, args.attempt)
    require(not scratch.exists(), f"this run's scratch already exists: {scratch}")
    require(not output.exists(), f"this run's evidence already exists: {output}")
    scratch.mkdir()
    try:
        return run_owned(args, checkout, scratch, output)
    finally:
        shutil.rmtree(scratch)


def run_owned(args, checkout, scratch, output):
    work = scratch / "work"
    work.mkdir()
    output.mkdir()
    (output / "raw").mkdir()

    package = build(args.platform, checkout, work)
    host = HOSTS[args.platform]
    executable = unpack(package, work / "install", host)
    require(
        sha256(executable) == packaged_host_sha(package, host),
        "the extracted host differs from the packaged bytes",
    )
    wheel = fetch_wheel(work)
    requirements = release_dependencies(work)
    python, reference = install_reference(work / "reference", wheel, requirements)
    require(python.is_file(), "the reference environment has no interpreter")
    require(reference.is_file(), "the reference install produced no released server")

    adapter = stock_adapter(args.platform, work)
    fixture = work / "fixture"
    fixture.mkdir()
    (fixture / "Marker.cs").write_bytes(FIXTURE)
    (work / "logs").mkdir()
    active = active_stage.prepare(checkout, work / "active")
    require(
        Path(active["program"]).is_relative_to(work),
        "the owned active target must be built inside this run's scratch",
    )

    hashes = {
        "sourceSha": args.source_sha,
        "packageSha256": sha256(package),
        "hostSha256": sha256(executable),
        "wheelSha256": sha256(wheel),
        "wheelName": WHEEL,
        "referenceCommit": RELEASE,
        "hostName": host,
        "rid": RIDS[args.platform],
        "referenceInterpreter": subprocess.check_output([str(python), "-I", "-c", "import platform; print(platform.python_version())"], text=True, timeout=20).strip(),
        "stockAdapterSha256": sha256(adapter),
        "activeFixture": active["sources"],
        "activeProgramSha256": active["programSha256"],
        "activeBreakpointLine": active["breakpointLine"],
    }
    require(hashes["wheelSha256"] == DIGEST, "the installed wheel is not the pinned release")

    sides = {
        "reference": (reference, [], work / "run" / "reference"),
        "candidate": (executable, ["--legacy-compat"], work / "run" / "candidate"),
    }
    try:
        recorded, frames = capture_sides(sides, fixture, adapter, work, output, checkout, active)
    except Exception as error:
        try:
            save(output / "summary.json", gap_summary(args.stamp, hashes, error))
        except ValueError:
            pass
        raise
    return compare_sides(args.stamp, hashes, recorded, frames, output)


def capture_sides(sides, fixture, adapter, work, output, checkout, active=None):
    """Drive both installed peers; a failure leaves its own gap archive and re-raises."""
    recorded, frames = {}, {}
    for label, (peer, arguments, workspace) in sides.items():
        require(
            not workspace.is_relative_to(checkout),
            f"the {label} peer must run outside the checkout",
        )
        env = environment(workspace, peer, adapter)
        path = require_no_python(env) if label == "candidate" else env["PATH"].split(os.pathsep)
        stderr = work / "logs" / f"{label}.stderr"
        probe = work / "negotiation" / label
        neg = asyncio.run(negotiation.capture(peer, arguments, probe, environment(probe, peer, adapter)))
        save(output / "raw" / f"{label}-negotiation.json", neg)
        recorded[label] = asyncio.run(
            capture(
                peer, arguments, fixture, workspace, env, stderr,
                output / "raw" / f"{label}-failure.json", active,
            )
        )
        frames[label] = verify_frames(recorded[label], label)
        require(
            not recorded[label]["idleChildren"]["debuggerStarted"],
            f"the {label} peer started a debugger; idle content data must not need one",
        )
        recorded[label]["environment"] = {
            "home": str(workspace),
            "path": path,
            "installed": str(peer.parent),
            "debugger": {
                "configured": adapter.name,
                "sha256": sha256(adapter),
                "launched": recorded[label]["children"]["debuggerStarted"],
            },
            "streams": {"stderr": tail_text(stderr)},
        }
        save(output / "raw" / f"{label}.json", recorded[label])
    return recorded, frames


def compare_sides(stamp, hashes, recorded, frames, output):
    counts = {
        label: {family: len(side["catalog"][family]) for family in FAMILIES}
        for label, side in recorded.items()
    }
    released = release_counts(recorded["reference"]["catalog"])
    require(
        counts["reference"] == released,
        f"the installed reference is not the pinned release catalog: {counts['reference']}",
    )
    report = content.compare(recorded["reference"]["capture"], recorded["candidate"]["capture"])
    save(output / "comparison.json", report)
    summary = summarize(stamp, hashes, counts, report, frames)
    summary["subscriptions"] = {side: row["subscriptions"] for side, row in recorded.items()}
    active = active_stage.compare(
        recorded["reference"]["active"] or {}, recorded["candidate"]["active"] or {}
    )
    save(output / "active.json", active)
    summary["active"] = active
    save(output / "summary.json", summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=sorted(HOSTS), required=True)
    parser.add_argument("--source-sha")
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    args = parser.parse_args()

    require(args.run_id > 0 and args.attempt > 0, "missing run identity")
    require(bool(args.source_sha), "--source-sha is required to run the diagnostic")
    checkout = Path(__file__).resolve().parent.parent
    stamp = admission(args.platform, checkout, args.source_sha)
    stamp.update(runId=args.run_id, attempt=args.attempt)
    args.stamp = stamp
    require(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp"
            and os.environ.get("GITHUB_SHA") == args.source_sha
            and os.environ.get("GITHUB_RUN_ID") == str(args.run_id) and os.environ.get("GITHUB_RUN_ATTEMPT") == str(args.attempt),
            "the diagnostic must belong to this repository and hosted attempt")
    summary = run(args, checkout)

    print(
        "NCD-043 CONTENT DIAGNOSTIC "
        + json.dumps(
            {
                "platform": summary["platform"],
                "sourceSha": summary["sourceSha"],
                "runnerImage": summary["runnerImage"],
                "packageSha256": summary["hashes"]["packageSha256"],
                "hostSha256": summary["hashes"]["hostSha256"],
                "wheelSha256": summary["hashes"]["wheelSha256"],
                "contentComplete": summary["contentComplete"],
                "productStatus": summary["productStatus"],
                "receipt": summary["receipt"],
                "counts": summary["counts"],
                "findings": summary["differences"]["findings"],
            },
            separators=(",", ":"),
        )
    )
    print(f"Archive: {evidence_root(args.platform, args.run_id, args.attempt)}")


if __name__ == "__main__":
    main()
