"""Private hosted ETW evidence for the original WPF diagnostics publisher."""

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from pathlib import PureWindowsPath
from typing import cast

LABELS = ("live", "conflict")
LOSSES = ("eventsLost", "logBuffersLost", "realTimeBuffersLost", "sourceEventsLost")


def require(condition, reason):
    if not condition:
        raise ValueError(f"WPF publication: {reason}")


def validate_publication(witness, pid, birth, phase, paths, snapshots):
    require((witness["kind"], witness["pid"], witness["birth"], witness["phase"], witness["stopped"])
            == ("publication", pid, birth, phase, True), "wrong original lifetime, phase or trace session")
    require(pid > 0 and birth > 0 and witness["hwnd"] > 0 and witness["tid"] > 0
            and witness["observerPid"] > 0 and witness["observerPid"] != pid,
            "missing original window thread or independent observer")
    require(all(witness[name] == 0 for name in LOSSES), "trace lost events")
    start, stop, events = witness["start"], witness["stop"], witness["events"]
    require(0 < start < stop and all(start < row["qpc"] < stop for row in events), "out-of-phase event")
    require(set(paths) == set(witness["files"]) == set(LABELS) and witness["volume"] > 0 and witness["rootId"] > 0
            and witness["nativeRoot"].startswith("\\Device\\"), "wrong pinned publication directory")

    def one(rows, reason):
        require(len(rows) == 1, reason)
        return rows[0]

    def completion(row, limit):
        # The kernel can reuse an IRP as soon as its OperationEnd is emitted.
        following = [event for event in events if event["irp"] == row["irp"]
                     and row["qpc"] < event["qpc"] <= limit and event["kind"] != "rename-path"]
        require(row["irp"] != 0 and following, "missing operation completion")
        first = min(event["qpc"] for event in following)
        end = one([event for event in following if event["qpc"] == first], "ambiguous operation completion")
        require(end["kind"] == "end", "ambiguous operation lifetime")
        return end

    def completed(row, limit):
        end = completion(row, limit)
        require(end["info"] == 0, "file operation did not succeed")
        return end["qpc"]

    def original(row):
        return (row["pid"], row["tid"]) == (pid, witness["tid"])

    for label in LABELS:
        path = PureWindowsPath(paths[label])
        sample, snapshot = witness["files"][label], snapshots[label]
        dest = str(PureWindowsPath(witness["nativeRoot"]) / path.name).casefold()
        temp = dest + ".tmp"
        require(path.is_absolute() and sample["path"] == str(path) and sample["volume"] == witness["volume"]
                and (sample["inode"], sample["sha256"]) == (snapshot["inode"], snapshot["sha256"])
                and sample["inode"] > 0 and re.fullmatch(r"[a-f0-9]{64}", sample["sha256"])
                and 0 < sample["length"] <= 32768 and start < sample["before"] < sample["after"] < stop,
                "independent handle did not read the archived snapshot")

        def named(row, name):
            return (row["path"] or "").casefold() == name

        path_opens = [row for row in events if row["kind"] == "open" and named(row, dest)]
        named_temps = [row for row in events if row["kind"] == "open" and named(row, temp)]
        temp_opens = [row for row in named_temps if original(row)]
        require(all(row["info"] == 1 for row in path_opens), "unexpected final-path overwrite")
        observer = one([row for row in path_opens if row["pid"] == witness["observerPid"]
                        and sample["before"] < row["qpc"] < sample["after"]], "no exact final-path open")
        read = one([row for row in events if row["kind"] == "read" and row["pid"] == observer["pid"]
                    and row["tid"] == observer["tid"] and row["fileObject"] == observer["fileObject"]
                    and observer["qpc"] < row["qpc"] < sample["after"]], "no read from the final handle")
        require(observer["fileObject"] > 0 and completed(observer, read["qpc"]) < read["qpc"]
                and read["key"] > 0 and read["offset"] == 0 and read["size"] == sample["length"],
                "final handle lacked a complete file-key read")
        completed(read, sample["after"])

        creation = one([row for row in temp_opens if row["info"] in {2, 5}],
                       "missing or ambiguous temporary file creation")
        key = read["key"]
        mutations = [row for row in events if row["key"] == key and row["qpc"] >= creation["qpc"]
                     and row["kind"] in {"write", "rename", "rename-path", "change", "delete", "link-path"}]
        require(all(row["qpc"] < sample["before"] and row["kind"] not in {"delete", "link-path"}
                    for row in mutations), "intervening file mutation")
        require(all(row["key"] == key and row["qpc"] >= creation["qpc"] for row in events
                    if row["kind"] in {"rename-path", "delete", "link-path"}
                    and (named(row, dest) or named(row, temp))), "unexpected named publication")
        write = one([row for row in mutations if row["kind"] == "write" and original(row)],
                    "missing or ambiguous original write")
        rename = one([row for row in mutations if row["kind"] == "rename"], "missing or ambiguous original rename")
        rename_path = one([row for row in mutations if row["kind"] == "rename-path"], "missing rename destination")
        require(named(rename_path, dest) and rename_path["irp"] == rename["irp"]
                and rename_path["fileObject"] == rename["fileObject"] and rename["qpc"] <= rename_path["qpc"]
                and write["offset"] == 0 and write["size"] == sample["length"], "wrong rename destination or write extent")
        require(creation["fileObject"] == write["fileObject"] and creation["fileObject"] > 0,
                "write did not originate on the exact temporary path")
        completed(creation, write["qpc"])
        opened = one([row for row in temp_opens if row["info"] == 1 and row["fileObject"] == rename["fileObject"]
                      and creation["qpc"] < row["qpc"] < rename["qpc"]], "missing or ambiguous rename handle")
        completed(opened, rename["qpc"])
        committed = completed(rename, sample["before"])
        require(completed(write, rename["qpc"]) < rename["qpc"] and rename_path["qpc"] <= committed,
                "file operations were out of order")
        for attempt in named_temps:
            if not original(attempt):
                require(committed < attempt["qpc"] and attempt["info"] == 1 and attempt["key"] == 0
                        and completion(attempt, stop)["info"] == 0xC0000034,
                        "unexpected temporary access or unproven file-name miss")
        # IRP_PAGING_IO marks cache write-back, not a second application write. The
        # following metadata update is a separate request, even when Windows reuses its IRP.
        other = [row for row in mutations if not original(row)]
        pages = [row for row in other if row["kind"] == "write"]
        require(len(pages) <= 1, "multiple foreign writes")
        if other:
            page = one(pages, "foreign or unproven intervening file mutation")
            require(page["pid"] == 4 and page["tid"] > 0 and page.get("flags", 0) & 2
                    and page["fileObject"] > 0 and page["irp"] > 0
                    and page["offset"] == 0 and page["size"] == (sample["length"] + 4095) // 4096 * 4096
                    and committed < page["qpc"], "unproven cache write-back")
            end = completed(page, sample["before"])
            if len(other) > 1:
                change = one([row for row in other if row["kind"] != "write"], "ambiguous cache bookkeeping")
                require(change["kind"] == "change" and change["qpc"] > end and change["path"] is None
                        and change["info"] in {20, 39} and all(change[k] == page[k] for k in ("pid", "tid", "fileObject", "irp"))
                        and not any(row["irp"] == page["irp"] and end < row["qpc"] < change["qpc"] for row in events),
                        "unproven cache bookkeeping")
                completed(change, sample["before"])


