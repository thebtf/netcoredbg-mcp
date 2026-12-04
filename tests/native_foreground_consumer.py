"""One ordinary foreground request per owned session. Never invoke the superseded frozen-wheel activation."""
import hashlib
import json
import subprocess
import tarfile
import zipfile
from pathlib import Path

from .installed_python_reference import DIGEST, RELEASE, install_reference
from .native_window_discovery_consumer import call, require, require_fresh_pair, witness_log
from .native_window_state_consumer import sample_raw, snapshot

MAINTAINED = 'f20c843bb27d7721d5f813c7769a9a1f2c4f84e0'
SOURCE = ('netcoredbg_mcp/ui/foreground.py', 'netcoredbg_mcp/tools/ui.py', 'netcoredbg_mcp/ui/flaui_client.py')


def export_maintained(root, repo):
    source = root / 'maintained-source'
    source.mkdir()
    archive = root / 'maintained-source.tar'
    paths = ['pyproject.toml', 'README.md', 'LICENSE', 'src', 'bridge', 'scripts/build-netcoredbg-enc.ps1', 'tools/enc_compiler']
    # git archive applies checkout EOL conversion. Package the committed bytes on Windows, too.
    subprocess.run(['git', '-c', 'core.autocrlf=false', '-c', 'core.eol=lf', 'archive', '--format=tar',
                    f'--output={archive}', MAINTAINED, *paths], cwd=repo, check=True)
    with tarfile.open(archive) as members:
        members.extractall(source, filter='data')
    return source


def maintained_install(root, requirements, primary):
    """Build a separately named installation; never patch the frozen wheel or install over it."""
    repo = Path(__file__).resolve().parents[1]
    def blob(rev, path):
        return subprocess.check_output(['git','show',f'{rev}:{path}'], cwd=repo)
    require(blob(RELEASE, 'uv.lock') == blob(MAINTAINED, 'uv.lock') and blob(RELEASE, 'pyproject.toml') == blob(MAINTAINED, 'pyproject.toml'), 'maintained dependency inputs differ from the verified release inputs')
    source = export_maintained(root, repo)
    dist = root / 'maintained-dist'
    subprocess.run(['uv','build','--wheel','--out-dir',dist], cwd=source, check=True, timeout=120)
    wheel, = dist.glob('*.whl')
    with wheel.open('rb') as fp: digest = hashlib.file_digest(fp, 'sha256').hexdigest()
    require(digest != DIGEST, 'the maintained wheel must not be labelled as the immutable published wheel')
    _, entry = install_reference(root / 'maintained', wheel, requirements)
    hashes = {}
    with zipfile.ZipFile(wheel) as package:
        for path in SOURCE:
            original = blob(MAINTAINED, 'src/' + path)
            installed = entry.parent.parent / 'Lib/site-packages' / path
            require(original == package.read(path) == installed.read_bytes(), f'wrong maintained source/installed module: {path}')
            hashes[path] = hashlib.sha256(original).hexdigest()
    bridge = None
    if primary:
        output = root / 'maintained-bridge'
        subprocess.run(['dotnet','publish',source/'bridge/FlaUIBridge.csproj','-c','Release','-o',output], check=True, timeout=180)
        bridge = (output / 'FlaUIBridge.exe').resolve(strict=True)
    stamp = {'kind':'source-built-maintained-reference','sourceSha':MAINTAINED,'wheelSha256':digest,
             'entry':str(entry),'entrySha256':hashlib.sha256(entry.read_bytes()).hexdigest(),'installedModuleDigests':hashes,
             'bridgeSha256':hashlib.sha256(bridge.read_bytes()).hexdigest() if bridge else None}
    return entry, bridge, stamp


