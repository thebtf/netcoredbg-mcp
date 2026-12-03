"""Freeze or verify the installed Windows x64 MCP contract of the released Python CLI.

Set NETCOREDBG_PATH to an installed netcoredbg.exe (not launched by this check).
Run with Python, Git, uv, CPython 3.12.12 and the v0.23.17 Git release available.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from .installed_reference_compare import differences, verify_negative_controls

TESTS = Path(__file__).resolve().parent
REFERENCE = TESTS / "fixtures" / "installed_python_0.23.17"
RELEASE = "0532ba3b77daf7b1604d86d54c91b7a05a0d7e50"
WHEEL = "netcoredbg_mcp-0.23.17-py3-none-any.whl"
DIGEST = "84f2623d8b641247bb981a61c7458519330cd197390e37790ddf4eb218114cb2"
SOURCE = "https://pypi.org/pypi/netcoredbg-mcp/0.23.17/json"
FILES = ("catalog.json", "observations.json")


def run(*argv: str | Path, cwd: Path, timeout: int | None = 120) -> None:
    subprocess.run(argv, cwd=cwd, check=True, timeout=timeout)


def fetch_wheel(scratch: Path) -> Path:
    with urllib.request.urlopen(SOURCE, timeout=30) as reply:
        release = json.load(reply)
    (record,) = (r for r in release["urls"] if r["filename"] == WHEEL and not r["yanked"])
    if record["digests"]["sha256"] != DIGEST or not record["url"].startswith(
        "https://files.pythonhosted.org/"
    ):
        raise ValueError("unexpected public release metadata")
    wheel = scratch / WHEEL
    with urllib.request.urlopen(record["url"], timeout=30) as reply, wheel.open("xb") as out:
        shutil.copyfileobj(reply, out)
    if hashlib.sha256(wheel.read_bytes()).hexdigest() != DIGEST:
        raise ValueError("published wheel digest mismatch")
    return wheel


def release_dependencies(scratch: Path) -> Path:
    lock = scratch / "lock"
    lock.mkdir()
    for name in ("pyproject.toml", "uv.lock"):
        content = subprocess.check_output(["git", "show", f"{RELEASE}:{name}"], cwd=TESTS)
        (lock / name).write_bytes(content)
    out = lock / "dependencies.txt"
    subprocess.run(
        ["uv", "export", "--frozen", "--no-dev", "--no-emit-project", "--output-file", out],
        cwd=lock,
        stdout=subprocess.DEVNULL,
        check=True,
        timeout=60,
    )
    return out


def install_reference(root: Path, wheel: Path, requirements: Path) -> tuple[Path, Path]:
    root.mkdir()
    venv = root / "env"
    scripts = venv / ("Scripts" if os.name == "nt" else "bin")
    python = scripts / ("python.exe" if os.name == "nt" else "python")
    run("uv", "venv", "--python", "3.12.12", venv, cwd=root)
    install = ("uv", "pip", "install", "--python", python, "--link-mode", "copy")
    run(*install, "--require-hashes", "-r", requirements, cwd=root)
    run(*install, "--no-deps", wheel, cwd=root)
    run("uv", "pip", "check", "--python", python, cwd=root)
    return python, scripts / ("netcoredbg-mcp.exe" if os.name == "nt" else "netcoredbg-mcp")


def install_and_capture(root: Path, wheel: Path, requirements: Path, debugger: Path) -> Path:
    python, _ = install_reference(root, wheel, requirements)
    output = root / "captured"
    # Only the consumer owns the live subprocess tree and its shutdown deadline.
    run(
        python,
        "-I",
        TESTS / "installed_reference_consumer.py",
        wheel,
        output,
        debugger,
        cwd=root,
        timeout=None,
    )
    return output


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def compare(expected: Path, observed: Path) -> None:
    for name in FILES:
        changed = differences(read_json(expected / name), read_json(observed / name))
        if changed:
            raise ValueError(f"{name} contract differs:\n" + "\n".join(changed))


def publish_capture(captured: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        ready = Path(tmp) / "complete"
        ready.mkdir()
        for name in FILES:
            shutil.copyfile(captured / name, ready / name)
        # Windows rename refuses an existing destination, including one created during capture.
        ready.rename(target)


def release_counts(catalog: dict) -> dict:
    expected = {"tools": 135, "prompts": 8, "resources": 4, "resourceTemplates": 0}
    counts = {key: len(catalog[key]) for key in expected}
    if counts != expected:
        raise ValueError(f"incomplete catalog for the pinned release: {counts}")
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--verify", action="store_true", help="compare both captures to the frozen reference"
    )
    mode.add_argument(
        "--capture", type=Path, help="write a new reference; destination must not exist"
    )
    parser.add_argument("--scratch-parent", type=Path, default=TESTS.parent / ".work" / "tmp")
    args = parser.parse_args()
    if os.name != "nt" or platform.machine().lower() not in {"amd64", "x86_64"}:
        parser.error("this baseline is scoped to Windows x64")
    configured = os.environ.get("NETCOREDBG_PATH") or shutil.which("netcoredbg")
    if not configured or not Path(configured).is_file():
        parser.error("set NETCOREDBG_PATH to a local debugger to prevent automatic provisioning")
    if args.capture and args.capture.exists():
        parser.error("capture destination already exists")
    args.scratch_parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(prefix="installed-reference-", dir=args.scratch_parent) as tmp:
        root = Path(tmp).resolve()
        wheel = fetch_wheel(root)
        requirements = release_dependencies(root)
        debugger = Path(configured).resolve(strict=True)
        first = install_and_capture(root / "first", wheel, requirements, debugger)
        second = install_and_capture(root / "second", wheel, requirements, debugger)
        compare(first, second)
        catalog = read_json(first / FILES[0])["catalog"]
        counts = release_counts(catalog)
        controls = verify_negative_controls(catalog)
        if args.verify:
            compare(REFERENCE, first)
        else:
            publish_capture(first, args.capture)
        print(
            json.dumps(
                {
                    "wheel_sha256": DIGEST,
                    "independent_installs": 2,
                    "counts": counts,
                    "controls": controls,
                    "verified_frozen_reference": args.verify,
                }
            )
        )


if __name__ == "__main__":
    main()
