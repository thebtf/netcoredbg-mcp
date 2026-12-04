"""Data-only evidence checks. No debugger or managed process is launched."""
from tests.native_install_intel_shim import CONFIGURATION_REFUSAL, classify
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


def test_adapter_images_need_the_exact_owned_adapter_not_server_or_target(tmp_path):
    from tests.native_install_target_trace import AdapterImageTrace
    trace = AdapterImageTrace(tmp_path)
    exe = '/owned/debugger/netcoredbg'
    trace.path.write_text(f'dyld[40]: <{UUID}> {FX}/libmscordbi.dylib\n'
                          f'dyld[42]: <{UUID}> /owned/debugger/libdbgshim.dylib\n'
                          f'dyld[42]: searching path: {FX}/libmscordbi.dylib\n', encoding='utf-8')
    facts = trace.observe([(42, 101.0)], exe)
    assert facts['adapterLifetimeCount'] == 1
    assert facts['loaded']['libdbgshim.dylib']['adjacentToAdapter'] is True
    assert facts['loaded']['libmscordbi.dylib'] is None
    assert '/owned/debugger' not in str(facts)
    with trace.path.open('a', encoding='utf-8') as stream:
        stream.write(f'dyld[42]: <{UUID}> {FX}/libmscordbi.dylib\n')
    facts = trace.observe([(42, 101.0)], exe)
    assert facts['loaded']['libmscordbi.dylib']['frameworkPatch'] == '8.0.13'
    assert facts['loaded']['libmscordbi.dylib']['birth'] == 101.0
    with trace.path.open('a', encoding='utf-8') as stream:
        stream.write(f'dyld[42]: <{UUID}> /another/libmscordbi.dylib\n')
    assert trace.observe([(42, 101.0)], exe)['loaded']['libmscordbi.dylib'] is None
    assert all(v is None for v in trace.observe([(42, 101.0), (42, 102.0)], exe)['loaded'].values())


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


def test_shim_variant_is_discriminating_only_against_the_observed_failure_with_distinct_loaded_shims():
    control = {'main': False, 'shim': 'stock', 'runtime': 'CLR', 'refusal': CONFIGURATION_REFUSAL}
    variant = {'main': True, 'shim': 'variant', 'runtime': 'CLR', 'refusal': None}
    assert classify(control, variant) == 'CONTROL_REFUSED_VARIANT_REACHED_MAIN'
    assert classify({**control, 'main': True, 'refusal': None}, variant) == 'BOTH_REACHED_MAIN_INTERMITTENCY_UNRESOLVED'
    assert classify(control, {**variant, 'shim': 'stock'}) == 'UNCONFIRMED_LOADED_IMAGES'
    assert classify(control, {**variant, 'runtime': 'different'}) == 'UNCONFIRMED_LOADED_IMAGES'
    assert classify({**control, 'refusal': 'different failure'}, variant) == 'NO_MATCHING_CONTROL_VARIANT_SPLIT'
