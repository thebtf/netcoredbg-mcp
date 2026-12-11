"""Prepare the disposable clean-Windows overlay before the guest boots.

Windows Setup finds answer files by implicit search order, and the file with the
highest precedence wins (Windows Setup automation overview, "Implicit Answer File
Search Order"). An answer cached by Windows Setup at order 3 is annotated and
must not be reused. This module detects that file without overwriting it and
writes the generated answer to the
ordinary higher-precedence location ``%WINDIR%\\Panther\\Unattend`` (order 2)
inside the private QCOW2 overlay, and never writes the Microsoft VHDX or the
cached Panther answer.

Order 2 is searched only on downlevel installations.  That is exactly this
route: the guest boots the already-installed evaluation Windows and runs the
``specialize`` and ``oobeSystem`` passes, not Windows PE.  Order 1, the
``HKLM\\SYSTEM\\Setup\\UnattendFile`` registry pointer, outranks it, so its mere
presence is a conflict that aborts the attempt instead of guessing.  A
pre-existing answer at order 2 is a conflict as well.

The overlay is opened through libguestfs only: one explicitly typed qcow2
drive, the direct backend, and no network.  This needs the Ubuntu Linux runner
with the guestfs appliance; it is not executed on the operator workstation.

Only fixed locations, digests and fixed setup identifiers with counts are
retained.  The generated answer, with its passwords, never reaches the evidence
directory, and no raw registry, raw log or log text is kept.

Libguestfs mounts NTFS with Linux path semantics, so every directory and file
name here is resolved by unique case-fold: a differently cased name is the same
file to Windows Setup, and an ambiguous alias aborts instead of guessing.
"""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
import time
from pathlib import Path

WINDOWS = "/Windows"
SYSTEM_HIVE = "/Windows/System32/config/SYSTEM"
PANTHER = "/Windows/Panther"
ANSWER_DIR = "/Windows/Panther/Unattend"
ANSWER_NAME = "Unattend.xml"
CACHED_ANSWER = "/Windows/Panther/Unattend.xml"
COMPETING_NAMES = ("Unattend.xml", "Autounattend.xml")
POINTER_PARENTS = ("Setup",)
POINTER_VALUE = "UnattendFile"
POINTER_LOCATION = r"HKLM\SYSTEM\Setup\UnattendFile"
LOCATION = r"%WINDIR%\Panther\Unattend\Unattend.xml"
SEARCH_ORDER = 2
ANSWER_LIMIT = 64 * 1024
LOG_LIMIT = 4 * 1024**2
MAX_CHILD_NODES = 4096
DIRECTORY_LIMIT = 100_000
LOG_FILES = ("setupact.log", "setuperr.log")
POSTMORTEM_FILE = "setup-markers.json"
SUPPORT_LIMIT = (
    "libguestfs overlay preparation requires the Ubuntu Linux runner appliance; "
    "it is not executed on the operator workstation"
)
ANSWER_COMPONENTS = ("Windows", "Panther", "Unattend")
HIVE_COMPONENTS = ("Windows", "System32", "config")
PANTHER_COMPONENTS = ("Windows", "Panther")
POSTMORTEM_LOGS = (
    (PANTHER_COMPONENTS, LOG_FILES),
    ((*PANTHER_COMPONENTS, "UnattendGC"), LOG_FILES),
    (("Windows", "Logs", "CBS"), ("CBS.log",)),
)
STARTUP_TASKS = {"observer_task": "NCD051GuestObserver", "interactive_task": "NCD051InteractiveProbe"}
MAX_LOG_LINES = 200_000
MAX_ERROR_CODES = 16
LOG_HEADER = re.compile(r"^([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}), +([A-Za-z]+) +")
SETUP_MESSAGE = re.compile(r"\[0x([0-9a-f]{6})\]", re.IGNORECASE)
HRESULT = re.compile(r"\[HRESULT = 0x([89a-f][0-9a-f]{7})(?=[ \]])", re.IGNORECASE)
PASS_IDS = ("windowsPE", "offlineServicing", "specialize", "auditSystem", "auditUser", "oobeSystem")
PASS_CANONICAL = {name.casefold(): name for name in PASS_IDS}
PASS_ANY = re.compile(r"\b(?:" + "|".join(map(re.escape, PASS_IDS)) + r")\b", re.IGNORECASE)
MARKER_TOPICS = {
    "answer-source": re.compile(
        r"unattend|answer file|answers? (?:were|was) found|searches for", re.IGNORECASE
    ),
    "selection-error": re.compile(
        r"\b(?:error|fail(?:ed|ure|s)?|invalid|could not|cannot|not found|reject(?:ed)?|"
        r"mismatch|violat\w*)\b",
        re.IGNORECASE,
    ),
    "observer": re.compile(r"Register-GuestObserver|NCD051IN|powershell", re.IGNORECASE),
}


