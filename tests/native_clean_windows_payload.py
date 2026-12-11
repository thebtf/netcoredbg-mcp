from __future__ import annotations

import argparse
import hashlib
import json
import re
import struct
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

UPLOAD_SHA256 = "dc0489bf20077d3c21355f480af611c261518f258ede5daaac572496ad5d0585"
CANDIDATE_SHA256 = "108ee8507944f29cd066e76fb3bb498faa196f34a2549bbb70e3fc9ac82c7ea7"
ORIGINAL_FIXTURE_UPLOAD_SHA256 = "b1b34c1229cb8c06112cc670e81fbbb238127270fb640958419ac6b050945460"
ORIGINAL_SINGLE_FILE_SHA256 = "550d240c91115cdf5b990897d0daa0e3b74a2b2cf51c3039c4b7402083c46e66"
ORIGINAL_FIXTURE_SOURCE_SHA = "e48e2b7fb63b16c1f3d9f0b2e1d62b8c0094b1d4"
FIXTURE = "ProviderAttachFixture"
SDK = "10.0.405"
FRAMEWORK = "8.0.34"
BUNDLE_MARKER = bytes.fromhex("8b1202b96a612038727b930214d7a03213f5b9e6efae3318ee3b2dce24b36aae")
# The source revision suffix in the pinned SDK's UTF-16LE Win32 ProductVersion.
APPHOST_REVISION_OFFSET = 0x24D80
LOOSE_PROFILE = {
    f"{FIXTURE}.exe": "ad1e673f2a84863ea4100ee55502698035ad963c2e909d1f9efae3627422fc9d",
    f"{FIXTURE}.deps.json": "285a87ae8970bf2a2c28b273d91a5ecf23c26a3195ca44aeb4491691c2cc1a95",
    "Microsoft.DiaSymReader.Native.amd64.dll": "ad3e85687b8d2d2eb09d1f097fdf7095372dbb044db5b64179f2d4b8024fed2b",
    "System.IO.Compression.Native.dll": "49c9bd82f0712336134fd1583e99fa4e3f7a0ae72ed2feb09f006868b27bdff6",
    "clretwrc.dll": "ecda3e4ea900ce80631a25f7833df92ac603cceb41993c5c11a5a3705234a77a",
    "clrgc.dll": "36997e297d704f48de0dcf321c72e319f07200bbed31906771a6f01016276b09",
    "clrjit.dll": "96c827b2bb8181742a877706239d041b1b9f2938351ca328063052181b302fbc",
    "coreclr.dll": "f7e9ec0f5143e125b50b4d1f9b94be2314bcf35b85ff6d4faeffef3587c700ee",
    "createdump.exe": "6f8b3dd4fd2dedd60868f948297f20318480331590a673986ca116bbfafe9c06",
    "hostfxr.dll": "ebeab9f4bbd35a009d3850752cb1373d01b848cfcbde6ae91d6dc4f95020e8d0",
    "hostpolicy.dll": "ba2db74a7c484f3a4e389f690d9f264c8746578845daa789e100b397b063b7f0",
    "mscordaccore.dll": "325f2075997cb7126b3fa3e66fee1c597421b8bd50350d48702fbf9dbc82c04f",
    "mscordaccore_amd64_amd64_8.0.3426.52217.dll": "325f2075997cb7126b3fa3e66fee1c597421b8bd50350d48702fbf9dbc82c04f",
    "mscordbi.dll": "da6211db76faadeb73957d9513752007fc935ae1d4ddc9182c5fc275ba052585",
    "mscorrc.dll": "7f93f5e3aef5f5c94e05158d21cae12dca6164176de113776d926de55ad3cceb",
    "msquic.dll": "d363de7b6b08b3c68f0bc87ae74843cb152067a9ea589a265631895f41a0ca45",
}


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


def original_bundle_members(apphost: bytes) -> dict[str, memoryview]:
    # The pinned .NET 8 apphost uses a v6 bundle manifest and uncompressed entries.
    marker = apphost.index(BUNDLE_MARKER)
    manifest, = struct.unpack_from("<Q", apphost, marker - 8)
    major, minor, count = struct.unpack_from("<III", apphost, manifest)
    if (major, minor) != (6, 0):
        raise ValueError("Unrecognized original fixture bundle format")
    position = manifest + 12

    def string() -> str:
        nonlocal position
        size = 0
        for shift in range(0, 35, 7):
            part = apphost[position]
            position += 1
            size |= (part & 127) << shift
            if part < 128:
                start = position
                position += size
                return apphost[start:position].decode("utf-8")
        raise ValueError("Malformed original fixture bundle string")

    string()
    position += 40
    data = memoryview(apphost)
    members = {}
    for _ in range(count):
        offset, size, compressed, kind = struct.unpack_from("<QQQB", apphost, position)
        position += 25
        name = string()
        path = PurePosixPath(name)
        if (compressed or offset + size > manifest or name in members or kind not in (1, 3, 4)
                or path.is_absolute() or ".." in path.parts or "\\" in name):
            raise ValueError("Unexpected original fixture bundle member")
        members[name] = data[offset:offset + size]
    if position != len(apphost):
        raise ValueError("Original fixture bundle manifest ends at an unexpected offset")
    return members


