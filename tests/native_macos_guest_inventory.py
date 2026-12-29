"""Bounded stock macOS observations for a dedicated guest, not guest qualification.

The controller runs the command through its already authorized transport. It must
require exit zero, empty stderr, a 30-second wall deadline and the corresponding
byte cap, and retain the original streams privately. Publish only checker results.

Use a separate macOS 15.5+ Intel or Arm guest booted from the trusted clean image,
with SIP and all default protections intact, a dedicated non-root SSH account in
/Users, no Xcode/CLT, no added mounts and no other work under that account. Compare
pre/post scans within the same authenticated guest boot and installation. The scan
excludes protected home-library subtrees, unlisted locations, other mounts, and
symlink targets. Names are clues, not identification of arbitrary renamed runtimes.
The Apple-signed system python3 path is reported without invoking it. Its signature
is not proof of what it would do.

Use the canonical package executable path and authenticated file digest, and get
PIDs from the owned session. Collect while each relevant process is held live.
Darwin lsof records visible file-backed text mappings, including device/inode/path.
These are snapshots, not exec events, and do not enumerate all dyld images, CLR
assemblies or anonymous/deleted mappings. The two explicit control invocations
only prove their own outcomes. Complete successful and failed process-attempt
coverage is still required separately and must never be inferred from this module.
"""

from __future__ import annotations

import re
import shlex
from pathlib import PurePosixPath

COLLECTION_TIMEOUT = 30
INVENTORY_LIMIT = 4_096
PROCESS_LIMIT = 1_048_576
_ARCH = {"macos-x64": (b"x86_64", {b"", b"0"}), "macos-arm64": (b"arm64", {b"1"})}
_ROOTS = (
    "/bin", "/sbin", "/usr/bin", "/usr/sbin", "/Applications", "/Library/Frameworks",
    "/Library/Python", "/opt", "/usr/local", '"$HOME"', '"$HOME/Library/Python"',
    '"$HOME/Library/Frameworks"',
)
_HOME_INDEX = _ROOTS.index('"$HOME"')
_ATTEMPT = re.compile(
    rb"env: /private/tmp/ncd-mac\.[A-Za-z0-9]{10}/python3: No such file or directory"
)
_RUNTIME = re.compile(rb"(?:lib)?(?:python|pypy).*|(?:uvx?|conda|pyenv|brew)", re.IGNORECASE)
_PROCESS_END = b"ncd-mac-process-end-v1\0"