@asynccontextmanager
async def watch_publications(executable, pid, birth, hwnd, phase, paths, stderr_path):
    with stderr_path.open("xb") as stderr:
        observer = await asyncio.create_subprocess_exec(
            executable, "--publication", str(pid), str(birth), str(hwnd), phase, *(str(paths[label]) for label in LABELS),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=stderr,
            env={**os.environ, "NCD009_MEDIA_PUBLICATION": "1"}, limit=8 * 1024 * 1024,
        )
        writer, reader = cast(asyncio.StreamWriter, observer.stdin), cast(asyncio.StreamReader, observer.stdout)

        async def finish():
            async with asyncio.timeout(12):
                writer.write(b"stop\n")
                await writer.drain()
                writer.close()
                raw, trailing = await reader.readline(), await reader.read()
                require(await observer.wait() == 0 and raw and not trailing, "trace ended without an original receipt")
                return json.loads(raw)

        failure: BaseException | None = None
        try:
            async with asyncio.timeout(10):
                raw = await reader.readline()
                require(raw, "observer could not arm its owned ETW session")
                ready = json.loads(raw)
                require((ready["kind"], ready["pid"], ready["birth"], ready["hwnd"], ready["phase"])
                        == ("publication-ready", pid, birth, hwnd, phase), "observer armed another lifetime or phase")
            yield finish
        except BaseException as error:
            failure = error
            raise
        finally:
            writer.close()
            if observer.returncode is None:
                try:
                    async with asyncio.timeout(12):
                        await observer.wait()
                except TimeoutError:
                    if failure is None:
                        raise
                    failure.add_note("The publication observer did not exit after EOF.")
