"""Compare an installed public wheel to the contents of a standalone native package."""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import re
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

from .installed_python_reference import (
    DIGEST,
    REFERENCE,
    WHEEL,
    compare,
    fetch_wheel,
    install_and_capture,
    release_dependencies,
)
from .native_replacement_probe import capture as probe
from .native_replacement_verify import (
    HOST,
    evidence,
    identity,
    load,
    rebuild,
    require,
    save,
    sha256,
    verify_output,
)


def release_settings(wheel):
    """Collect public switch and environment spellings, never their live values."""
    require(sha256(wheel) == DIGEST, "wrong installed reference wheel")
    flags = []
    env = []
    with zipfile.ZipFile(wheel) as archive:
        for name in sorted(archive.namelist()):
            if not name.startswith("netcoredbg_mcp/") or not name.endswith(".py"):
                continue
            for node in ast.walk(ast.parse(archive.read(name), filename=name)):
                found = None
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    func = ast.unparse(node.func)
                    if node.func.attr == "add_argument":
                        for arg in node.args:
                            if (
                                isinstance(arg, ast.Constant)
                                and isinstance(arg.value, str)
                                and arg.value.startswith("-")
                            ):
                                flags.append(
                                    {
                                        "name": arg.value,
                                        "source": f"{name}:{node.lineno}",
                                        "definition": ast.unparse(node),
                                    }
                                )
                    elif func in ("os.getenv", "os.environ.get") and node.args:
                        found = node.args[0]
                elif isinstance(node, ast.Subscript) and ast.unparse(node.value) == "os.environ":
                    found = node.slice
                if found is not None:
                    env.append(
                        {
                            "name": ast.unparse(found)
                            if not isinstance(found, ast.Constant)
                            else found.value,
                            "source": f"{name}:{node.lineno}",
                            "literal": isinstance(found, ast.Constant),
                        }
                    )
    require(flags and env, "no installed CLI/config source observations")
    return {"wheelSha256": DIGEST, "cli": flags, "environment": env}


def unpack(package, root):
    root.mkdir()
    with zipfile.ZipFile(package) as archive:
        for member in archive.infolist():
            name = member.filename
            path = PurePosixPath(name)
            require(
                not path.is_absolute()
                and ".." not in path.parts
                and ":" not in name
                and "\\" not in name,
                "invalid native package path",
            )
            require(
                (member.external_attr >> 16) & 0o170000 != 0o120000,
                "unexpected link in native package",
            )
        archive.extractall(root)
    return root / HOST


def capture_run(args, stamp):
    args.output.mkdir()
    (args.output / "raw").mkdir()
    (args.output / "traces").mkdir()
    save(args.output / "identity.json", stamp)
    with tempfile.TemporaryDirectory(
        dir=args.scratch_parent, prefix="installed-parity-"
    ) as scratch:
        root = Path(scratch).resolve()
        install = args.reference_root.resolve() if args.reference_root else root
        if args.reference_root:
            wheel = install / WHEEL
            captured = install / "reference" / "captured"
        else:
            wheel = fetch_wheel(install)
            captured = install_and_capture(
                install / "reference", wheel, release_dependencies(install), args.debugger
            )
        settings = release_settings(wheel)
        compare(REFERENCE, captured)
        reference = install / "reference" / "env" / "Scripts" / "netcoredbg-mcp.exe"
        native = unpack(args.package, root / "native")
        require(sha256(native) == stamp["hostSha256"], "extracted host differs from packaged bytes")
        raw = {
            "released-catalog": load(captured / "catalog.json"),
            "released-observations": load(captured / "observations.json"),
            "settings": settings,
        }
        for name, value in raw.items():
            save(args.output / "raw" / f"{name}.json", value)
        for label, exe in (("reference", reference), ("candidate", native)):
            arguments = ["--legacy-compat"] if label == "candidate" else []
            raw[label] = asyncio.run(
                probe(exe, arguments, args.debugger.resolve(), root / (label + "-probe"))
            )
            save(args.output / "raw" / f"{label}.json", raw[label])
    ledger, records = rebuild(raw, stamp)
    traces, summary = evidence(raw, stamp, ledger, records)
    save(args.output / "ledger.json", ledger)
    for name, value in traces.items():
        save(args.output / name, value)
    save(args.output / "summary.json", summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("capture", "verify", "receipt"):
        sub = commands.add_parser(command)
        for option in ("package", "output"):
            sub.add_argument("--" + option, type=Path, required=True)
        for option in ("source-sha", "runner-image"):
            sub.add_argument("--" + option, required=True)
        for option in ("run-id", "attempt", "job-id"):
            sub.add_argument("--" + option, type=int, required=True)
        if command == "capture":
            sub.add_argument("--debugger", type=Path, required=True)
            sub.add_argument("--scratch-parent", type=Path, required=True)
            sub.add_argument(
                "--reference-root",
                type=Path,
                help="reuse an existing locally captured wheel installation",
            )
        if command == "receipt":
            sub.add_argument("--archive-sha256", required=True)
    args = parser.parse_args()
    stamp = identity(
        args.package, args.source_sha, args.runner_image, args.run_id, args.attempt, args.job_id
    )
    if args.command == "capture":
        capture_run(args, stamp)
    summary = verify_output(args.output, stamp)
    if args.command == "capture":
        from .native_replacement_controls import exercise

        print("Rejected controls: " + ", ".join(exercise(args.output, stamp)))
    if args.command == "receipt":
        require(
            re.fullmatch("[a-f0-9]{64}", args.archive_sha256), "missing evidence archive digest"
        )
        print(
            "NATIVE_REPLACEMENT_EVIDENCE "
            + json.dumps({**summary, "archiveSha256": args.archive_sha256}, separators=(",", ":"))
        )
    else:
        print(
            f"Bootstrap passed. Product: {summary['productStatus']}. "
            f"Case set: {summary['caseSetSha256']}"
        )


if __name__ == "__main__":
    main()