def classify(data, pid, handles, before, after):
    target, foreground = data['target'], data['foreground']
    hwnd = data['hwnd']
    require(type(hwnd) is int and str(hwnd) in handles and target['hwnd'] == hwnd and target['expected_pid'] == pid, 'foreground request named a different process or window')
    attempted, api, match = data['activation_attempted'], data['activation_api_result'], data['foreground_matches_target']
    require(data['activation_requested'] is True and type(attempted) is bool and (api is None or type(api) is bool) and (attempted or api is None), 'invalid activation attempt evidence')
    observed, front, owner = target['observed_pid'], foreground['hwnd'], foreground['pid']
    for ident in (observed, front, owner): require(ident is None or type(ident) is int and ident > 0, 'invalid observed HWND or PID')
    require(front is not None or owner is None, 'foreground owner without foreground window')
    expected = None if None in (observed, front, owner) else observed == pid and front == hwnd and owner == pid
    require(match is expected and type(data['activated']) is bool and (not data['activated'] or attempted and match is True), 'activation success not grounded in observed target')
    require(data['stealth_mode'] is False, 'fixture did not remain in its supported non-stealth launch mode')
    role = handles[str(hwnd)]; reported_role = handles.get(str(front)) if owner == pid else None
    witnessed = (front is not None and owner is not None and after['foregroundRole'] == reported_role and
                 after['observedForegroundHwnd'] == front and after['observedForegroundPid'] == owner)
    before_role = before['foregroundRole']
    start_hwnd = before['observedForegroundHwnd']
    start_pid = before['observedForegroundPid']
    transition = (attempted and observed == pid and before_role != role and after['foregroundRole'] == role and
                  after['observedForegroundHwnd'] == hwnd and after['observedForegroundPid'] == pid and
                  type(start_hwnd) is int and start_hwnd != hwnd and type(start_pid) is int and start_pid > 0 and
                  (handles.get(str(start_hwnd)) if start_pid == pid else None) == before_role)
    earlier_sample = (transition and api is True and match is False and not data['activated'] and
                      front == start_hwnd and owner == start_pid)
    if match is None: outcome = 'unknown-postcondition'
    elif earlier_sample: outcome = 'transition-between-fixture-samples'
    elif not witnessed: outcome = 'postcondition-not-corroborated'
    elif not attempted: outcome = 'activation-not-attempted'
    elif transition: outcome = 'witnessed-transition'
    elif data['activated']: outcome = 'already-foreground'
    elif api is False and match is False and observed == pid: outcome = 'os-refusal'
    else: outcome = 'postcondition-not-established'
    return {'outcome':outcome, 'role':role, 'before':before_role, 'after':after['foregroundRole'], 'corroborated':witnessed,
            'earlierSample':earlier_sample, 'receiverTransition':transition,
            'attempted':attempted,'apiResult':api,'matches':match,'activated':data['activated']}


def confirmed_guarded_refusal(report, start, end, owner_samples):
    before = snapshot(start)
    require(before == snapshot(end) and start['seq'] < end['seq'], 'a target window changed state, identity or geometry during denial')
    first, last, released = owner_samples
    owner, hwnd = first['pid'], int(first['handle'])
    require(owner != before['pid'] and all(int(w['hwnd']) != hwnd for w in before['windows'].values()), 'foreground owner must be independent of the target')
    keyboard = first['foregroundGuard']['keyboardHwnd']
    for row, state in ((first, 'locked'), (last, 'locked'), (released, 'released')):
        guard = row['foregroundGuard']
        require(row['pid'] == owner and int(row['handle']) == hwnd and guard['state'] == state and
                guard['foregroundHwnd'] == hwnd and keyboard > 0 and guard['keyboardHwnd'] == keyboard,
                'independent foreground owner did not retain both foreground and keyboard focus through unlock')
    require(first['seq'] + 1 == last['seq'] == released['seq'] - 1, 'stale foreground owner samples')
    for raw in (start, end):
        focus = raw['focus']
        require(focus['observedForegroundHwnd'] == hwnd and focus['observedForegroundPid'] == owner and
                focus['foregroundRole'] is None and focus['keyboard'] is None and
                all(c['hasKeyboardFocus'] is False for w in focus['windows'] for c in w['controls']),
                'the target acquired foreground or keyboard focus')
    target = report['target']; pid = before['pid']
    require(target['expected_pid'] == target['observed_pid'] == pid and target['hwnd'] == report['hwnd'] and
            str(target['hwnd']) in {w['hwnd'] for w in before['windows'].values()} and report['activation_attempted'] is True and
            report['activation_api_result'] is False and report['activated'] is False and report['foreground_matches_target'] is False and
            report['foreground'] == {'hwnd': hwnd, 'pid': owner}, 'Windows did not return a witnessed denial against the actual owned target')


