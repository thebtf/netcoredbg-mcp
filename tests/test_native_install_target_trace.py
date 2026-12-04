"""Data-only evidence checks. No debugger or managed process is launched."""
from tests.native_install_target_trace import TargetRuntimeTrace


UUID = 'ADC02163-067F-4129-9D73-867545EA1AE2'
FX = '/private/owned/shared/Microsoft.NETCore.App/8.0.13'
SUMMARY = f"     framework:'Microsoft.NETCore.App', lowest requested version='8.0.0', found version='8.0.13', effective reference version='8.0.0' apply_patches=1, version_compatibility_range=minor, roll_to_highest_version=0, folder={FX}\n"


def test_resolution_and_load_are_independent_and_raw_paths_do_not_leave_the_private_logs(tmp_path):
    trace = TargetRuntimeTrace(tmp_path)
    trace.host.write_text(f'Chose FX version [{FX}]\n', encoding='utf-8')
    trace.loader.write_text(f'dyld[41]: <{UUID}> {FX}/libcoreclr.dylib\n', encoding='utf-8')
    owned = [(42, 123.0)]
    assert trace.observe(owned)['frameworkPatch'] is None
    assert trace.observe(owned)['loadedCoreClr'] is None
    trace.host.write_text('--- Summary of all frameworks:\n' + SUMMARY, encoding='utf-8')
    assert trace.observe(owned)['frameworkPatch'] == '8.0.13'
    assert trace.observe(owned)['loadedCoreClr'] is None
    trace.loader.write_text(f'dyld[42]: <{UUID}> {FX}/libcoreclr.dylib\n', encoding='utf-8')
    facts = trace.observe(owned)
    assert facts['loadedCoreClr'] == {'pid': 42, 'birth': 123.0, 'image': 'libcoreclr.dylib', 'uuid': UUID, 'frameworkPatch': '8.0.13'}
    assert '/private/owned' not in str(facts)
    assert trace.observe([(42, 123.0), (42, 124.0)])['loadedCoreClr'] is None


def test_search_paths_silence_conflicting_summaries_and_partial_lines_are_not_loads(tmp_path):
    trace = TargetRuntimeTrace(tmp_path)
    trace.host.write_text('--- Summary of all frameworks:\n' + SUMMARY + SUMMARY.replace('8.0.13', '8.0.14'), encoding='utf-8')
    trace.loader.write_text(f'dyld[42]: searching path: {FX}/libcoreclr.dylib\n<{UUID}> {FX}/libcoreclr.dylib\ndyld[42]: <{UUID}> {FX}/libcoreclr.dylib', encoding='utf-8')
    facts = trace.observe([(42, 55.0)])
    assert facts['frameworkPatch'] is None and facts['loadedCoreClr'] is None
    trace.host.unlink()
    trace.loader.unlink()
    facts = trace.observe([(42, 55.0)])
    assert facts['frameworkPatch'] is None and facts['loadedCoreClr'] is None
