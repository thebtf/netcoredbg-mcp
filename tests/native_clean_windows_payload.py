from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
from zipfile import ZipFile

UPLOAD_SHA256 = "dc0489bf20077d3c21355f480af611c261518f258ede5daaac572496ad5d0585"
CANDIDATE_SHA256 = "108ee8507944f29cd066e76fb3bb498faa196f34a2549bbb70e3fc9ac82c7ea7"


def stage_candidate(archive: Path, payload: Path) -> None:
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != UPLOAD_SHA256:
            raise ValueError("Registered Windows package upload SHA-256 mismatch")
        stream.seek(0)
        with ZipFile(stream) as wrapper:
            if wrapper.namelist() != ["candidate.zip"]:
                raise ValueError("Expected one candidate.zip in the original Windows upload")
            digest = hashlib.sha256()
            candidate = payload / "candidate.zip"
            with wrapper.open("candidate.zip") as source, candidate.open("xb") as dest:
                while chunk := source.read(1024 * 1024):
                    digest.update(chunk)
                    dest.write(chunk)
    candidate_sha = digest.hexdigest()
    if candidate_sha != CANDIDATE_SHA256:
        raise ValueError("Installed Windows package SHA-256 mismatch")
    with (payload / "candidate.sha256").open("x", encoding="ascii", newline="\n") as stamp:
        stamp.write(candidate_sha + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage the accepted Windows package")
    parser.add_argument("archive", type=Path)
    parser.add_argument("payload", type=Path)
    args = parser.parse_args()
    stage_candidate(args.archive, args.payload)


if __name__ == "__main__":
    main()