def _require(condition, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _command(script: str) -> str:
    return (
        '/usr/bin/env -i HOME="$HOME" LC_ALL=C PATH=/usr/bin:/bin:/usr/sbin:/sbin '
        '/bin/bash --noprofile --norc -c ' + shlex.quote("set -euo pipefail\n" + script)
    )


def inventory_command() -> str:
    """Return the same stock-tool command for the before and after inventories."""
    return _command(r"""
[[ "$(/usr/bin/uname -s)" == Darwin && "$HOME" == /Users/* && -d "$HOME" && ! -L "$HOME" ]]
uid=$(/usr/bin/id -u)
[[ "$uid" -gt 0 ]]
arch=$(/usr/bin/uname -m)
arm=$(/usr/sbin/sysctl -i -n hw.optional.arm64)
translated=$(/usr/sbin/sysctl -i -n sysctl.proc_translated)
version=$(/usr/bin/sw_vers -productVersion)

if developer=$(/usr/bin/xcode-select -p 2>&1); then
    developer=present
else
    case "$developer" in
        'xcode-select: error: '[Uu]'nable to get active developer directory'*|\
        'xcode-select: error: no developer directory found'*) developer=absent ;;
        *) exit 1 ;;
    esac
fi
clt=absent
if [[ -e /Library/Developer/CommandLineTools || -L /Library/Developer/CommandLineTools ]]; then
    clt=present
fi
receipts=$(/usr/sbin/pkgutil --pkgs | /usr/bin/awk '
    /^com\.apple\.pkg\.CLTools_|^org\.python\./ { found=1 }
    END { print found ? "present" : "absent" }')
shim=absent
if [[ -e /usr/bin/python3 || -L /usr/bin/python3 ]]; then
    [[ -f /usr/bin/python3 && ! -L /usr/bin/python3 ]]
    /usr/bin/codesign --verify -R='anchor apple' /usr/bin/python3
    shim=apple-signed-unexecuted
fi
printf '%s\0' ncd-mac-inventory-v1 "$uid" "$arch" "$arm" "$translated" "$version" \
    "$developer" "$clt" "$receipts" "$shim"
for root in """ + " ".join(_ROOTS) + r"""; do
    if [[ -L "$root" ]]; then
        printf '%s\0' link
    elif [[ ! -e "$root" ]]; then
        printf '%s\0' absent
    else
        [[ -d "$root" ]]
        found=$(/usr/bin/find -P -x "$root" \
            \( -path "$HOME/Library" -o -path "$HOME/.Trash" \) -prune -o \
            ! -path "$root" ! -path /usr/bin/python3 \
            \( -iname 'python*' -o -iname 'libpython*' -o -iname 'pypy*' -o -iname 'libpypy*' \
                -o -iname 'xcode*.app' -o -iname uv -o -iname uvx -o -iname pyenv \
                -o -iname brew -o -iname conda \) -print -quit)
        if [[ -n "$found" ]]; then printf '%s\0' found; else printf '%s\0' scanned; fi
    fi
done

umask 077
dir=$(/usr/bin/mktemp -d /private/tmp/ncd-mac.XXXXXXXXXX)
trap '/bin/rmdir "$dir"' EXIT
/usr/bin/true
status=0
reason=$(/usr/bin/env "$dir/python3" --version 2>&1) || status=$?
/bin/rmdir "$dir"
trap - EXIT
printf '%s\0' stock-exit-0 "$status" "$reason" ncd-mac-inventory-end-v1
""")


def check_inventory(stdout: bytes, *, platform: str) -> dict:
    """Check the bounded inventory and explicit controls without declaring a clean guest."""
    _require(len(stdout) <= INVENTORY_LIMIT, "Inventory exceeded the private evidence cap")
    fields = stdout.split(b"\0")
    _require(len(fields) == len(_ROOTS) + 15 and fields[0] == b"ncd-mac-inventory-v1"
             and fields[-2:] == [b"ncd-mac-inventory-end-v1", b""], "Incomplete guest inventory")
    _, uid, arch, arm, translated, version, developer, clt, receipts, shim, *tail = fields
    scopes, (positive, status, reason, _, _) = tail[:-5], tail[-5:]
    _require(re.fullmatch(rb"[1-9][0-9]{0,9}", uid), "Inventory requires an unprivileged user")
    _require(platform in _ARCH and arch == _ARCH[platform][0] and arm in _ARCH[platform][1]
             and translated in {b"", b"0"},
             "Guest architecture is wrong, translated or indeterminate")
    _require(re.fullmatch(rb"[0-9]{1,3}\.[0-9]{1,3}(?:\.[0-9]{1,3})?", version)
             and tuple(map(int, version.split(b"."))) >= (15, 5),
             "Unsupported native macOS version")
    _require(developer == clt == receipts == b"absent",
             "Developer tools or Python receipts were detected")
    _require(shim in {b"absent", b"apple-signed-unexecuted"}, "Unknown system Python command")
    _require(b"found" not in scopes, "A runtime or developer-tool name was found")
    _require(all(s == b"scanned" for s in (*scopes[:4], scopes[_HOME_INDEX]))
             and all(s in {b"scanned", b"absent"} for s in scopes),
             "Inventory scope was not inspected")
    _require(positive == b"stock-exit-0" and status == b"127" and _ATTEMPT.fullmatch(reason),
             "The explicit missing interpreter invocation did not reach ENOENT")
    return {
        "platform": platform,
        "macOS": version.decode("ascii"),
        "scannedScopes": scopes.count(b"scanned"),
        "systemPython3": shim.decode("ascii"),
        "controls": {"stockInvocation": "exit-0", "missingInterpreter": "exec-enoent"},
        "continuousAttemptCoverage": "not-observed",
    }


def _pid(pid: int) -> None:
    _require(type(pid) is int and 0 < pid < 2**31, "Expected one live process ID")


def _guest_path(path: str) -> None:
    posix = PurePosixPath(path)
    _require(posix.is_absolute() and posix.root == "/" and posix.as_posix() == path
             and ".." not in posix.parts and not any(ord(c) < 32 for c in path),
             "Expected a canonical absolute guest executable path")


def process_command(pid: int, expected_executable: str) -> str:
    """Snapshot one live PID of the SSH account and hash the nominated executable."""
    _pid(pid)
    _guest_path(expected_executable)
    return _command(f"pid={pid}\nimage={shlex.quote(expected_executable)}\n" + r"""
[[ "$(/usr/bin/uname -s)" == Darwin ]]
uid=$(/usr/bin/id -u)
[[ "$uid" -gt 0 && -f "$image" && -x "$image" && ! -L "$image" ]]
ps_row() { /bin/ps -ww -p "$pid" -o pid= -o uid= -o lstart=; }
file_key() { /usr/bin/stat -f '%d %i %z %m %c' "$image"; }
before=$(ps_row)
read -r observed_pid observed_uid started <<< "$before"
[[ "$observed_pid" == "$pid" && "$observed_uid" == "$uid" && -n "$started" ]]
identity=$(file_key)
hash=$(/usr/bin/shasum -a 256 < "$image")
read -r digest ignored <<< "$hash"
printf '%s\0' ncd-mac-process-v1 "$before" "$identity" "$digest"
/usr/sbin/lsof -nP -a -p "$pid" -d txt -F0pftDin
after=$(ps_row)
identity_after=$(file_key)
printf '%s\0' ncd-mac-process-end-v1 "$after" "$identity_after"
""")


def _text_mappings(raw: bytes, pid: int) -> dict[bytes, tuple[int, int]]:
    _require(raw.endswith(b"\0\n"), "Incomplete Darwin lsof text mappings")
    groups = raw[:-2].split(b"\0\n")
    _require(groups[0] == f"p{pid}".encode("ascii") and len(groups) > 1,
             "lsof did not return text mappings for the nominated PID")
    mappings = {}
    for group in groups[1:]:
        parts = group.split(b"\0")
        fields = {part[:1]: part[1:] for part in parts}
        _require(parts[0] == b"ftxt" and len(parts) == len(fields) == 5
                 and fields.keys() == {b"f", b"t", b"D", b"i", b"n"}
                 and fields[b"t"] == b"REG" and re.fullmatch(rb"0x[0-9a-fA-F]{1,8}", fields[b"D"])
                 and re.fullmatch(rb"[1-9][0-9]{0,19}", fields[b"i"])
                 and fields[b"n"].startswith(b"/"), "Ambiguous or incomplete Darwin text mapping")
        path = fields[b"n"]
        _require(path not in mappings, "Darwin returned multiple identities for a mapped path")
        _require(not any(_RUNTIME.fullmatch(part) for part in path.split(b"/")),
                 "A mapped image has an interpreter or runtime name")
        mappings[path] = (int(fields[b"D"], 16), int(fields[b"i"]))
    return mappings


def check_process(stdout: bytes, *, pid: int, uid: int,
                  expected_executable: str, expected_sha256: str) -> dict:
    """Bind a live file-backed text mapping to the package executable bytes."""
    _pid(pid)
    _require(type(uid) is int and 0 < uid < 2**32, "Expected the dedicated SSH UID")
    _guest_path(expected_executable)
    _require(re.fullmatch(r"[0-9a-f]{64}", expected_sha256), "Expected authenticated host digest")
    _require(len(stdout) <= PROCESS_LIMIT, "Process observation exceeded the private evidence cap")
    header = stdout.split(b"\0", 4)
    _require(len(header) == 5 and header[0] == b"ncd-mac-process-v1", "Incomplete process header")
    _, before, identity, digest, body = header
    raw, end, trailer = body.rpartition(_PROCESS_END)
    _require(end and trailer == before + b"\0" + identity + b"\0",
             "Process or file identity changed")
    row = re.fullmatch(rb"\s*([0-9]+)\s+([0-9]+)\s+([A-Za-z]{3} [A-Za-z]{3} +[0-9]{1,2} "
                       rb"[0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}) *", before)
    _require(row and row.group(1, 2) == (str(pid).encode(), str(uid).encode()),
             "Process did not match the owned PID and UID")
    key = re.fullmatch(rb"([1-9][0-9]{0,9}) ([1-9][0-9]{0,19})(?: [0-9]{1,20}){3}", identity)
    _require(key and digest == expected_sha256.encode("ascii"),
             "Package executable digest or vnode not proved")
    mappings = _text_mappings(raw, pid)
    _require(mappings.get(expected_executable.encode("utf-8")) == tuple(map(int, key.group(1, 2))),
             "Nominated package executable did not match a live text mapping by path and vnode")
    return {
        "executableSha256": expected_sha256,
        "fileBackedTextMappings": len(mappings),
        "continuousAttemptCoverage": "not-observed",
    }