class OverlayError(RuntimeError):
    """The private overlay cannot be prepared or read as expected."""


def windows_path(guest_path):
    """Render a libguestfs path the way the guest records it, whatever its casing."""
    if guest_path[: len(WINDOWS) + 1].casefold() == (WINDOWS + "/").casefold():
        return "%WINDIR%\\" + guest_path[len(WINDOWS) + 1 :].replace("/", "\\")
    return guest_path


def entry_names(handle, guest_path):
    """List one guest directory by name only, refusing an implausible count."""
    entries = handle.ls(guest_path)
    if not isinstance(entries, (list, tuple)) or len(entries) > DIRECTORY_LIMIT:
        raise OverlayError("Unexpected guest directory listing shape")
    return [text(entry) for entry in entries]


def resolve_name(handle, parent, name):
    """Resolve one entry by unique case-fold, or report it absent."""
    matches = [
        entry for entry in entry_names(handle, parent)
        if entry.casefold() == name.casefold()
    ]
    if len(matches) > 1:
        raise OverlayError(f"Ambiguous case-aliased entries named {name} in {windows_path(parent)}")
    return matches[0] if matches else None


def resolve_directory(handle, components):
    """Resolve a directory under / by unique case-fold, or report it absent."""
    current = ""
    for component in components:
        parent = current or "/"
        found = resolve_name(handle, parent, component)
        if found is None:
            return None
        current = f"{current}/{found}"
        if not handle.is_dir(current):
            raise OverlayError(f"Expected {windows_path(current)} to be a directory in the overlay")
    return current


def log_facts(path, *, tail_bom=None):
    """Count fixed topic and pass identifiers and report structured log fields only."""
    sources = {"staged": 0, "cached": 0}
    codes = {}
    facts = {"lines": 0, "bounded": tail_bom is not None, "topics": dict.fromkeys(MARKER_TOPICS, 0),
             "passes": {}, "answerPathMentions": sources, "error_codes": codes}
    with Path(path).open("rb") as stream:
        bom = stream.read(2) if tail_bom is None else tail_bom
    encoding = {b"\xff\xfe": "utf-16-le", b"\xfe\xff": "utf-16-be"}.get(bom, "utf-8-sig")
    if tail_bom is None and encoding.startswith("utf-16"):
        encoding = "utf-16"
    with Path(path).open(encoding=encoding, errors="replace") as stream:
        if tail_bom is not None:
            next(stream, None)  # Ignore the first partial record in a sliced log.
        for line in stream:
            if facts["lines"] >= MAX_LOG_LINES:
                facts["bounded"] = True
                break
            facts["lines"] += 1
            head = LOG_HEADER.match(line)
            if head is not None:
                facts["last_log_time"] = head[1]
                facts.setdefault("first_log_time", head[1])
                if head[2].casefold() == "error":
                    for kind, pattern in (("setup-message", SETUP_MESSAGE), ("hresult", HRESULT)):
                        if match := pattern.search(line, head.end()):
                            key = f"{kind}:0x{match[1].lower()}"
                            if key in codes or len(codes) < MAX_ERROR_CODES:
                                codes[key] = codes.get(key, 0) + 1
            if MARKER_TOPICS["answer-source"].search(line):
                location = line.replace("\\", "/").casefold()
                sources["staged"] += "/panther/unattend/unattend.xml" in location
                sources["cached"] += "/panther/unattend.xml" in location
            for name, pattern in MARKER_TOPICS.items():
                if pattern.search(line):
                    facts["topics"][name] += 1
            for match in PASS_ANY.finditer(line):
                name = PASS_CANONICAL[match.group(0).casefold()]
                facts["passes"][name] = facts["passes"].get(name, 0) + 1
    return facts


