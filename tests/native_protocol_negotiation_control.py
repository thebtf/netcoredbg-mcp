"""Headless hosted control for the negotiation observer's process family."""

import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from . import native_installed_pair as pair
from .native_expression_family import consumer_family, family_empty, wait_for_family
from .native_protocol_qualification_job import hosted
from .native_replacement_verify import require

MODULE = "tests.native_protocol_negotiation_control"
WAIT_FOR_EOF = "import sys; sys.stdin.buffer.read()"
WAIT_FOR_RELEASE = """\
import sys
import time
from pathlib import Path
release = Path(sys.argv[1])
end = time.monotonic() + 15
while not release.exists() and time.monotonic() < end:
    time.sleep(.025)
"""
SPAWN_AFTER_EOF = """\
import subprocess
import sys
sys.stdin.buffer.read()
subprocess.Popen([sys.executable, '-B', '-c', sys.argv[1], sys.argv[2]],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                 creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
"""


def observe(platform, release):
    with consumer_family(windows_liveness=True) as family:
        subprocess.run([sys.executable, "-B", "-c", SPAWN_AFTER_EOF, WAIT_FOR_RELEASE, str(release)],
                       input=b"", check=True, timeout=8,
                       creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
        try:
            live = family()
            expected = ({"kind": "private-self-job"} if platform == "windows-x64"
                        else {"kind": "child-subreaper", "waitStatus": "child-live"})
            require(all(live.get(key) == value for key, value in expected.items()),
                    f"The descendant created after EOF escaped the observer: {live}")
            if platform == "windows-x64":
                processes = live["jobLiveness"]
                require(processes["stable"] and sum(row["state"] == "running" for row in processes["members"]) == 2,
                        f"The member scan did not observe the late child alongside the observer: {live}")
        finally:
            release.touch()
        drained = asyncio.run(wait_for_family(platform, family, family()))
        require(family_empty(platform, drained), f"The controlled family did not drain: {drained}")
        print(json.dumps({"lateChild": live, "drained": drained}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=("windows-x64", "linux-x64"))
    parser.add_argument("--observe", type=Path)
    args = parser.parse_args()
    hosted(args.platform)
    if args.observe is not None:
        require(args.observe.resolve() == args.observe and args.observe.is_relative_to(pair.runner_temp())
                and not args.observe.exists(), "Expected a fresh release marker in hosted scratch")
        observe(args.platform, args.observe)
        return
    with tempfile.TemporaryDirectory(prefix="ncd043-eof-control-", dir=pair.runner_temp()) as scratch:
        # The sibling stays live until after the worker proves its own family empty.
        with subprocess.Popen([sys.executable, "-B", "-c", WAIT_FOR_EOF], stdin=subprocess.PIPE) as sibling:
            try:
                subprocess.run([sys.executable, "-B", "-m", MODULE, args.platform,
                                "--observe", str(Path(scratch) / "release")], check=True, timeout=20)
                require(sibling.poll() is None, "The sibling retired during the worker's lifetime")
            finally:
                sibling.communicate(timeout=5)


if __name__ == "__main__":
    main()
