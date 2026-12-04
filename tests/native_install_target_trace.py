"""Target-only diagnostics for the first owned Intel macOS launch, outside the uploaded evidence tree."""
import os
import re
import stat
from pathlib import Path, PurePosixPath


_MAX = 8 * 1024 * 1024
_PATCH = r'[0-9]+\.[0-9]+\.[0-9]+'
_FRAMEWORK = re.compile(r"\s+framework:'Microsoft\.NETCore\.App', lowest requested version='[^']+', "
                        rf"found version='({_PATCH})', effective reference version='[^']+' [^\n]+, folder=(/[^\n]+)")
_IMAGE = re.compile(r'dyld\[([1-9][0-9]*)\]: <([0-9A-Fa-f]{8}-(?:[0-9A-Fa-f]{4}-){3}[0-9A-Fa-f]{12}|no uuid)> (/[^\n]+/libcoreclr\.dylib)')


def _lines(path):
    try:
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        with os.fdopen(os.open(path, flags), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX:
                return
            # Only the byte range present at this observation, never an unbounded writer.
            remaining = info.st_size
            while remaining:
                line = stream.readline(remaining)
                if not line or not line.endswith(b'\n'):
                    break
                remaining -= len(line)
                yield line.rstrip(b'\r\n').decode('utf-8', errors='replace')
    except OSError:
        return


class TargetRuntimeTrace:
    def __init__(self, private_directory):
        self.host = Path(private_directory) / 'target-host.trace'
        self.loader = Path(private_directory) / 'target-images.trace'
        for path in (self.host, self.loader):
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))

    def environment(self):
        return {'COREHOST_TRACE': '1', 'COREHOST_TRACE_VERBOSITY': '4', 'COREHOST_TRACEFILE': str(self.host),
                'DYLD_PRINT_LIBRARIES': '1', 'DYLD_PRINT_TO_FILE': str(self.loader)}

    def observe(self, target_lifetimes):
        patches = set()
        summary = False
        for line in _lines(self.host):
            if line == '--- Summary of all frameworks:':
                summary = True
            elif summary and (row := _FRAMEWORK.fullmatch(line)):
                patch, folder = row.groups()
                path = PurePosixPath(folder)
                if path.name == patch and path.parent.name == 'Microsoft.NETCore.App':
                    patches.add(patch)
            elif not line.startswith('     framework:'):
                summary = False
        loaded = None
        if len(target_lifetimes) == 1:
            images = set()
            pid, birth = target_lifetimes[0]
            for line in _lines(self.loader):
                row = _IMAGE.fullmatch(line)
                if row and int(row[1]) == pid:
                    images.add((row[2], row[3]))
            if len(images) == 1:
                uuid, image = images.pop()
                parent = PurePosixPath(image).parent
                patch = parent.name if parent.parent.name == 'Microsoft.NETCore.App' and re.fullmatch(_PATCH, parent.name) else None
                loaded = {'pid': pid, 'birth': birth, 'image': 'libcoreclr.dylib', 'uuid': uuid, 'frameworkPatch': patch}
        return {'source': 'owned-target-launch-files', 'frameworkPatch': patches.pop() if len(patches) == 1 else None,
                'loadedCoreClr': loaded, 'targetLifetimeCount': len(target_lifetimes)}
