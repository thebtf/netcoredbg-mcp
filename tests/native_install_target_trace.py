"""Launch-scoped Intel macOS diagnostics; raw files are outside the uploaded evidence tree."""
import os
import re
import stat
from pathlib import Path, PurePosixPath


_MAX = 8 * 1024 * 1024
_PATCH = r'[0-9]+\.[0-9]+\.[0-9]+'
_FRAMEWORK = re.compile(r"\s+framework:'Microsoft\.NETCore\.App', lowest requested version='[^']+', "
                        rf"found version='({_PATCH})', effective reference version='[^']+' [^\n]+, folder=(/[^\n]+)")
_IMAGE = re.compile(r'dyld\[([1-9][0-9]*)\]: <([0-9A-Fa-f]{8}-(?:[0-9A-Fa-f]{4}-){3}[0-9A-Fa-f]{12}|no uuid)> (/[^\n]+/(?:libcoreclr|libdbgshim|libmscordbi)\.dylib)')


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


def _loaded_images(path, lifetimes, names):
    result = dict.fromkeys(names)
    if len(lifetimes) != 1:
        return result
    pid, birth = lifetimes[0]
    images = {}
    for line in _lines(path):
        row = _IMAGE.fullmatch(line)
        if row and int(row[1]) == pid:
            parent = PurePosixPath(row[3]).parent
            name = PurePosixPath(row[3]).name
            if name in result:
                images.setdefault(name, set()).add((row[2], parent))
    for name, matches in images.items():
        if len(matches) != 1:
            continue
        uuid, parent = matches.pop()
        patch = parent.name if parent.parent.name == 'Microsoft.NETCore.App' and re.fullmatch(_PATCH, parent.name) else None
        result[name] = ({'pid': pid, 'birth': birth, 'image': name, 'uuid': uuid, 'frameworkPatch': patch}, parent)
    return result


class AdapterImageTrace:
    def __init__(self, private_directory):
        self.path = Path(private_directory) / 'peer-images.trace'
        os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))

    def environment(self):
        return {'DYLD_PRINT_LIBRARIES': '1', 'DYLD_PRINT_TO_FILE': str(self.path)}

    def observe(self, adapter_lifetimes, adapter_path):
        matches = _loaded_images(self.path, adapter_lifetimes, ('libdbgshim.dylib', 'libmscordbi.dylib', 'libcoreclr.dylib'))
        directory = os.path.realpath(os.path.dirname(adapter_path))
        return {'source': 'owned-peer-loader-file', 'adapterLifetimeCount': len(adapter_lifetimes),
                'loaded': {name: None if item is None else {**item[0], 'adjacentToAdapter': os.path.realpath(item[1]) == directory}
                           for name, item in matches.items()}}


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
        match = _loaded_images(self.loader, target_lifetimes, ('libcoreclr.dylib',))['libcoreclr.dylib']
        loaded = match[0] if match else None
        return {'source': 'owned-target-launch-files', 'frameworkPatch': patches.pop() if len(patches) == 1 else None,
                'loadedCoreClr': loaded, 'targetLifetimeCount': len(target_lifetimes)}