def stage_loose_fixture(
    archive: Path, published: Path, destination: Path, *, source_sha: str
) -> dict:
    apphost_name = f"{FIXTURE}.exe"
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != ORIGINAL_FIXTURE_UPLOAD_SHA256:
            raise ValueError("Original fixture observer upload SHA-256 mismatch")
        stream.seek(0)
        with ZipFile(stream) as upload:
            executable = f"fixture/{apphost_name}"
            apphost = upload.read(executable)
            if hashlib.sha256(apphost).hexdigest() != ORIGINAL_SINGLE_FILE_SHA256:
                raise ValueError("Original single-file apphost SHA-256 mismatch")
            members = original_bundle_members(apphost)
            sidecars = {name.removeprefix("fixture/"): upload.read(name) for name in upload.namelist()
                        if name.startswith("fixture/") and not name.endswith("/") and name != executable}

    runtimeconfig = f"{FIXTURE}.runtimeconfig.json"
    original_config = members[runtimeconfig].tobytes()
    framework = json.loads(original_config)["runtimeOptions"].get("includedFrameworks")
    if framework != [{"name": name, "version": FRAMEWORK}
                     for name in ("Microsoft.NETCore.App", "Microsoft.WindowsDesktop.App")]:
        raise ValueError("Original fixture does not include the pinned .NET and Windows Desktop runtimes")
    if (published / "publish-sdk.txt").read_text(encoding="utf-8").strip() != SDK:
        raise ValueError("Loose fixture was not published with the pinned SDK")
    fixture = published / "fixture"
    expected = members.keys() | sidecars.keys() | LOOSE_PROFILE.keys()
    actual = {path.relative_to(fixture).as_posix() for path in fixture.rglob("*") if path.is_file()}
    if actual != expected:
        raise ValueError("Loose fixture publish file set differs from the pinned packing profile")
    if (fixture / runtimeconfig).read_bytes() != original_config:
        raise ValueError("Loose fixture runtime configuration differs from the original")
    if not re.fullmatch(r"[0-9a-f]{40}", source_sha):
        raise ValueError("Loose fixture source SHA must be a full commit ID")
    published_apphost = (fixture / apphost_name).read_bytes()
    revision = source_sha.encode("utf-16-le")
    start = APPHOST_REVISION_OFFSET
    end = start + len(revision)
    if published_apphost[start:end] != revision:
        raise ValueError("Loose fixture apphost ProductVersion does not match the source commit")
    original_revision = ORIGINAL_FIXTURE_SOURCE_SHA.encode("utf-16-le")
    canonical_apphost = published_apphost[:start] + original_revision + published_apphost[end:]

    replacements = {}
    for name, digest in LOOSE_PROFILE.items():
        data = canonical_apphost if name == apphost_name else (fixture / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Loose fixture packing SHA-256 mismatch: {name}")
        replacements[name] = data

    destination.mkdir()
    for name, data in {**members, **sidecars, **replacements}.items():
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return {
        "profile": "self-contained-multi-file-apphost", "rid": "win-x64", "sdk": SDK,
        "runtime": FRAMEWORK, "originalUploadSha256": ORIGINAL_FIXTURE_UPLOAD_SHA256,
        "originalApphostSha256": ORIGINAL_SINGLE_FILE_SHA256,
        "publishedSourceSha": source_sha,
        "publishedApphostSha256": hashlib.sha256(published_apphost).hexdigest(),
        "originalFilesPreserved": len(expected - LOOSE_PROFILE.keys()),
        "packingFileDigests": LOOSE_PROFILE,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage the accepted Windows package or the diagnostic loose fixture")
    parser.add_argument("archive", type=Path)
    parser.add_argument("payload", type=Path)
    parser.add_argument("--loose-publish", type=Path)
    parser.add_argument("--loose-source-sha")
    args = parser.parse_args()
    if args.loose_publish is None:
        stage_candidate(args.archive, args.payload)
    elif args.loose_source_sha is None:
        parser.error("--loose-source-sha is required with --loose-publish")
    else:
        receipt = stage_loose_fixture(
            args.archive,
            args.loose_publish,
            args.payload / "fixture",
            source_sha=args.loose_source_sha,
        )
        print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
