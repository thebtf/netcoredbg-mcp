"""Join NCD-047 profile evidence against one independently verified candidate.

The packager supplies the registration after verifying the package upload and installed
bytes. The caller supplies the hosted job and immutable upload metadata independently
of the observation ZIP. The offline judge still owns acceptance and receipt verification.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath, PureWindowsPath
from types import SimpleNamespace
from zipfile import Path as ZipPath

from . import native_assembled_profiles as indexed
from .native_assembled_profiles import FamilyUpload as FamilyUpload

FAMILIES = {
    "windows-x64": frozenset(("debugger", "ui", "smoke")),
    **{p: frozenset(("debugger", "posix")) for p in indexed.PLATFORMS if p != "windows-x64"},
}
RESTRICTIONS = frozenset(("PAIRED_ACTIVE_GUARD_OBSERVED", "PAIRED_PLATFORM_REFUSALS_OBSERVED"))
STAMP = (*indexed.STAMP, "packageArtifact", "packageFile")


def _context(registration, uploads, current, diagnostic):
    indexed.check_registration(registration)
    indexed.check_header(registration, {key: current[key] for key in STAMP}, "selected candidate")
    platform = registration["platform"]
    families = {upload.family for upload in uploads}
    indexed.need(
        len(families) == len(uploads) and families <= FAMILIES[platform],
        "duplicate or inapplicable profile family",
    )
    indexed.need(not diagnostic or len(uploads) == 1, "grade each diagnostic original separately")
    jobs = {registration["producerJobId"], *(u.job.get("id") for u in uploads)}
    artifacts = {registration["packageArtifactId"], *(u.artifact_id for u in uploads)}
    indexed.need(
        len(jobs) == len(artifacts) == len(uploads) + 1,
        "duplicate or swapped producer/observer job or artifact",
    )


def _observer(upload, registration, diagnostic):
    if upload.family != "posix":
        return indexed.observer_stamp(upload, registration, current=not diagnostic)
    platform, job = registration["platform"], upload.job
    job_name = "Installed client" if diagnostic else "Installed behavior"
    indexed.need(
        job.get("name") == f"{job_name} / {platform}"
        and job.get("status") == "completed"
        and (
            job.get("conclusion") == "success" or diagnostic and job.get("conclusion") == "failure"
        )
        and all(indexed.positive(job.get(key)) for key in ("id", "run_id", "run_attempt"))
        and indexed.positive(upload.artifact_id)
        and indexed.hex_digest(upload.archive_sha256)
        and indexed.hex_digest(job.get("head_sha"), 40),
        "invalid observer metadata",
    )
    suffix = f"{platform}-{job['run_id']}-{job['run_attempt']}"
    observer = dict(
        card=indexed.CARD,
        platform=platform,
        sourceSha=job["head_sha"],
        runId=job["run_id"],
        attempt=job["run_attempt"],
        packageArtifact=f"package-NCD-047-{suffix}",
        packageFile=registration["packageFile"],
    )
    if not diagnostic:
        indexed.check_header(
            observer, {key: registration[key] for key in STAMP}, "current observer"
        )
    prefix = "diagnostic-install" if diagnostic else "profiles-behavior"
    indexed.need(
        upload.artifact_name == f"{prefix}-NCD-047-{suffix}", "wrong upload name or evidence mode"
    )
    return observer


def _bind_install(inputs, registration, observer, job_id):
    indexed.check_header(
        inputs, {key: registration[key] for key in indexed.REGISTRATION}, "candidate registration"
    )
    indexed.check_header(
        inputs, {"observer": observer, "jobId": job_id}, "installed observation owner"
    )
    platform = registration["platform"]
    windows = platform == "windows-x64"
    path = PureWindowsPath if windows else PurePosixPath
    host = path(inputs["host"])
    image = indexed.HOST if windows else indexed.HOST.removesuffix(".exe")
    indexed.need(
        host.is_absolute()
        and host.name == image
        and path(inputs["server"]) == host.with_name(indexed.SERVER)
        and path(inputs["package"]).name == registration["packageFile"],
        "substituted installed entry or package path",
    )


def _pointer(upload, archive, members):
    return {
        "artifactId": upload.artifact_id,
        "artifact": upload.artifact_name,
        "archiveSha256": upload.archive_sha256,
        "observer": {
            "jobId": upload.job["id"],
            "sourceSha": upload.job["head_sha"],
            "runId": upload.job["run_id"],
            "attempt": upload.job["run_attempt"],
        },
        "members": {name: archive.digests[name] for name in sorted(members)},
    }


def _ui_wires(archive, root):
    wires = {"candidate": defaultdict(list), "reference": defaultdict(list)}
    for member in archive.entries:
        if not member.startswith(root + "/") or not member.endswith(("-wire.json", "/frames.json")):
            continue
        labels = member.replace("/", "-").split("-")
        sides = wires.keys() & set(labels)
        if len(sides) != 1:
            continue
        (side,) = sides
        pending, sent = {}, set()
        for direction, message in archive.wire(member):
            ident = message.get("id")
            if direction == "sent" and message.get("method") == "tools/call":
                indexed.need(
                    type(ident) is int and ident not in sent, f"duplicate UI request: {member}"
                )
                sent.add(ident)
                pending[ident] = message
            if direction == "received" and ident in sent and "method" not in message:
                request = pending.pop(ident, None)
                indexed.need(
                    request is not None and indexed.exchange_matches(request, message),
                    f"wrong or duplicate UI reply: {member}",
                )
                if "result" in message and message["result"].get("isError", False) is False:
                    wires[side][request["params"]["name"]].append((member, request, message))
    return wires


class _ReplayPath(ZipPath):
    def relative_to(self, other):
        return PurePosixPath(self.at).relative_to(other.at)

    def stat(self):
        return SimpleNamespace(st_size=self.root.getinfo(self.at).file_size)


async def _framework_cell(archive, prefix, fixture, directory, framework, side, profile, *, front,
                          entry, debugger, runtime):
    from . import native_window_life_qualification as life
    from .native_grid_qualification import require_process

    def original(suffix):
        return archive.json(f"{prefix}-{suffix}")

    def witnesses(kind):
        raw = archive.read(f"{prefix}-{kind}-witnesses.jsonl")
        return [indexed.decode(line) for line in raw.splitlines()]

    frames = original("wire.json")
    replay = life.FrameworkReplay(life.wire_pairs(frames), witnesses("fixture"), witnesses("decoy"))
    try:
        recorder, (pid, birth, _), decoy = await life.framework_journey(
            replay, fixture, directory, framework, side, profile, front=front,
        )
        await replay.finish()
    except IndexError as error:
        raise ValueError(f"incomplete framework MCP exchanges: {prefix}") from error
    proof = original("processes.json")
    indexed.need(life.drained(proof), f"framework peer or decoy did not drain: {prefix}")
    peer, foreign = proof["peer"], proof["decoy"]
    require_process(peer, peer["pid"], entry)
    debugger_pids = {row["pid"] for row in peer["inventory"] if PureWindowsPath(row["imagePath"]) == debugger}
    apphost = fixture.with_suffix(".exe")
    receivers = [row for row in peer["inventory"] if row["pid"] == pid]
    indexed.need(
        len(receivers) == 1 and PureWindowsPath(receivers[0]["imagePath"]) in (apphost, runtime)
        and foreign["pid"] == decoy["pid"] != pid,
        f"wrong framework receiver or decoy process: {prefix}",
    )
    require_process(peer, pid, receivers[0]["imagePath"], birth_ticks=birth, parents=debugger_pids)
    require_process(foreign, decoy["pid"], apphost, birth_ticks=decoy["processStartTicks"])
    life.check_equal(original("retirement.json"), {"receiverOwner": 0, "decoyOwner": 0}, "framework HWND retirement")
    if front and side == "candidate":
        facts = recorder.rows["tool:" + life.FRONT[0]]["facts"]
        stderr = archive.read(f"{prefix}-peer.stderr").decode("utf-8", errors="replace")
        life.check_equal(life.native_receipt(frames, stderr, facts), original("foreground-execution.json"),
                         "original framework foreground dispatch receipt")
    return recorder


def _replay_window_life(archive, folder, bound, prepared):
    from . import native_window_life_qualification as life

    stamp = dict(archive.json("window-life/raw/reads/identity.json"))
    indexed.check_header(stamp, {**bound, "journey": "reads"}, "window-life origin")
    del stamp["journey"]
    maintained = archive.json("window-life/raw/foreground/identity.json")["activeReference"]
    cells = asyncio.run(_replay_frameworks(archive, stamp, maintained, prepared))
    return life._prepared_groups(folder, stamp, maintained, framework_cells=cells)


async def _replay_frameworks(archive, stamp, maintained, prepared):
    from . import native_window_life_qualification as life

    runtime = PureWindowsPath(prepared["fixtureRuntime"]["path"])
    work = runtime.parent.parent / "window-life"
    cells = {profile: {} for profile in life.BACKENDS}
    for stage, tools in life.FRAMEWORK_JOURNEYS.items():
        front = tools == life.FRONT
        for framework in life.FRAMEWORK_FIXTURES:
            raw = f"raw/{stage}/{framework}"
            fixture = prepared["fixtures"][framework]
            identity = {**stamp, "journey": stage, "framework": framework,
                        "fixture": fixture, "fixtureSha256": fixture["dllSha256"]}
            if front:
                identity["activeReference"] = maintained
            indexed.check_header(archive.json(f"window-life/{raw}/identity.json"), identity,
                                 "framework window origin")
            for profile in life.BACKENDS:
                host = prepared["profiles"][profile]["host"]
                candidate = life._cell_label(profile, "candidate", framework)
                setup = archive.json(f"window-life/{raw}/{candidate}-setup.json")["mcpServers"]["netcoredbg"]
                indexed.check_header(setup, {"command": host}, "framework candidate setup")
                debugger = PureWindowsPath(setup["env"]["NETCOREDBG_PATH"])
                entry = maintained["entry"] if front else prepared["wheel"]["entry"]
                recorders, locators = {}, {}
                for field, side, executable in (("reference", "reference", entry), ("actual", "candidate", host)):
                    label = life._cell_label(profile, side, framework)
                    prefix = f"{raw}/{label}"
                    recorders[field] = await _framework_cell(
                        archive, f"window-life/{prefix}", PureWindowsPath(fixture["dll"]),
                        work / stage / label / "fixture", framework, side, profile,
                        front=front, entry=executable, debugger=debugger, runtime=runtime,
                    )
                    locators[field] = {name: f"{prefix}-{suffix}" for name, suffix in (
                        ("wire", "wire.json"), ("fixture", "fixture-witnesses.jsonl"),
                        ("decoy", "decoy-witnesses.jsonl"), ("processes", "processes.json"),
                        ("retirement", "retirement.json"),
                        *((('dispatch', 'foreground-execution.json'),) if front and side == "candidate" else ()),
                    )}
                reference, actual = recorders["reference"], recorders["actual"]
                if front:
                    comparison = life.compare_foreground(reference, actual)
                    rows = {"tool:" + life.FRONT[0]: [{
                        "framework": framework,
                        "observed": "maintained foreground restored and activated the independently observed original HWND",
                        **{field: {"calls": comparison[side]["raw"], "facts": comparison[side]["facts"]}
                           for field, side in (("reference", "maintained"), ("actual", "candidate"))},
                    }]}
                else:
                    rows = life._compare_framework_controls(reference, actual, tools, profile)
                for key, records in rows.items():
                    operation = key.removeprefix("tool:").partition("/")[0]
                    for row in records:
                        row["expectation"] = (life.SELECTED_CLOSE_EXPECTATION if key == life.SELECTED_MODAL_CLOSE else
                                              life.FRAMEWORK_CASES[(framework, profile, stage, operation)])
                        for field in locators:
                            row[field]["receiver"] = locators[field]
                life.check_equal(rows, archive.json(f"window-life/{raw}/{profile}-comparison.json"),
                                 f"framework comparison vs receiver replay: {framework}/{profile}/{stage}")
                cells[profile][f"{stage}/{framework}"] = rows
    return cells


def _replay_windows_root(archive, root, bound, *, diagnostic=False):
    import hashlib

    members = {name for name in archive.entries if name.startswith(root + "/")}
    indexed.need(
        sum(archive.entries[name].file_size for name in members) <= indexed.ARCHIVE_LIMIT,
        f"Windows original tree exceeds archive budget: {root}",
    )
    folder = _ReplayPath(archive.zip, root + "/")
    prepared = archive.json("prepared-pair.json")
    package_members = prepared["package"]["members"]
    if root == "clipboard":
        from .native_ui_text_clipboard_qualification import RAW, replay_prepared_text_clipboard

        stamp = archive.json(f"{root}/{RAW}/identity.json")
        indexed.check_header(stamp, {**bound, "members": prepared["package"]["members"]},
                             "text and clipboard origin")
        groups = replay_prepared_text_clipboard(folder, stamp)
    elif root == "monitor":
        from .native_monitor_receipt import Capture, replay_groups, verify_runtime

        class ArchiveCapture(Capture):
            require_focus_diff = not diagnostic

            def bounded(self, path):
                entry = archive.entries.get(path.at)
                indexed.need(
                    entry and 0 < entry.file_size <= indexed.MEMBER_LIMIT,
                    f"missing or oversized monitor original: {path.at}",
                )
                self.budget[0] -= entry.file_size
                indexed.need(self.budget[0] >= 0, "monitor originals exceed replay budget")
                return path

        stamp = archive.json(f"{root}/identity.json")
        indexed.check_header(stamp, {**bound, "packageMembers": prepared["package"]["members"]},
                             "monitor origin")
        capture = ArchiveCapture(folder, stamp, expected_card="NCD-006")
        groups = replay_groups(capture)
        verify_runtime(capture)
    elif root == "raster":
        from .native_raster_receipt import replay_prepared_raster

        stamp = archive.json(f"{root}/raw/identity.json")
        indexed.check_header(
            stamp,
            {
                **bound,
                "hostSha256": package_members[indexed.HOST],
                "bridgeSha256": package_members[indexed.BRIDGE],
            },
            "raster origin",
        )
        displays = archive.json(f"{root}/raw/displays.json")
        groups = replay_prepared_raster(folder, stamp, displays)
    elif root == "keyboard":
        from .native_keyboard_qualification import paired_groups

        stamp = archive.json("keyboard/keyboard/raw/editor-primary/identity.json")
        indexed.check_header(stamp, {
            **bound, "hostSha256": package_members[indexed.HOST],
            "installations": {name: {"host": cell["host"], "bridge": cell["bridge"]}
                              for name, cell in prepared["profiles"].items()},
            "packageMembers": {key: value for key, value in package_members.items()
                               if key != indexed.HOST},
            "releasedEntry": prepared["wheel"]["entry"],
            "releasedEntrySha256": prepared["wheel"]["entrySha256"],
            "releasedBridge": prepared["referenceBridge"]["path"],
            "releasedBridgeSha256": prepared["referenceBridge"]["sha256"],
        }, "keyboard origin")
        groups = paired_groups(folder / "keyboard", stamp, relative_to=folder)
    elif root == "grid-dialog":
        from .native_grid_qualification import PAIRED_RAW, records

        stamp = archive.json(f"{root}/{PAIRED_RAW}/reads/identity.json")
        primary = prepared["profiles"]["primary"]
        indexed.check_header(stamp, {
            **bound, "hostSha256": package_members[indexed.HOST],
            "packageMembers": package_members,
            "installedHost": primary["host"], "installedBridge": primary["bridge"],
            "referenceCommit": indexed.RELEASE, "wheelSha256": indexed.WHEEL_SHA,
            "referenceEntry": prepared["wheel"]["entry"],
            "referenceEntrySha256": prepared["wheel"]["entrySha256"],
            "referenceBridge": prepared["referenceBridge"]["path"],
            "referenceBridgeSha256": prepared["referenceBridge"]["sha256"],
        }, "Grid and dialog origin")
        groups = {root: records(folder, stamp, prepared=True).values()}
    elif root == "discovery":
        from .native_window_discovery_receipt import verify_evidence

        origin = archive.json("discovery/raw/identity.json")
        stamp = {
            **bound, "hostSha256": package_members[indexed.HOST],
            "runnerImage": prepared["runnerImage"],
        }
        indexed.check_header(origin, {
            **stamp, "candidateBridgeSha256": package_members[indexed.BRIDGE],
            "referenceBridgeSha256": prepared["referenceBridge"]["sha256"],
        }, "discovery origin")
        verify_evidence(folder, stamp)
        groups = {root: [row for profile in archive.json("discovery/profiles.json")["rows"]
                         for row in archive.json(f"discovery/{profile['source']}")["records"]]}
    elif root == "provider":
        from . import native_provider_qualification_matrix as provider

        stamp = archive.json("provider/identity.json")
        indexed.check_header(stamp, {
            **bound, "hostSha256": package_members[indexed.HOST],
            "candidateBridgeSha256": package_members[indexed.BRIDGE],
            "referenceBridgeSha256": prepared["referenceBridge"]["sha256"],
        }, "provider origin")
        report = provider.assembled_report(folder, stamp, card=bound["card"])
        winforms10 = provider._winforms10_evidence(folder, stamp)
        groups = provider._prepared_anchor_groups(folder, report, winforms10)
    elif root == "window-life":
        groups = _replay_window_life(archive, folder, {
            **bound, "hostSha256": package_members[indexed.HOST],
            "candidateBridgeSha256": package_members[indexed.BRIDGE],
            "referenceBridgeSha256": prepared["referenceBridge"]["sha256"],
            "wheelSha256": indexed.WHEEL_SHA, "referenceCommit": indexed.RELEASE,
        }, prepared)
    else:
        from .native_pointer_qualification import replay_prepared_pointer

        indexed.need(root == "pointer", f"unknown Windows UI evidence root: {root}")
        stamp = _windows_pointer_origin(archive, prepared)
        indexed.check_header(stamp, bound, "pointer observer")
        display = archive.json("pointer/display-topology.json")
        groups = replay_prepared_pointer(folder, stamp, display)
    for member in members - archive.digests.keys():
        with archive.zip.open(archive.entries[member]) as stream:
            archive.digests[member] = hashlib.file_digest(stream, "sha256").hexdigest()
    return {row["id"]: row for rows in groups.values() for row in rows}, members


def _windows_ui(archive, upload, rows, expected, observer, *, diagnostic=False):
    from .native_provider_evidence import exact_json
    from .native_ui_qualification_job import catalog_owners

    owners, replayed, seen, observations = catalog_owners(), {}, set(), {}
    bound = {
        **{key: observer[key] for key in indexed.STAMP},
        "card": "NCD-006",
        "jobId": upload.job["id"],
        "packageSha256": archive.json("candidate.json")["packageSha256"],
    }
    for row in rows:
        ident = row["id"]
        tool = ident.removeprefix("tool:").partition("/")[0]
        indexed.need(
            ident in expected and ident not in seen, f"duplicate or foreign Windows UI row: {ident}"
        )
        seen.add(ident)
        root = owners[tool]
        indexed.need(row.get("evidenceRoot") == root, f"foreign Windows UI root for {ident}")
        if root not in replayed:
            try:
                replayed[root] = _replay_windows_root(archive, root, bound, diagnostic=diagnostic)
            except FileNotFoundError as error:
                raise ValueError(f"missing Windows {root} original: {error}") from error
        originals, members = replayed[root]
        expected_row = originals.get(ident)
        if expected_row is None or not exact_json(
            {k: v for k, v in row.items() if k not in ("status", "evidenceRoot", "sourceEvidence")},
            {k: v for k, v in expected_row.items() if k != "status"},
        ):
            continue
        pointer = row.get("sourceEvidence") or _pointer(
            upload, archive, {"candidate.json", "partial-ui.json", "prepared-pair.json"}
        )
        observations[ident] = {**row, "sourceEvidence": {
            **pointer, "members": {
                **pointer["members"],
                **{name: archive.digests[name] for name in sorted(members)},
            },
        }}
    return observations


def _indexed(archive, upload, registration, observer, catalog, expected, diagnostic):
    install = archive.json("candidate.json")
    _bind_install(install, registration, observer, upload.job["id"])
    if upload.family == "ui" and diagnostic and "partial-ui.json" in archive.entries:
        prepared = archive.json("prepared-pair.json")
        indexed.check_header(
            prepared,
            {
                **{k: observer[k] for k in indexed.STAMP},
                "card": "NCD-006",
                "jobId": upload.job["id"],
                "purpose": "qualification",
            },
            "UI prepared pair",
        )
        package = prepared["package"]
        members = {**registration["packageMembers"], indexed.HOST: registration["hostSha256"]}
        members.pop("YamlDotNet.dll")
        indexed.need(
            package["path"] == install["package"]
            and package["sha256"] == registration["packageSha256"]
            and package["members"] == members
            and prepared["wheel"]["sha256"] == indexed.WHEEL_SHA,
            "substituted Windows UI pair",
        )
        partial = archive.json("partial-ui.json")["observations"]
        rows = [
            {key: value for key, value in row.items() if key != "sourceEvidence"}
            for name, group in partial.items()
            if name not in indexed.FAMILIES[upload.family][2]
            for row in group
            if row.get("status") == "PRODUCT_WORKS"
        ]
    else:
        rows, _ = indexed.family_reader(archive, upload, observer, registration, catalog, expected)
    if upload.family == "ui":
        return _windows_ui(archive, upload, rows, expected, observer, diagnostic=diagnostic)
    return {row["id"]: row for row in rows}


def _read_indexed(upload, registration, observer, catalog, expected, diagnostic):
    with indexed.verified_archive(upload) as archive:
        return _indexed(archive, upload, registration, observer, catalog, expected, diagnostic)


def _posix_cell(archive, report, inputs, scenario, side):
    from . import native_posix_behavior as behavior
    from .native_posix_qualification import INTEL_COMPANION

    key = f"{scenario}/{side}"
    prefix = f"behavior/{key}/"
    hashes = report["replayedCells"][key]
    indexed.need(
        key not in report["issues"]
        and {"observations.json", "frames.json", "stderr.txt"} <= hashes.keys()
        and hashes.keys()
        == {name.removeprefix(prefix) for name in archive.entries if name.startswith(prefix)},
        f"missing or unverified POSIX original cell: {key}",
    )
    for name, digest in hashes.items():
        member = prefix + name
        if archive.entries[member].file_size == 0 and name == "stderr.txt":
            archive.digests[member] = indexed.sha(b"")
        else:
            archive.read(member)
        indexed.need(archive.digests[member] == digest, f"substituted POSIX original: {member}")
    record = archive.json(prefix + "observations.json")
    platform = inputs["platform"]
    candidate = side == "candidate"
    entry = inputs["host" if candidate else "reference"]
    digest = inputs["hostSha256"] if candidate else report["referenceEntrySha256"]
    process = record["installedProcess"]
    indexed.need(
        (record["scenario"], record["side"]) == (scenario, side)
        and not record["issues"]
        and record["entrySha256"] == digest
        and record["command"]
        == [entry, *(["--legacy-compat"] if candidate else []), "--project", record["project"]]
        and process["parentPid"] == record["observerPid"]
        and process["cwd"] == record["cwd"]
        and (
            not candidate
            or process["executable"] == entry
            and process["argv"] == record["command"]
            and process["imageSha256"] == digest
        ),
        f"substituted POSIX process: {key}",
    )
    if scenario in behavior.FIXTURE_SCENARIOS:
        adapter = (
            inputs["packageMembers"][f"{INTEL_COMPANION}/netcoredbg"]
            if candidate and platform == "macos-x64"
            else inputs["stockAdapterSha256"]
        )
        fixture = PurePosixPath(inputs["project"]).parent / "bin/Debug/net8.0/NativePauseApp.dll"
        indexed.need(
            record["adapterSha256"] == adapter and record["target"]["program"] == str(fixture),
            f"substituted POSIX fixture or adapter: {key}",
        )
    behavior.validate_cleanup(record, platform.startswith("linux-"))
    return ZipPath(archive.zip, prefix), record, {prefix + name for name in hashes}


RESOURCE_LOOKUP_PRODUCERS = {
    "two-snapshots": ("ui_snapshot/id", "ui_snapshot/limited"),
    "started-buffer": ("ui_events/start-bounded",),
    "started-monitor": ("ui_monitor_start/bounded",),
}


def _resource_routes(ui_cases):
    from . import native_posix_behavior as behavior
    from . import native_posix_ui_profiles as profiles

    routes = {}
    for profile in profiles.build_profiles(PurePosixPath(behavior.UI_FILE)):
        resource = profiles.console_resource(profile)
        if resource is None:
            continue
        key = profiles.identity(profile)
        case = ui_cases[key]
        if case["status"] != "NO_PAIRED_ACTIVE_REQUEST":
            continue
        disposition = case.get("consoleDisposition", {})
        if disposition.get("resource") != resource:
            continue
        sides = disposition["sides"]
        producers, guard = profiles.console_resource_probes(profile, resource)
        lookup_producers = RESOURCE_LOOKUP_PRODUCERS.get(resource)
        for side in behavior.SIDES:
            witness = sides[side]
            original = case["originals"].get(side, {}).get("phases", {}).get("active", {})
            ids = witness["producerRefusalRequestIds"]
            # ui_exchanges re-correlates each packet against one original fixture lifetime.
            if (witness["status"] != "WINDOWS_PRODUCER_REFUSAL_OBSERVED"
                or original.get("status") != "UNMET_PREREQUISITES"
                or resource not in original["missing"]
                or {"requestId", "arguments"} & original.keys()
                or ids.keys() != set(producers)):
                break
            if guard and "emptyGuardRequestId" not in witness:
                break
            if lookup_producers:
                lookup = original.get("consoleControl", {})
                if (not behavior.console_observed(lookup, profiles.CONSOLE_GUARD_OUTCOMES[resource])
                    or witness.get("failedProducerLookupRequestId") != lookup["requestId"]
                    or lookup["requestId"] <= max(ids.values())
                    or lookup["sources"] != [ids[name] for name in lookup_producers]):
                    break
        else:
            routes[key] = {**disposition, "dependentOperationSent": False}
    return routes


def _ui_claims(catalog, expected, ui_cases, originals, windows_positive):
    scopes = defaultdict(dict)
    for key, route in ui_cases.items():
        properties = catalog["tools"][route["tool"]]["inputSchema"]["properties"]
        defaults = {field for field, schema in properties.items() if "default" in schema}
        for field in ("", *(defaults | set(route["operands"]))):
            ident = f"tool:{route['tool']}" + (f"/{field}" if field else "")
            indexed.need(ident in expected, f"unassigned POSIX UI operand: {ident}")
            scopes[ident][key] = route
    resources = _resource_routes(ui_cases)
    observations, gaps = {}, {}
    for ident, routes in scopes.items():
        unresolved, dependent = {}, {}
        for key, row in routes.items():
            if row["status"] in RESTRICTIONS:
                continue
            console = resources.get(key)
            windows = windows_positive.get(ident, {}).get("routes", {}).get(key)
            if console is not None and windows is not None:
                dependent[key] = {"console": console, "windows": windows}
            elif console is not None:
                unresolved[key] = {"status": "CURRENT_WINDOWS_POSITIVE_UNVERIFIED", "console": console}
            else:
                unresolved[key] = row["status"]
        if unresolved or not (dependent or any(
            row["status"] == "PAIRED_PLATFORM_REFUSALS_OBSERVED" for row in routes.values()
        )):
            gaps[ident] = unresolved or {
                key: "guard does not establish a platform restriction" for key in routes
            }
            continue
        observations[ident] = {
            "id": ident,
            "observed": "The installed console pair reproduced platform restrictions and guards.",
            "request": {key: row["operands"] for key, row in routes.items()},
            "reference": {key: row["originals"]["reference"] for key, row in routes.items()},
            "actual": {key: row["originals"]["candidate"] for key, row in routes.items()},
            "sourceEvidence": originals,
        }
        if dependent:
            observations[ident].update(
                observed=("The installed console pair exercised the recorded platform refusals, prerequisite producers and applicable "
                          "guards or failed-producer lookups. The dependent routes were not sent on the console. "
                          "The same-run Windows pair performed the positive routes in windowsOnly."),
                windowsOnly=dependent,
                windowsProfileEvidence=windows_positive[ident]["sourceEvidence"],
            )
    return observations, gaps


def _same_ui_originals(saved, replayed):
    """Compare the exchanges, not the derived classifications of a prior diagnostic."""
    if saved.keys() != replayed.keys():
        return False
    for key, row in saved.items():
        current = replayed[key]
        # Old diagnostics credited ambiguous helper failures. Regrade the same wire
        # down to unverified, never promote it to a proven platform restriction.
        if row["status"] != current["status"]:
            unknown = "PAIRED_REQUESTS_EFFECT_UNVERIFIED"
            downgrade = (row["status"] == "PAIRED_PLATFORM_REFUSALS_OBSERVED"
                         and current["status"] == unknown
                         and current["originals"]["candidate"]["phases"]["active"].get("platformRefusal")
                         == "windows-discovery")
            if not downgrade and (row["status"] != unknown or current["status"] in RESTRICTIONS):
                return False
        if any(row[field] != current[field] for field in ("tool", "route", "operands", "preconditions")):
            return False
        saved_disposition = row.get("consoleDisposition", {})
        if "resource" in saved_disposition and saved_disposition != current.get("consoleDisposition"):
            return False
        if row["originals"].keys() != current["originals"].keys():
            return False
        for side, original in row["originals"].items():
            live = current["originals"][side]
            if original["wire"] != live["wire"] or original["phases"].keys() != live["phases"].keys():
                return False
            for phase, packet in original["phases"].items():
                other = live["phases"][phase]
                for field in ("requestId", "arguments", "wireOutcome", "sources", "consoleControl"):
                    if (field in packet) != (field in other) or packet.get(field) != other.get(field):
                        return False
    return True


async def _posix(archive, upload, registration, observer, catalog, expected, diagnostic, windows_positive):
    from . import native_posix_active_smoke as active
    from . import native_posix_behavior as behavior
    from . import native_posix_smoke_controls as controls

    inputs_name, report_name = "behavior/inputs.json", "behavior/comparison.json"
    inputs, report = archive.json(inputs_name), archive.json(report_name)
    _bind_install(inputs, registration, observer, upload.job["id"])
    indexed.check_header(
        report,
        {
            "binding": {k: inputs[k] for k in behavior.BINDING},
            "mode": "diagnostic" if diagnostic else "qualification",
            "wheelSha256": indexed.WHEEL_SHA,
            "referenceRelease": indexed.RELEASE,
        },
        "POSIX comparison",
    )
    indexed.need(
        inputs["wheelSha256"] == indexed.WHEEL_SHA
        and indexed.hex_digest(report["referenceEntrySha256"])
        and not {"observer", "postCaptureIdentity"} & report["issues"].keys(),
        "incomplete POSIX replay identity",
    )
    indexed.need(
        diagnostic or not report["issues"], "failed POSIX cells in the current observation"
    )
    captures, sources = defaultdict(dict), defaultdict(set)
    for key in report["replayedCells"]:
        scenario, side = key.split("/")
        indexed.need(
            scenario in behavior.scenarios(inputs["platform"]) and side in behavior.SIDES,
            f"unknown POSIX replay cell: {key}",
        )
        folder, record, members = _posix_cell(archive, report, inputs, scenario, side)
        platform = inputs["platform"]
        if scenario == behavior.UI:
            mode = "diagnostic" if diagnostic else "qualification"
            calls = behavior.ui_exchanges(folder, record, receiver_job_scope=behavior.RECEIVER_JOB_SCOPES[mode])
        elif scenario == behavior.ACTIVE_SMOKE:
            calls = await active.replay_cell(folder, record, platform)
        elif scenario in controls.TOOLS:
            calls = await controls.replay_cell(folder, record, platform)
        else:
            calls = behavior.smoke_replay(folder, record, platform, scenario, side)
        wire = f"{key}/frames.json"
        captures[scenario][side] = {
            "calls": calls,
            "wire": {"member": wire, "sha256": archive.digests[f"behavior/{wire}"]},
        }
        sources[scenario].update(members)
    workbook = behavior.workbook(ZipPath(archive.zip, "behavior/"), captures)
    indexed.need(
        workbook["smokeProfiles"] == report["smokeProfiles"]
        and (behavior.UI not in captures or workbook["uiCases"] == report["uiCases"]
             or (diagnostic and _same_ui_originals(report["uiCases"], workbook["uiCases"]))),
        "POSIX workbook differs from replayed originals",
    )
    context = {inputs_name, report_name}
    observations, gaps = {}, {}
    if behavior.UI in captures:
        observations, gaps = _ui_claims(
            catalog,
            expected["ui"],
            workbook["uiCases"],
            _pointer(upload, archive, context | sources[behavior.UI]),
            windows_positive,
        )
    for ident, row in workbook["smokeProfiles"].items():
        indexed.need(
            ident in expected["smoke"] and row.keys() == set(behavior.SIDES),
            f"foreign or unpaired POSIX smoke profile: {ident}",
        )
        scenario = row["candidate"]["wire"]["member"].split("/", 1)[0]
        indexed.need(
            row["reference"]["wire"]["member"].startswith(scenario + "/"),
            "swapped POSIX smoke scenario",
        )
        observations[ident] = {
            "id": ident,
            "observed": f"Replayed the installed {scenario} smoke scenario on both sides.",
            "request": {side: row[side]["arguments"] for side in behavior.SIDES},
            "reference": row["reference"],
            "actual": row["candidate"],
            "sourceEvidence": _pointer(upload, archive, context | sources[scenario]),
        }
    return observations, gaps


def _windows_pointer_origin(archive, prepared):
    stamp = archive.json("pointer/pointer/raw/drag/identity.json")
    wheel, bridge = prepared["wheel"], prepared["referenceBridge"]
    indexed.check_header(stamp, {
        **{key: prepared[key] for key in (*indexed.STAMP, "jobId")},
        "packageSha256": prepared["package"]["sha256"],
        "packageMembers": prepared["package"]["members"],
        "profiles": {key: {"entry": row["host"], "bridge": row["bridge"]}
                     for key, row in prepared["profiles"].items()},
        "released": {"entry": wheel["entry"], "entrySha256": wheel["entrySha256"],
                     "bridge": bridge["path"], "bridgeSha256": bridge["sha256"],
                     "wheelSha256": indexed.WHEEL_SHA, "sourceSha": indexed.RELEASE},
    }, "prepared pointer origin")
    return stamp


def _windows_drag_attempts(archive, prepared):
    from .native_pointer_qualification_replay import prepared_records

    root = "pointer/pointer/raw"
    stamp = _windows_pointer_origin(archive, prepared)
    folder = ZipPath(archive.zip, "pointer/")
    outcomes = {"candidate": "signed-drag-with-drop", "reference": "released-observed-drag-with-drop"}
    by_side, sources = {}, set()
    for side, cell in (("candidate", "drag"), ("reference", "released-drag")):
        prefix = f"{root}/{cell}/"
        names = {prefix + f"wpf-{side}-{name}" for name in (
            "wire.json", "fixture-witnesses.jsonl", "decoy-witnesses.jsonl", "processes.json",
        )} | {prefix + "identity.json"}
        if side == "candidate":
            names.add(prefix + "wpf-candidate-setup.json")
        for name in names:
            if name not in archive.digests:
                archive.read(name)
        sources.update(names)
        rows = prepared_records(folder, stamp, cell, "drag", side, "primary")
        by_side[side] = {
            f"drag/{row['scenario']}": (row["call"]["request"], prefix + f"wpf-{side}-wire.json")
            for row in rows if row["outcome"] == outcomes[side]
        }
    return by_side, {name: archive.digests[name] for name in sorted(sources)}


def _windows_route_attempts(row, profile, monitor_wires, drag):
    from .native_expression_consumer import tool_envelope

    attempts = {}
    required = profile.arguments.keys() | set(profile.bound_fields)
    for side, field in (("reference", "reference"), ("candidate", "actual")):
        if row["evidenceRoot"] == "monitor":
            primary = row[field]["cells"]["primary"]
            member = "monitor/" + primary["receiver"]["wire"]
            requests = (
                (str(req["id"]), req, member)
                for wire, req, reply in monitor_wires[side][profile.tool]
                if wire == member and req["id"] in primary["calls"]
                and tool_envelope(reply["result"])[0].get("status") == "PASS"
            )
        elif row["evidenceRoot"] == "raster":
            stage = {"strict-target": "matched-geometry", "current": "click-published-mark",
                     "generation": "click-explicit-generation"}[profile.key]
            proof = row[field].get(stage)
            if proof is None:
                return None
            requests = ((stage, proof["request"], f"raster/{proof['directory']}/frames.json"),)
        else:
            requests = ((scenario, req, wire) for scenario, (req, wire) in drag[side].items()
                        if scenario in row[field] and row[field][scenario]["requestId"] == req["id"])
        selected = {}
        for label, req, member in requests:
            if not indexed.proves_request(req, row["id"]):
                continue
            args = req["params"]["arguments"]
            if (not required <= args.keys()
                or not indexed.same_keys(args, profile.arguments, profile.arguments)
                or (profile.key == "retained-defaults" and args.keys() != required)):
                continue
            selected[label] = {"requestId": req["id"], "arguments": args, "wire": member}
        if not selected:
            return None
        attempts[side] = selected
    if row["evidenceRoot"] == "pointer":
        paired = attempts["reference"].keys() & attempts["candidate"].keys()
        if not paired:
            return None
        attempts = {side: {key: records[key] for key in sorted(paired)} for side, records in attempts.items()}
    return attempts


def _windows_ui_relay(registration, uploads, windows_ui, catalog, expected):
    from .native_posix_behavior import UI_FILE
    from . import native_posix_ui_profiles as profiles

    windows, upload = windows_ui
    indexed.need(windows.get("platform") == "windows-x64" and upload.family == "ui",
                 "Windows relay must be the Windows x64 UI family")
    indexed.check_registration(windows)
    indexed.check_header(windows, {key: registration[key] for key in ("sourceSha", "runId", "attempt")},
                         "Windows relay reservation")
    jobs = {registration["producerJobId"], *(u.job.get("id") for u in uploads)}
    artifacts = {registration["packageArtifactId"], *(u.artifact_id for u in uploads)}
    indexed.need(not jobs & {windows["producerJobId"], upload.job.get("id")}
                 and not artifacts & {windows["packageArtifactId"], upload.artifact_id},
                 "reused Windows relay job or artifact on the console")
    observer = _observer(upload, windows, diagnostic=False)
    plans = defaultdict(list)
    for profile in profiles.build_profiles(PurePosixPath(UI_FILE)):
        if profiles.console_resource(profile) is not None:
            plans[profile.tool].append(profile)
    positive = {}
    with indexed.verified_archive(upload) as archive:
        rows = _indexed(archive, upload, windows, observer, catalog, expected, diagnostic=False)
        monitor_wires = _ui_wires(archive, "monitor")
        drag, drag_sources = {}, {}
        if "tool:ui_drag" in rows:
            drag, drag_sources = _windows_drag_attempts(archive, archive.json("prepared-pair.json"))
        base_routes = {}
        for tool, tool_plans in plans.items():
            base = rows.get(f"tool:{tool}")
            if base is not None:
                base_routes[tool] = {
                    profiles.identity(profile): _windows_route_attempts(base, profile, monitor_wires, drag)
                    for profile in tool_plans
                }
        for ident, row in rows.items():
            tool, _, field = ident.removeprefix("tool:").partition("/")
            if tool not in base_routes:
                continue
            attempts = {}
            for profile in plans[tool]:
                key = profiles.identity(profile)
                if not field or field not in profile.arguments.keys() | set(profile.bound_fields):
                    # A defaulted operand can be absent on the route. Keep its exact frozen
                    # receipt and use the tool receipt only to prove that route's omission.
                    proof = base_routes[tool][key]
                else:
                    proof = _windows_route_attempts(row, profile, monitor_wires, drag)
                if proof is not None:
                    attempts[key] = proof
            if attempts:
                pointer = row["sourceEvidence"]
                base_pointer = rows[f"tool:{tool}"]["sourceEvidence"]
                sources = {**base_pointer["members"], **pointer["members"]}
                if tool == "ui_drag":
                    sources.update(drag_sources)
                positive[ident] = {"routes": attempts, "sourceEvidence": {
                    **pointer, "members": sources, "toolTraceMember": base_pointer["traceMember"],
                }}
    return positive


async def _join(registration, uploads, current, *, diagnostic, windows_ui=None):
    _context(registration, uploads, current, diagnostic)
    catalog, expected = indexed.frozen_catalog(indexed.CATALOG)
    platform = registration["platform"]
    windows = platform == "windows-x64"
    windows_positive = {}
    if windows_ui is not None:
        indexed.need(not windows and not diagnostic, "Windows relay requires current console qualification")
        windows_positive = await asyncio.to_thread(
            _windows_ui_relay, registration, uploads, windows_ui, catalog, expected["ui"],
        )
    family_for = {ident: family for family, ids in expected.items() for ident in ids}
    claims = {
        ident: {
            "family": "posix-ui" if family == "ui" and not windows else family,
            "state": "MISSING",
            "reason": "no replayed original for this profile",
        }
        for ident, family in sorted(family_for.items())
    }
    evidence = {}
    for upload in uploads:
        observer = _observer(upload, registration, diagnostic)
        if upload.family == "posix":
            with indexed.verified_archive(upload) as archive:
                rows, gaps = await _posix(
                    archive, upload, registration, observer, catalog, expected, diagnostic, windows_positive
                )
            for ident, reasons in gaps.items():
                claims[ident].update(state="UNRESOLVED", reason=reasons)
        elif upload.family == "ui":
            rows = await asyncio.to_thread(
                _read_indexed, upload, registration, observer, catalog, expected[upload.family], diagnostic,
            )
        else:
            rows = _read_indexed(upload, registration, observer, catalog, expected[upload.family], diagnostic)
        indexed.need(
            not evidence.keys() & rows.keys() and rows.keys() <= claims.keys(),
            "duplicate or foreign profile",
        )
        for ident, row in rows.items():
            claims[ident] = {
                "family": claims[ident]["family"],
                "state": "OBSERVED",
                "observed": row["observed"],
                "sourceEvidence": row["sourceEvidence"],
            }
        evidence.update(rows)
    return claims, evidence


async def grade_platform(registration: Mapping, upload: FamilyUpload) -> dict:
    """Regrade one archived diagnostic. Its claims cannot be used as assembly input."""
    claims, _ = await _join(registration, (upload,), registration, diagnostic=True)
    return {
        "mode": "diagnostic",
        "producer": {key: registration[key] for key in indexed.REGISTRATION},
        "claims": claims,
        "gaps": [ident for ident, claim in claims.items() if claim["state"] != "OBSERVED"],
    }


class IncompleteCoverageError(ValueError):
    """The selected candidate has unproved profile claims."""

    def __init__(self, gaps):
        self.gaps = gaps
        super().__init__("unproved current profiles: " + ", ".join(gaps))


async def require_current_profiles(
    registration: Mapping,
    uploads: Sequence[FamilyUpload],
    *,
    current: Mapping,
    windows_ui: tuple[Mapping, FamilyUpload] | None = None,
) -> dict:
    """Return verifier-ready profile documents or raise, with no case receipt or disk writes.

    Pass the verified producer registration, the selected current Origin.stamp(),
    and one independently identified upload per applicable observer family. For console
    qualification, pass the independently verified Windows registration and authenticated
    current Windows UI family upload as windows_ui=(registration, upload).
    """
    claims, evidence = await _join(registration, uploads, current, diagnostic=False, windows_ui=windows_ui)
    gaps = {ident: claim for ident, claim in claims.items() if claim["state"] != "OBSERVED"}
    if gaps:
        raise IncompleteCoverageError(gaps)
    header = {key: registration[key] for key in indexed.REGISTRATION}
    documents, index = {}, []
    for ident, claim in claims.items():
        row = evidence[ident]
        source = row["sourceEvidence"]
        family = claim["family"]
        name = source.get("traceMember", f"traces/{ident.replace(':', '-').split('/')[0]}.json")
        locator = f"traces/{family}-{name.removeprefix('traces/')}"
        documents.setdefault(locator, {**header, "records": []})["records"].append(
            {**row, "status": "PRODUCT_WORKS"}
        )
        index.append(
            {"id": ident, "source": locator, "observed": row["observed"], "status": "PRODUCT_WORKS"}
        )
    sizes = [len(indexed.json_bytes(trace)) for trace in documents.values()]
    indexed.need(
        max(sizes) <= indexed.MEMBER_LIMIT and sum(sizes) <= indexed.TRACE_BUDGET,
        "assembled traces exceed the independent judge's budget",
    )
    documents["profiles.json"] = {**header, "rows": index}
    indexed.need(
        len(indexed.json_bytes(documents["profiles.json"])) <= indexed.MEMBER_LIMIT,
        "assembled index exceeds the independent judge's budget",
    )
    return documents


async def require_current_matrix(
    registrations: Mapping, uploads: Mapping, *, current: Mapping
) -> dict:
    """Join the five registered platforms from one expected source, run and attempt."""
    indexed.need(
        registrations.keys() == uploads.keys() == FAMILIES.keys(),
        "missing or foreign candidate platform",
    )
    selection = {key: current[key] for key in ("sourceSha", "runId", "attempt")}
    jobs, artifacts, matrix = set(), set(), {}
    for platform, registration in registrations.items():
        indexed.need(registration.get("platform") == platform, "swapped candidate platform")
        indexed.check_header(registration, selection, "candidate matrix reservation")
        family_uploads = uploads[platform]
        job_ids = {registration["producerJobId"], *(upload.job["id"] for upload in family_uploads)}
        artifact_ids = {
            registration["packageArtifactId"],
            *(upload.artifact_id for upload in family_uploads),
        }
        indexed.need(
            not (jobs & job_ids or artifacts & artifact_ids), "duplicate matrix job or artifact"
        )
        jobs.update(job_ids)
        artifacts.update(artifact_ids)
    windows = registrations["windows-x64"]
    ui = [upload for upload in uploads["windows-x64"] if upload.family == "ui"]
    indexed.need(len(ui) == 1, "missing or duplicate Windows UI original")
    for platform, registration in registrations.items():
        matrix[platform] = await require_current_profiles(
            registration,
            uploads[platform],
            current=registration,
            windows_ui=None if platform == "windows-x64" else (windows, ui[0]),
        )
    return matrix