def require_private_overlay(path):
    """Refuse anything but the private qcow2 overlay created for this attempt."""
    overlay = Path(path)
    if overlay.suffix != ".qcow2" or overlay.is_symlink() or not overlay.is_file():
        raise OverlayError("Expected the private qcow2 overlay created for this attempt")
    return overlay


def guestfs_session(path, writable):
    """Open one explicit qcow2 overlay with libguestfs, offline."""
    import guestfs

    handle = guestfs.GuestFS(python_return_dict=False)
    handle.set_network(0)
    handle.set_backend("direct")
    handle.set_autosync(1)
    handle.add_drive_opts(str(Path(path).resolve()), format="qcow2", readonly=not writable)
    handle.launch()
    return handle


def text(value):
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)


def handle_field(item, name):
    """Read one struct field from a binding row or a plain handle value."""
    if isinstance(item, dict):
        return int(item[name])
    if isinstance(item, (tuple, list)):
        return int(item[0])
    return int(item)


def filesystem_pairs(handle):
    """Read list_filesystems as (device, fstype) pairs whatever the binding shape."""
    listing = handle.list_filesystems()
    if isinstance(listing, dict):
        pairs = list(listing.items())
    elif isinstance(listing, (list, tuple)):
        pairs = list(listing)
    else:
        raise OverlayError("Unexpected libguestfs filesystem listing shape")
    pairs = [(text(item[0]), text(item[1])) for item in pairs]
    if not pairs:
        raise OverlayError("Unexpected libguestfs filesystem listing shape")
    return pairs


def mount_windows(handle, writable):
    """Mount the single Windows NTFS filesystem holding the SYSTEM hive."""
    candidates = []
    for device, kind in filesystem_pairs(handle):
        if kind.lower() != "ntfs":
            continue
        handle.mount_ro(device, "/")
        try:
            hive = resolve_file(handle, resolve_directory(handle, HIVE_COMPONENTS), "SYSTEM")
            if hive is not None:
                candidates.append((device, hive))
        finally:
            handle.umount("/")
    if len(candidates) != 1:
        raise OverlayError(
            f"Expected exactly one Windows NTFS filesystem in the overlay, found {len(candidates)}"
        )
    root, hive = candidates[0]
    if writable:
        handle.mount(root, "/")
    else:
        handle.mount_ro(root, "/")
    if resolve_file(handle, resolve_directory(handle, HIVE_COMPONENTS), "SYSTEM") is None:
        raise OverlayError("Overlay does not hold the expected Windows system layout")
    return root, hive


def resolve_file(handle, directory, name):
    """Resolve one regular file inside a resolved directory by unique case-fold."""
    if directory is None:
        return None
    found = resolve_name(handle, directory, name)
    if found is None:
        return None
    path = f"{directory}/{found}"
    return path if handle.is_file(path) else None


def matching_child(handle, node, name):
    """Find one child key by case-insensitive name, enumerating only."""
    children = handle.hivex_node_children(node)
    if len(children) > MAX_CHILD_NODES:
        raise OverlayError("Registry node has an implausible number of child keys")
    found = [
        handle_field(child, "hivex_node_h")
        for child in children
        if text(
            handle.hivex_node_name(handle_field(child, "hivex_node_h"))
        ).casefold() == name.casefold()
    ]
    if len(found) > 1:
        raise OverlayError(f"Registry node holds more than one {name} child key")
    return found[0] if found else 0


def matching_value(handle, node, name):
    """Find one value by case-insensitive name, enumerating only."""
    values = handle.hivex_node_values(node)
    if len(values) > MAX_CHILD_NODES:
        raise OverlayError("Registry node has an implausible number of values")
    found = [
        handle_field(value, "hivex_value_h")
        for value in values
        if text(
            handle.hivex_value_key(handle_field(value, "hivex_value_h"))
        ).casefold() == name.casefold()
    ]
    if len(found) > 1:
        raise OverlayError(f"Registry node holds more than one {name} value")
    return found[0] if found else 0


