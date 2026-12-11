"""Prepare the disposable clean-Windows overlay before the guest boots.

Windows Setup finds answer files by implicit search order, and the file with the
highest precedence wins (Windows Setup automation overview, "Implicit Answer File
Search Order").  The pinned evaluation VHDX already carries a cached
``%WINDIR%\\Panther\\Unattend.xml`` at order 3, which Windows Setup annotates and
documents as not reusable.  This module writes the generated answer to the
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

Only fixed locations, digests and allowlisted sanitized setup markers are
retained.  The generated answer, with its passwords, never reaches the evidence
directory, and no raw registry or log export is kept.
"""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
from pathlib import Path

WINDOWS = "/Windows"
CONFIG_DIR = "/Windows/System32/config"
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
LOG_LIMIT = 64 * 1024**2
MAX_MARKERS = 60
MAX_MARKER_CHARS = 300
MAX_CHILD_NODES = 4096
LOG_FILES = ("setupact.log", "setuperr.log")
SUPPORT_LIMIT = (
    "libguestfs overlay preparation requires the Ubuntu Linux runner appliance; "
    "it is not executed on the operator workstation"
)
ANSWER_VALUE = re.compile(rb"<Value>\s*([^<]{8,512}?)\s*</Value>", re.IGNORECASE)
SECRET_TAG = re.compile(r"<(?:Administrator)?Password>|<Value>\s*[^<]{8,512}?\s*</Value>", re.IGNORECASE)
MARKER_TOPICS = {
    "answer-source": re.compile(
        r"unattend|answer file|answers? (?:were|was) found|searches for", re.IGNORECASE
    ),
    "selection-error": re.compile(
        r"\b(?:error|fail(?:ed|ure|s)?|invalid|could not|cannot|not found|reject(?:ed)?|"
        r"mismatch|violat\w*)\b",
        re.IGNORECASE,
    ),
    "pass": re.compile(
        r"\b(?:windowsPE|offlineServicing|specialize|auditSystem|auditUser|oobeSystem|oobe|"
        r"RunSynchronous)\b",
        re.IGNORECASE,
    ),
    "observer": re.compile(r"Register-GuestObserver|NCD051IN|powershell", re.IGNORECASE),
}


class OverlayError(RuntimeError):
    """The private overlay cannot be prepared or read as expected."""


def windows_path(guest_path):
    """Render a libguestfs path the way the guest records it."""
    if guest_path.startswith(WINDOWS + "/"):
        return "%WINDIR%\\" + guest_path[len(WINDOWS) + 1 :].replace("/", "\\")
    return guest_path


def answer_secrets(answer):
    """Return the generated secret values that must never be retained."""
    if not answer:
        return ()
    found = set()
    for match in ANSWER_VALUE.finditer(answer):
        value = match.group(1)
        found.add(value.decode("utf-8", "replace"))
        if b"\x00" in value and len(value) % 2 == 0:
            found.add(value.decode("utf-16-le", "replace"))
    return tuple(sorted(item for item in found if item))