async def observe(wire, recorder, oracle, decoy, before, profile, *, denial=False):
    if denial:
        (decoy.directory / 'foreground-guard.begin').touch(exist_ok=False)
    try:
        guard = await decoy.bracket()
        if denial:
            require(guard[1].get('foregroundGuard', {}).get('state') == 'locked', 'independent owner did not acquire the OS lock; will not request activation')
        prior = await sample_raw(oracle, wire.next_id)
        require(snapshot(prior) == before, 'fixture windows changed before the foreground request')
        result = await call(wire, 'ui_bring_to_front', {})
        raw = await sample_raw(oracle, wire.next_id)
        end = await decoy.bracket()
        require_fresh_pair(guard, end, before)
        witness_log(decoy.directory, 'before-foreground', guard[1]); witness_log(decoy.directory, 'after-foreground', end[1])
    finally:
        if denial:
            (decoy.directory / 'foreground-guard.end').touch(exist_ok=False)
            released = await decoy.bracket()
            witness_log(decoy.directory, 'released-foreground', released[1])
    require(result.error is None and snapshot(raw) == before, f'foreground request failed or changed geometry: {result.envelope}')
    handles = {w['hwnd']:role for role,w in before['windows'].items()}
    facts = classify(result.body, before['pid'], handles, prior['focus'], raw['focus'])
    if denial:
        confirmed_guarded_refusal(result.body, prior, raw, [guard[1], end[1], released[1]])
        facts.update(guardedRefusal=True, logicalTargetWindowBefore=prior['focus']['keyboardWindowRole'],
                     logicalTargetWindowAfter=raw['focus']['keyboardWindowRole'])
    calls = [result]
    if profile == 'primary':
        tree = await call(wire, 'ui_get_window_tree', {'max_depth': 1, 'max_children': 2})
        require(tree.error is None, 'primary provider could not read the owned windows after activation')
        facts['providerRoot'] = provider_root(tree.body)
        calls.append(tree)
    recorder.record('tool:ui_bring_to_front','one ordinary OS request, independently sampled once before and after',facts,calls)
    return recorder


def provider_root(body):
    from .native_window_focus_consumer import WINDOW_IDS
    from .native_window_state_consumer import TITLES
    windows = body.get('windows')
    require(isinstance(windows, list) and body.get('count') == len(windows) == len(TITLES) and
            {(w['automationId'], w['name']) for w in windows} == {(WINDOW_IDS[r], t) for r, t in TITLES.items()} and
            body.get('primary') in TITLES.values(), 'primary provider returned an incomplete or foreign window tree')
    return body['primary']


def compare_foreground(left, right):
    key = 'tool:ui_bring_to_front'
    require(left.side == 'reference' and right.side == 'candidate' and left.rows.keys() == right.rows.keys() == {key}, 'incomplete foreground captures')
    result = {side: {k: item[k] for k in ('facts','raw')} for side,item in [('maintained',left.rows[key]),('candidate',right.rows[key])]}
    require(left.rows[key]['facts']['role'] == right.rows[key]['facts']['role'], 'installed peers targeted different owned windows')
    require(left.rows[key]['facts'].get('providerRoot') == right.rows[key]['facts'].get('providerRoot'), 'installed providers selected different primary windows after activation')
    require(all(cell['facts']['attempted'] and type(cell['facts']['apiResult']) is bool and (cell['facts']['corroborated'] or cell['facts']['earlierSample'])
                for cell in result.values()), 'missing OS return or independently observed foreground postcondition')
    for cell in result.values():
        cell['osRefusalObserved'] = cell['facts']['outcome'] == 'os-refusal'
        cell['transitionObserved'] = cell['facts']['receiverTransition']
    return result


def native_receipt(frames, stderr, facts):
    entries = [json.loads(s.split(' ',1)[1]) for s in stderr.splitlines() if s.startswith('NATIVE_FOREGROUND ')]
    msgs = [json.loads(f['text']) for f in frames]
    calls = [m for m in msgs if m.get('method')=='tools/call' and m['params']['name']=='ui_bring_to_front']
    require(len(entries) == len(calls) == 1, 'expected exactly one foreground executor and public request')
    row = entries[0]; request = calls[0]
    reply, = (m for m in msgs if m.get('id') == request['id'] and 'result' in m)
    data = json.loads(reply['result']['content'][0]['text'])['data']
    require(str(request['id']) == row['requestId'] and row['executor']=='SetForegroundWindow' and row['helperPid'] > 0 and
            row['dispatchCount'] == int(facts['attempted']) and row['apiResult'] is facts['apiResult'] and
            row['target']['hwnd'] == str(data['hwnd']) and row['target']['processId'] == data['target']['expected_pid'] and
            bool(row['target']['processIdentity']) and bool(row['correlationId']), 'foreground executor does not identify this public reply')
    return row