def registry_pointer(handle, hive_path=SYSTEM_HIVE):
    """Report only whether the higher-precedence registry pointer is present."""
    handle.hivex_open(hive_path)
    try:
        node = int(handle.hivex_root())
        if not node:
            raise OverlayError("The SYSTEM hive exposes no root key")
        for name in POINTER_PARENTS:
            node = matching_child(handle, node, name)
            if not node:
                return None
        value = matching_value(handle, node, POINTER_VALUE)
        if not value:
            return None
        return {"location": POINTER_LOCATION, "type": int(handle.hivex_value_type(value))}
    finally:
        handle.hivex_close()


def answer_fact(handle, guest_path):
    """Describe an answer file by presence, size and digest only."""
    fact = {"location": windows_path(guest_path), "present": bool(handle.exists(guest_path))}
    if fact["present"]:
        fact["bytes"] = int(handle.filesize(guest_path))
        fact["sha256"] = text(handle.checksum("sha256", guest_path))
    return fact


def answer_dir(handle):
    """Resolve the order-2 directory, or report it absent."""
    return resolve_directory(handle, ANSWER_COMPONENTS)


def staging_dir(handle):
    """Resolve or create the order-2 directory, refusing an unresolvable parent."""
    directory = answer_dir(handle)
    if directory is not None:
        return directory
    panther = resolve_directory(handle, PANTHER_COMPONENTS)
    if panther is None:
        windows = resolve_directory(handle, PANTHER_COMPONENTS[:1])
        if windows is None:
            raise OverlayError("Overlay has no Windows directory to stage an answer in")
        panther = f"{windows}/{PANTHER_COMPONENTS[-1]}"
    created = f"{panther}/{ANSWER_COMPONENTS[-1]}"
    handle.mkdir_p(created)
    return created


def competing_answers(handle):
    """List every case-equivalent competing answer already at order 2."""
    directory = answer_dir(handle)
    if directory is None:
        return []
    wanted = {name.casefold() for name in COMPETING_NAMES}
    return [name for name in entry_names(handle, directory) if name.casefold() in wanted]


def stage_answer(handle, answer, hive_path=SYSTEM_HIVE):
    """Install the generated answer at implicit search order 2, or refuse."""
    if type(answer) is not bytes or not answer or len(answer) > ANSWER_LIMIT:
        raise OverlayError("Refusing to stage an empty or oversized guest answer")
    pointer = registry_pointer(handle, hive_path)
    if pointer is not None:
        raise OverlayError(
            f"A higher-precedence setup answer pointer already exists at {POINTER_LOCATION}"
        )
    competing = competing_answers(handle)
    if competing:
        raise OverlayError(
            "A higher-precedence answer file already exists in the overlay: " + ", ".join(competing)
        )
    target = staging_dir(handle) + f"/{ANSWER_NAME}"
    handle.write(target, answer)
    expected = hashlib.sha256(answer).hexdigest()
    if int(handle.filesize(target)) != len(answer) or text(
        handle.checksum("sha256", target)
    ) != expected:
        raise OverlayError("Staged guest answer does not read back as the generated input")
    return {
        "location": windows_path(target),
        "implicit_search_order": SEARCH_ORDER,
        "bytes": len(answer),
        "sha256": expected,
        "registry_pointer_present": False,
        "cached_panther_answer_present": bool(
            resolve_file(handle, resolve_directory(handle, PANTHER_COMPONENTS), ANSWER_NAME)
        ),
        "competing_answers": [],
    }


def flush(handle):
    """Persist guest writes and stop the appliance; any failure here aborts before QEMU."""
    umount = getattr(handle, "umount_all", None)
    if umount is not None:
        umount()
    handle.sync()
    shutdown = getattr(handle, "shutdown", None)
    if shutdown is not None:
        shutdown()


def finish(handle):
    """Release the appliance; teardown never masks an earlier error."""
    for step in (getattr(handle, "shutdown", None), getattr(handle, "close", None)):
        if step is None:
            continue
        try:
            step()
        except Exception:  # noqa: BLE001 - teardown failure must not replace the diagnosis
            pass