def sanitize_marker(line, secrets):
    """Reduce one log line to a bounded, printable, secret-free marker."""
    text = " ".join(re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", line).split())
    if not text or SECRET_TAG.search(text) or any(secret in text for secret in secrets):
        return ""
    return text[:MAX_MARKER_CHARS]


def scan_markers(path, secrets, limit=MAX_MARKERS):
    """Keep only allowlisted markers from one bounded setup log."""
    markers = []
    seen = set()
    with Path(path).open("rb") as stream:
        for raw in stream:
            if len(markers) >= limit:
                break
            line = raw.decode("utf-8", "replace")
            topics = [name for name, pattern in MARKER_TOPICS.items() if pattern.search(line)]
            if not topics:
                continue
            text = sanitize_marker(line, secrets)
            if not text or text in seen:
                continue
            seen.add(text)
            markers.append({"topics": topics, "text": text})
    return markers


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
            if handle.is_file(SYSTEM_HIVE):
                candidates.append(device)
        finally:
            handle.umount("/")
    if len(candidates) != 1:
        raise OverlayError(
            f"Expected exactly one Windows NTFS filesystem in the overlay, found {len(candidates)}"
        )
    root = candidates[0]
    if writable:
        handle.mount(root, "/")
    else:
        handle.mount_ro(root, "/")
    if not (handle.is_dir(WINDOWS) and handle.is_dir(CONFIG_DIR) and handle.is_file(SYSTEM_HIVE)):
        raise OverlayError("Overlay does not hold the expected Windows system layout")
    return root


def matching_child(handle, node, name):
    """Find one child key by case-insensitive name, enumerating only."""
    children = handle.hivex_node_children(node)
    if len(children) > MAX_CHILD_NODES:
        raise OverlayError("Registry node has an implausible number of child keys")
    found = [
        handle_field(child, "hivex_node_h")
        for child in children
        if text(handle.hivex_node_name(handle_field(child, "hivex_node_h"))).casefold() == name.casefold()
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
        if text(handle.hivex_value_key(handle_field(value, "hivex_value_h"))).casefold() == name.casefold()
    ]
    if len(found) > 1:
        raise OverlayError(f"Registry node holds more than one {name} value")
    return found[0] if found else 0


def registry_pointer(handle):
    """Report only whether the higher-precedence registry pointer is present."""
    handle.hivex_open(SYSTEM_HIVE)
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


def stage_answer(handle, answer):
    """Install the generated answer at implicit search order 2, or refuse."""
    if type(answer) is not bytes or not answer or len(answer) > ANSWER_LIMIT:
        raise OverlayError("Refusing to stage an empty or oversized guest answer")
    pointer = registry_pointer(handle)
    if pointer is not None:
        raise OverlayError(
            f"A higher-precedence setup answer pointer already exists at {POINTER_LOCATION}"
        )
    competing = [name for name in COMPETING_NAMES if handle.exists(f"{ANSWER_DIR}/{name}")]
    if competing:
        raise OverlayError(
            "A higher-precedence answer file already exists in the overlay: " + ", ".join(competing)
        )
    handle.mkdir_p(ANSWER_DIR)
    target = f"{ANSWER_DIR}/{ANSWER_NAME}"
    handle.write(target, answer)
    expected = hashlib.sha256(answer).hexdigest()
    if int(handle.filesize(target)) != len(answer) or text(handle.checksum("sha256", target)) != expected:
        raise OverlayError("Staged guest answer does not read back as the generated input")
    return {
        "location": LOCATION,
        "implicit_search_order": SEARCH_ORDER,
        "bytes": len(answer),
        "sha256": expected,
        "registry_pointer_present": False,
        "cached_panther_answer_present": bool(handle.exists(CACHED_ANSWER)),
        "competing_answers": [],
    }


def finish(handle):
    """Flush and release the appliance; teardown never masks an earlier error."""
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
        mount_windows(handle, writable=True)
        record = stage_answer(handle, answer)
        with tempfile.TemporaryDirectory(prefix="ncd051-answer-", dir=scratch) as local:
            readback = Path(local) / "readback.xml"
            handle.download(f"{ANSWER_DIR}/{ANSWER_NAME}", str(readback))
            if readback.read_bytes() != answer:
                raise OverlayError("Staged guest answer does not read back byte for byte")
        record["readback"] = "byte-identical"
        record["support_limit"] = SUPPORT_LIMIT
        return record
    finally:
        finish(handle)


def retain_setup_markers(overlay, output, answer, scratch):
    """Retain allowlisted sanitized Panther markers from a failed boot."""
    require_private_overlay(overlay)
    secrets = answer_secrets(answer)
    record = {"support_limit": SUPPORT_LIMIT, "sources": [], "markers": [], "answers": {}}
    handle = guestfs_session(overlay, writable=False)
    try:
        mount_windows(handle, writable=False)
        record["registry_pointer"] = registry_pointer(handle)
        record["answers"]["staged"] = answer_fact(handle, f"{ANSWER_DIR}/{ANSWER_NAME}")
        record["answers"]["cached"] = answer_fact(handle, CACHED_ANSWER)
        with tempfile.TemporaryDirectory(prefix="ncd051-markers-", dir=scratch) as local:
            for name in LOG_FILES:
                guest_path = f"{PANTHER}/{name}"
                if not handle.is_file(guest_path):
                    record["sources"].append({"file": windows_path(guest_path), "present": False})
                    continue
                size = int(handle.filesize(guest_path))
                if size > LOG_LIMIT:
                    record["sources"].append(
                        {"file": windows_path(guest_path), "present": True, "bytes": size,
                         "retained": "exceeds-bound"}
                    )
                    continue
                copy = Path(local) / name
                handle.download(guest_path, str(copy))
                found = scan_markers(copy, secrets, MAX_MARKERS - len(record["markers"]))
                record["sources"].append(
                    {"file": windows_path(guest_path), "present": True, "bytes": size,
                     "markers": len(found)}
                )
                record["markers"].extend(found)
    finally:
        finish(handle)
    Path(output, "setup-markers.json").write_text(
        json.dumps(record, indent=2) + "\n", encoding="utf-8"
    )
    return record
