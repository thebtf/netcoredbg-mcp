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
    compare,
    fetch_wheel,
    install_and_capture,
    release_dependencies,
)
from .native_replacement_controls import exercise
from .native_replacement_probe import capture as probe
from .native_replacement_verify import (
    HOST,
    check_equal,
    evidence,
    identity,
    load,
    rebuild,
    require,
    save,
    sha256,
    verify_output,
)


def cli_spellings(call, function):
    options = {key.arg: key.value for key in call.keywords}
    if function == "argparse.ArgumentParser":
        add_help = options.get("add_help")
        if add_help is None or isinstance(add_help, ast.Constant) and add_help.value is True:
            return ["-h", "--help"]
    elif call.func.attr == "add_argument":
        names = [
            arg.value
            for arg in call.args
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
        ]
        choices = options.get("choices")
        if names and not names[0].startswith("-") and isinstance(choices, (ast.List, ast.Tuple)):
            return [
                choice.value
                for choice in choices.elts
                if isinstance(choice, ast.Constant) and isinstance(choice.value, str)
            ]
        return names
    return []


def release_settings(wheel):
    """Collect public switch and environment spellings, never their live values."""
    require(sha256(wheel) == DIGEST, "wrong installed reference wheel")
    flags = []
    env = []
    config = []
    with zipfile.ZipFile(wheel) as archive:
        for name in sorted(archive.namelist()):
            if not name.startswith("netcoredbg_mcp/") or not name.endswith(".py"):
                continue
            for node in ast.walk(ast.parse(archive.read(name), filename=name)):
                found = None
                if (
                    name == "netcoredbg_mcp/utils/project.py"
                    and isinstance(node, ast.AnnAssign)
                    and isinstance(node.target, ast.Name)
                    and node.target.id == "env_var_names"
                    and node.value is not None
                ):
                    env.extend(
                        {
                            "name": literal.value,
                            "source": f"{name}:{literal.lineno}",
                            "literal": True,
                        }
                        for literal in ast.walk(node.value)
                        if isinstance(literal, ast.Constant) and isinstance(literal.value, str)
                    )
                if (
                    name == "netcoredbg_mcp/setup/netcoredbg.py"
                    and isinstance(node, ast.Assign)
                    and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Subscript)
                    and isinstance(node.targets[0].value, ast.Name)
                    and node.targets[0].value.id == "config"
                    and isinstance(node.targets[0].slice, ast.Constant)
                    and isinstance(node.value, ast.Dict)
                ):
                    section = node.targets[0].slice.value
                    config.extend(
                        {
                            "name": f"{section}.{key.value}",
                            "source": f"{name}:{key.lineno}",
                            "file": "~/.netcoredbg-mcp/config.json",
                        }
                        for key in node.value.keys
                        if isinstance(key, ast.Constant) and isinstance(key.value, str)
                    )
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    func = ast.unparse(node.func)
                    if node.func.attr == "add_argument" or func == "argparse.ArgumentParser":
                        flags.extend(
                            {
                                "name": spelling,
                                "source": f"{name}:{node.lineno}",
                                "definition": ast.unparse(node),
                            }
                            for spelling in cli_spellings(node, func)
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
    return {"wheelSha256": DIGEST, "cli": flags, "environment": env, "config": config}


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
        wheel = fetch_wheel(root)
        captured = install_and_capture(
            root / "reference", wheel, release_dependencies(root), args.debugger
        )
        settings = release_settings(wheel)
        compare(REFERENCE, captured)
        reference = root / "reference" / "env" / "Scripts" / "netcoredbg-mcp.exe"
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
        if command == "receipt":
            sub.add_argument("--archive-sha256", required=True)
    args = parser.parse_args()
    stamp = identity(
        args.package, args.source_sha, args.runner_image, args.run_id, args.attempt, args.job_id
    )
    if args.command == "capture":
        capture_run(args, stamp)
    summary = verify_output(args.output, stamp)
    controls = {"identity": stamp, "rejections": exercise(args.output, stamp)}
    controls_path = args.output / "controls.json"
    if args.command == "capture":
        save(controls_path, controls)
        print("Rejected controls: " + ", ".join(row["control"] for row in controls["rejections"]))
    else:
        check_equal(load(controls_path), controls, "archived control replay")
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