def stage_overlay_answer(overlay, answer, scratch):
    """Stage the generated answer in the private overlay before QEMU starts."""
    require_private_overlay(overlay)
    handle = guestfs_session(overlay, writable=True)
    try:
        partition, hive = mount_windows(handle, writable=True)
        record = stage_answer(handle, answer, hive)
        record["windows_partition"] = partition
        directory = answer_dir(handle)
        if directory is None:
            raise OverlayError("Staged answer directory disappeared before readback")
        names = [
            name for name in entry_names(handle, directory)
            if name.casefold() == ANSWER_NAME.casefold()
        ]
        if names != [ANSWER_NAME]:
            raise OverlayError("Staged answer does not resolve to exactly one Windows name")
        with tempfile.TemporaryDirectory(prefix="ncd051-answer-", dir=scratch) as local:
            readback = Path(local) / "readback.xml"
            handle.download(f"{directory}/{names[0]}", str(readback))
            if readback.read_bytes() != answer:
                raise OverlayError("Staged guest answer does not read back byte for byte")
        flush(handle)
        record["readback"] = "byte-identical"
        record["support_limit"] = SUPPORT_LIMIT
        return record
    finally:
        finish(handle)


def log_source(handle, components, name, local):
    record = {"file": windows_path("/" + "/".join((*components, name)))}
    try:
        guest_path = resolve_file(handle, resolve_directory(handle, components), name)
        if guest_path is None:
            return {**record, "present": False}
        size = int(handle.filesize(guest_path))
        if size <= LOG_LIMIT:
            handle.download(guest_path, str(local))
            facts = log_facts(local)
        else:
            handle.download_offset(guest_path, str(local), 0, 2)
            bom = local.read_bytes()
            offset = (size - LOG_LIMIT + 1) & ~1
            handle.download_offset(guest_path, str(local), offset, size - offset)
            facts = log_facts(local, tail_bom=bom)
        return {**record, "present": True, "bytes": size, "status": "counted", **facts}
    except (OSError, RuntimeError):
        return {**record, "status": "unreadable"}


def retain_setup_markers(overlay, output, scratch, partition):
    """Read the same Windows volume after QEMU exits, without keeping raw guest data."""
    started = time.monotonic()
    record = {"support_limit": SUPPORT_LIMIT, "sources": [], "answers": {}}
    handle = None
    stage = "appliance"
    try:
        require_private_overlay(overlay)
        handle = guestfs_session(overlay, writable=False)
        stage = "windows-volume"
        handle.mount_ro(partition, "/")
        hive = resolve_file(handle, resolve_directory(handle, HIVE_COMPONENTS), "SYSTEM")
        if hive is None:
            raise OverlayError("The staged Windows partition no longer holds the SYSTEM hive")

        stage = "log-collection"
        with tempfile.TemporaryDirectory(prefix="ncd051-markers-", dir=scratch) as local:
            for components, names in POSTMORTEM_LOGS:
                for name in names:
                    record["sources"].append(log_source(handle, components, name, Path(local) / "log"))
        stage = "startup"
        tasks = resolve_directory(handle, ("Windows", "System32", "Tasks"))
        record["startup"] = {
            label: resolve_file(handle, tasks, name) is not None for label, name in STARTUP_TASKS.items()
        }
        stage = "answer-files"
        for kind, location, components in (
            ("staged", LOCATION, ANSWER_COMPONENTS),
            ("cached", windows_path(CACHED_ANSWER), PANTHER_COMPONENTS),
        ):
            path = resolve_file(handle, resolve_directory(handle, components), ANSWER_NAME)
            record["answers"][kind] = answer_fact(handle, path) if path is not None else {
                "location": location, "present": False,
            }
        try:
            record["registry_pointer"] = registry_pointer(handle, hive)
        except RuntimeError:
            record["registry_pointer"] = {"status": "unreadable"}
    except (OSError, RuntimeError) as error:
        record["failure"] = {"stage": stage, "type": type(error).__name__}
    finally:
        if handle is not None:
            finish(handle)
    record["elapsed_seconds"] = round(time.monotonic() - started, 2)
    Path(output, POSTMORTEM_FILE).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return record


if __name__ == "__main__":
    import sys

    overlay, output, scratch, partition = sys.argv[1:]
    retain_setup_markers(Path(overlay), Path(output), Path(scratch), partition)
