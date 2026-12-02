"""WPF runtime workflow fixture contract tests."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "WpfSmokeApp"
SUBMENU_CONSUMER_PROOF = Path(__file__).with_name("wpf_submenu_consumer.py")
MEDIA_CONSUMER_PROOF = Path(__file__).with_name("wpf_media_consumer.py")


def test_wpf_fixture_exposes_cue_grid_character_list_and_undo_contract() -> None:
    xaml = (FIXTURE_ROOT / "MainWindow.xaml").read_text(encoding="utf-8")

    assert 'AutomationProperties.AutomationId="dataGrid"' in xaml
    assert 'Header="Start"' in xaml
    assert 'Header="End"' in xaml
    assert 'Header="Character"' in xaml
    assert 'Header="Phrase"' in xaml
    assert 'AutomationProperties.AutomationId="CharactersListBox"' in xaml
    assert 'Property="AutomationProperties.Name" Value="{Binding Name}"' in xaml
    assert 'AutomationProperties.AutomationId="CharGender"' in xaml
    assert 'AutomationProperties.AutomationId="menuItemUndo"' in xaml
    assert 'AutomationProperties.AutomationId="genderStatus"' in xaml


def test_wpf_fixture_code_provides_assignment_toggle_undo_and_output_markers() -> None:
    code = (FIXTURE_ROOT / "MainWindow.xaml.cs").read_text(encoding="utf-8")

    assert 'new("00:00:01.0", "00:00:03.0", "Narrator", "Fixture cue one")' in code
    assert 'new("00:00:04.0", "00:00:06.0", "Narrator", "Fixture cue two")' in code
    assert 'new("ALICE"' in code
    assert 'new("BOB"' in code
    assert "AssignCharacter" in code
    assert "ToggleGender" in code
    assert "UndoLatest" in code
    assert "WpfWorkflow AssignCharacter route=ListInvoke selectedCount=" in code
    assert "WpfWorkflow ToggleGender character=" in code
    assert "WpfWorkflow Undo route=Menu" in code
    assert "WPF_SMOKE_MUTABLE_FILE" in code
    assert "CueDataGrid.Focus()" in code


def test_wpf_fixture_reset_gallery_restores_canonical_ready_contract() -> None:
    xaml = (FIXTURE_ROOT / "MainWindow.xaml").read_text(encoding="utf-8")
    code = (FIXTURE_ROOT / "MainWindow.xaml.cs").read_text(encoding="utf-8")

    assert 'Content="Reset gallery"' in xaml
    assert 'AutomationProperties.AutomationId="smokeGalleryReset"' in xaml
    assert 'Click="ResetGallery_Click"' in xaml
    assert 'AutomationProperties.AutomationId="smokeGalleryStatus"' in xaml
    assert 'Text="{Binding GalleryStatusText}"' in xaml
    assert "private void ResetGallery_Click(object sender, RoutedEventArgs e)" in code
    assert "private void ResetGallery()" in code

    for reset_operation in (
        "_viewModel.ResetToCanonicalState();",
        "_undoStack.Clear();",
        "CueDataGrid.SelectedItems.Clear();",
        "CueDataGrid.CurrentCell = default;",
        "scrollViewer.ScrollToHorizontalOffset(0);",
        "scrollViewer.ScrollToVerticalOffset(0);",
        "Keyboard.ClearFocus();",
        "SubmenuParent.IsSubmenuOpen = false;",
        "ResetDragState();",
        "ResetEdgeScrollEvidence();",
        "StopAndCloseHoverState();",
        "_hoverCloseTimer.Stop();",
        "_measurementArmed = false;",
        "ResetGuardedChildState();",
        "GuardedChildIdentityDrift.ResetDriftEvidence();",
        "GuardedChildRectangleDrift.ResetDriftEvidence();",
        "WriteMutableState(CanonicalMutableFileBaseline);",
        'CanonicalMutableFileBaseline = "baseline"',
    ):
        assert reset_operation in code

    for canonical_reset in (
        "Items.Clear();",
        "CueRows.Clear();",
        "Characters.Clear();",
        'StatusText = "Ready";',
        'GenderStatusText = "No gender change";',
        'SelectorSafetyStatusText = "Selector side effects: 0";',
        "HoverStatusText = string.Empty;",
        "GuardedChildStatusText = string.Empty;",
        "IsFeatureEnabled = false;",
        "InvokeCount = 0;",
        "SelectorSafetyCount = 0;",
        "private void SeedCanonicalCollections()",
        "public void ResetToCanonicalState()",
        "SeedCanonicalCollections();",
        "public MainViewModel()",
        "ResetToCanonicalState();",
    ):
        assert canonical_reset in code

    assert "_galleryGeneration = checked(_galleryGeneration + 1);" in code
    assert "_viewModel.GalleryStatusText = JsonSerializer.Serialize(new" in code
    assert "generation = _galleryGeneration," in code
    assert 'state = "ready",' in code


def test_wpf_fixture_declares_cue_grid_drag_drop_bindings() -> None:
    xaml = (FIXTURE_ROOT / "MainWindow.xaml").read_text(encoding="utf-8")

    assert 'PreviewMouseLeftButtonDown="CueDataGrid_PreviewMouseLeftButtonDown"' in xaml
    assert 'PreviewMouseMove="CueDataGrid_PreviewMouseMove"' in xaml
    assert 'DragOver="CueDataGrid_DragOver"' in xaml
    assert 'Drop="CueDataGrid_Drop"' in xaml
    assert 'AllowDrop="True"' in xaml


def test_wpf_fixture_code_reports_deterministic_reorder_status() -> None:
    code = (FIXTURE_ROOT / "MainWindow.xaml.cs").read_text(encoding="utf-8")

    assert "CueDataGrid_PreviewMouseLeftButtonDown" in code
    assert "CueDataGrid_PreviewMouseMove" in code
    assert "CueDataGrid_DragOver" in code
    assert "CueDataGrid_Drop" in code
    assert "WpfWorkflow DragReorder" in code
    assert "WpfWorkflow DragEdgeScroll" in code
    assert "edgeScrollDirection=" in code
    assert "sourceIdentity=" in code
    assert "targetIdentity=" in code
    assert "orderFingerprint=" in code


def test_wpf_fixture_reports_selected_drag_payload_evidence() -> None:
    code = (FIXTURE_ROOT / "MainWindow.xaml.cs").read_text(encoding="utf-8")

    assert "CueDragPayload" in code
    assert "BuildCueDragPayload" in code
    assert "MoveCueRows" in code
    assert "selectedPayloadBefore=" in code
    assert "selectedPayloadAfter=" in code
    assert "selectedPayloadMode=" in code
    assert "IsContiguousSelection" in code


def test_wpf_fixture_seeds_enough_rows_for_edge_scroll_evidence() -> None:
    code = (FIXTURE_ROOT / "MainWindow.xaml.cs").read_text(encoding="utf-8")

    cue_rows = re.findall(r'new\("00:00:\d{2}\.0"', code)
    assert len(cue_rows) >= 20


def test_wpf_fixture_exposes_fixed_in_window_hover_overlay() -> None:
    xaml = (FIXTURE_ROOT / "MainWindow.xaml").read_text(encoding="utf-8")

    for automation_id in (
        "hoverRegion",
        "hoverTrigger",
        "hoverFlyoutSurface",
        "hoverOutsideSentinel",
        "hoverFocusSentinel",
        "hoverStatus",
    ):
        assert f'AutomationProperties.AutomationId="{automation_id}"' in xaml

    assert 'x:Name="HoverOverlay"' in xaml
    assert 'Width="260"' in xaml
    assert 'Height="220"' in xaml
    assert 'MouseEnter="HoverTrigger_MouseEnter"' in xaml
    assert 'MouseEnter="HoverFlyoutSurface_MouseEnter"' in xaml
    assert 'MouseEnter="HoverOutsideSentinel_MouseEnter"' in xaml
    assert '<GroupBox x:Name="HoverOverlay"' in xaml
    assert '<Button x:Name="HoverTrigger"' in xaml
    assert '<GroupBox x:Name="HoverFlyoutSurface"' in xaml
    assert '<Button x:Name="HoverOutsideSentinel"' in xaml
    assert xaml.count('AutomationProperties.AutomationId="hoverDuplicateRoot"') == 2
    assert xaml.count('AutomationProperties.AutomationId="hoverDuplicateTarget"') == 2
    assert '<Canvas Grid.Row="3"' in xaml
    assert 'HorizontalAlignment="Right" VerticalAlignment="Bottom"' in xaml
    assert "<Popup" not in xaml
    assert "<ContextMenu" not in xaml
    assert "<ToolTip" not in xaml


def test_wpf_fixture_exposes_guarded_child_scope_and_gesture_surface() -> None:
    xaml = (FIXTURE_ROOT / "MainWindow.xaml").read_text(encoding="utf-8")
    code = (FIXTURE_ROOT / "MainWindow.xaml.cs").read_text(encoding="utf-8")

    for automation_id in (
        "guardedChildParent",
        "guardedChildContainer",
        "guardedChildSource",
        "guardedGestureSurface",
        "guardedChildStatus",
        "guardedChildOutsideClient",
    ):
        assert f'AutomationProperties.AutomationId="{automation_id}"' in xaml

    assert 'AutomationProperties.Name="Guarded child parent"' in xaml
    assert 'AutomationProperties.Name="Guarded child source"' in xaml
    assert xaml.count('AutomationProperties.AutomationId="guardedChildDuplicate"') == 2
    assert 'Canvas.Left="-4096"' in xaml
    assert 'PreviewMouseLeftButtonDown="GuardedGestureSurface_PreviewMouseLeftButtonDown"' in xaml
    assert 'PreviewMouseMove="GuardedGestureSurface_PreviewMouseMove"' in xaml
    assert 'PreviewMouseLeftButtonUp="GuardedGestureSurface_PreviewMouseLeftButtonUp"' in xaml
    assert "GuardedGestureSurface_PreviewMouseLeftButtonDown" in code
    assert "GuardedGestureSurface_PreviewMouseMove" in code
    assert "GuardedGestureSurface_PreviewMouseLeftButtonUp" in code
    assert "UpdateGuardedChildGestureStatus" in code
    assert 'sourceAutomationId = "guardedChildSource"' in code
    assert "GuardedChildStatusText" in code


def test_wpf_fixture_hover_status_arms_post_focus_measurement_and_delayed_close() -> None:
    code = (FIXTURE_ROOT / "MainWindow.xaml.cs").read_text(encoding="utf-8")

    assert "HoverCloseDelayMs = 500" in code
    assert "HoverFocusSentinel_GotKeyboardFocus" in code
    assert "ResetAndArmHoverMeasurement" in code
    assert "measurementArmed" in code
    assert "PreviewMouseLeftButtonDownCount" in code
    assert "PreviewMouseLeftButtonUpCount" in code
    assert "ClickCount" in code
    assert "FocusChangeCount" in code
    assert 'SetHoverState("open_trigger", surfaceVisible: true)' in code
    assert 'SetHoverState("open_flyout", surfaceVisible: true)' in code
    assert 'SetHoverState("close_pending", surfaceVisible: true)' in code
    assert 'SetHoverState("closed", surfaceVisible: false)' in code


def test_wpf_submenu_fixture_uses_native_menu_keyboard_behavior() -> None:
    xaml = (FIXTURE_ROOT / "MainWindow.xaml").read_text(encoding="utf-8")
    code = (FIXTURE_ROOT / "MainWindow.xaml.cs").read_text(encoding="utf-8")

    assert 'AutomationProperties.AutomationId="submenuParent"' in xaml
    assert 'AutomationProperties.AutomationId="submenuChild"' in xaml
    assert 'PreviewKeyDown="SubmenuParent_PreviewKeyDown"' not in xaml
    assert "SubmenuParent_PreviewKeyDown" not in code


def test_wpf_fixture_exposes_opt_in_media_correlation_surface() -> None:
    xaml = (FIXTURE_ROOT / "MainWindow.xaml").read_text(encoding="utf-8")
    code = (FIXTURE_ROOT / "MainWindow.xaml.cs").read_text(encoding="utf-8")

    assert 'AutomationProperties.AutomationId="mediaPlayPause"' in xaml
    assert 'AutomationProperties.AutomationId="mediaReceipt"' in xaml
    assert 'Click="MediaPlayPause_Click"' in xaml
    assert "MediaEngineId" in code
    assert "MediaInstanceId" in code
    assert "FormatMediaReceipt" in code


def test_wpf_media_handler_writes_its_own_numbered_receipt() -> None:
    code = (FIXTURE_ROOT / "MainWindow.xaml.cs").read_text(encoding="utf-8")

    producer = code[code.index("private void PerformMediaAction()") :]
    producer_body = producer[: producer.index("\n    }\n")]
    # The app must advance its own sequence, not echo a requested identity.
    assert "_viewModel.ToggleMedia();" in producer_body
    assert "_viewModel.FormatMediaReceipt()" in producer_body
    assert "requested_media" not in producer_body
    assert "_mediaReceiptSequence++" in code
    assert "sequence = _mediaReceiptSequence" in code


def test_wpf_media_handler_publishes_app_owned_diagnostics() -> None:
    """Every correlation artifact must be written by the application itself."""

    code = (FIXTURE_ROOT / "MainWindow.xaml.cs").read_text(encoding="utf-8")

    assert "WPF_SMOKE_MEDIA_DIAGNOSTICS" in code
    assert "WPF_SMOKE_MEDIA_CONFLICT" in code
    assert "WPF_SMOKE_MEDIA_BASELINE" in code
    assert "WriteMediaDiagnosticsFile(" in code
    # Atomic publish: write a temporary file, then move it into place.
    assert "File.WriteAllText(temporary, payload);" in code
    assert "File.Move(temporary, path, overwrite: true);" in code
    # The producer is inside the owned action, so the action writes evidence.
    producer = code[code.index("private void PerformMediaAction()") :]
    assert "WriteMediaDiagnostics();" in producer[: producer.index("\n    }\n")]


def test_wpf_media_seed_runs_the_real_action_outside_the_tracepoint() -> None:
    """The startup seed must not touch the UI handler the tracepoint measures."""

    code = (FIXTURE_ROOT / "MainWindow.xaml.cs").read_text(encoding="utf-8")

    seed = code[code.index('_mediaSeed = Environment.GetEnvironmentVariable') :]
    seed_body = seed[: seed.index("if (_captureCalibrationMode")]
    assert "PerformMediaAction();" in seed_body
    assert "MediaPlayPause_Click" not in seed_body

    handler = code[code.index("private void MediaPlayPause_Click") :]
    handler_body = handler[: handler.index("\n    }\n")]
    assert "PerformMediaAction();" in handler_body
    assert "ToggleMedia" not in handler_body


def test_wpf_fixture_media_identity_changes_per_process() -> None:
    code = (FIXTURE_ROOT / "MainWindow.xaml.cs").read_text(encoding="utf-8")

    # Instance identity must be generated, so two launches are never the same media.
    assert "Guid.NewGuid():N" in code
    assert "wpf-smoke-engine" in code


def test_wpf_media_consumer_proves_positive_negatives_and_control() -> None:
    consumer = MEDIA_CONSUMER_PROOF.read_text(encoding="utf-8")

    for required in (
        "run_runtime_smoke",
        "evaluate_expression",
        "quick_evaluate",
        "SAME_MEDIA_INSTANCE",
        "NOT_COMPARABLE",
        "stale_app_file",
        "missing_source",
        "conflicting_identity",
        "no_opt_in_control",
        "pause_execution",
        "stopped_evaluate",
    ):
        assert required in consumer, required
    # The negative controls must be asserted, not merely reported.
    assert consumer.count("_assert_no_raw_identity") >= 4
    assert '"correlation" not in control_transition' in consumer


def test_wpf_media_consumer_gates_on_real_owned_ui_readiness() -> None:
    """The module-loading race is fixed by observing the live UIA tree."""

    consumer = MEDIA_CONSUMER_PROOF.read_text(encoding="utf-8")

    assert "_await_owned_ui_ready" in consumer
    assert '"ui_get_window_tree"' in consumer
    # Readiness must require both the fixture root and the media target.
    assert '_tree_has_automation_id' in consumer
    assert '"mainWindow"' in consumer
    assert '"mediaPlayPause"' in consumer
    # Readiness must be observed before any identity read.
    assert consumer.index("_await_owned_ui_ready(session)") < consumer.index(
        "await _media_identity_from_receipt(session)"
    )


def test_wpf_media_consumer_waits_for_real_stopped_state_before_stopped_cell() -> None:
    """A bare pause returns immediately; the stopped cell must wait for STOPPED."""

    consumer = MEDIA_CONSUMER_PROOF.read_text(encoding="utf-8")

    assert "_await_stopped_state" in consumer
    assert '"get_debug_state"' in consumer
    assert 'last_state == "stopped"' in consumer
    pause_index = consumer.index('_call(session, "pause_execution"')
    settle_index = consumer.index("_await_stopped_state(session)")
    assert pause_index < settle_index


def test_wpf_media_identity_is_resolvable_from_any_frame() -> None:
    """Identity must be static and type-qualified to resolve outside a handler."""

    code = (FIXTURE_ROOT / "MainWindow.xaml.cs").read_text(encoding="utf-8")
    consumer = MEDIA_CONSUMER_PROOF.read_text(encoding="utf-8")

    assert "public static string MediaEngineId" in code
    assert "public static string MediaInstanceId" in code
    assert "public static string MediaState" in code
    # Expressions the debugger evaluates are fully type-qualified.
    assert 'VM = "WpfSmokeApp.MainViewModel"' in consumer
    assert 'ENGINE_EXPRESSION = f"{VM}.MediaEngineId"' in consumer
    assert 'INSTANCE_EXPRESSION = f"{VM}.MediaInstanceId"' in consumer
    expected_field = "WpfSmokeApp.MainViewModel.MediaIdentityPair"
    assert _load_consumer_module().COMPOSITE_EXPRESSION == expected_field
    assert "TRACEPOINT_EXPRESSION = COMPOSITE_EXPRESSION" in consumer
    # No unqualified instance-property reads remain in evaluated expressions.
    assert '"expression": "MediaEngineId"' not in consumer
    assert '"engine_expression": "MediaEngineId"' not in consumer


def _load_consumer_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "wpf_media_consumer_contract", MEDIA_CONSUMER_PROOF
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_wpf_media_tracepoint_line_targets_handler_body_only() -> None:
    """The armed tracepoint line must execute only inside the owned handler."""

    consumer_module = _load_consumer_module()

    source = FIXTURE_ROOT / consumer_module.TRACEPOINT_FILE_NAME
    assert source.is_file()
    lines = source.read_text(encoding="utf-8").splitlines()
    target = consumer_module.tracepoint_line_for(source)

    handler_start = next(
        index
        for index, line in enumerate(lines, start=1)
        if consumer_module.TRACEPOINT_HANDLER in line
    )
    handler_end = next(
        index
        for index in range(handler_start, len(lines) + 1)
        if lines[index - 1].strip() == "}"
    )

    assert handler_start < target < handler_end, (
        f"tracepoint line {target} is outside MediaPlayPause_Click "
        f"({handler_start}-{handler_end})"
    )
    assert lines[target - 1].strip() == consumer_module.TRACEPOINT_STATEMENT
    # The seeded startup producer sits in a different method, so the tracepoint
    # line cannot fire before the measured action.
    producer_start = next(
        index
        for index, line in enumerate(lines, start=1)
        if "private void PerformMediaAction()" in line
    )
    assert not (producer_start <= target <= handler_start)


@pytest.mark.gui_regression
@pytest.mark.parametrize("submenu_only", [False, True], ids=["combined", "submenu"])
def test_wpf_submenu_parent_native_enter_rediscovers_popup_child_and_invokes_it(
    tmp_path: Path,
    submenu_only: bool,
) -> None:
    """Exercise the built wheel through its installed CLI and MCP tools/call route."""

    if sys.platform != "win32":
        pytest.skip("WPF submenu consumer proof requires Windows")

    debugger_path = os.environ.get("NETCOREDBG_PATH")
    if not debugger_path or not Path(debugger_path).is_file():
        pytest.skip("WPF submenu consumer proof requires NETCOREDBG_PATH")

    fixture_build = subprocess.run(
        ["dotnet", "build", str(FIXTURE_ROOT), "-c", "Debug"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert fixture_build.returncode == 0, fixture_build.stdout + fixture_build.stderr

    wheel_dir = tmp_path / "wheel"
    wheel_build = subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(wheel_dir)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert wheel_build.returncode == 0, wheel_build.stdout + wheel_build.stderr
    wheels = sorted(wheel_dir.glob("netcoredbg_mcp-*.whl"))
    assert len(wheels) == 1, f"expected one wheel, found: {wheels}"

    consumer_root = tmp_path / "consumer"
    create_consumer = subprocess.run(
        ["uv", "venv", "--python", sys.executable, str(consumer_root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert create_consumer.returncode == 0, create_consumer.stdout + create_consumer.stderr

    scripts_dir = consumer_root / "Scripts"
    consumer_python = scripts_dir / "python.exe"
    consumer_cli = scripts_dir / "netcoredbg-mcp.exe"
    install_wheel = subprocess.run(
        ["uv", "pip", "install", "--python", str(consumer_python), str(wheels[0])],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert install_wheel.returncode == 0, install_wheel.stdout + install_wheel.stderr
    assert consumer_cli.is_file(), f"wheel did not install CLI: {consumer_cli}"
    installed_bridge_source = consumer_root / "Lib" / "site-packages" / "netcoredbg_mcp" / "bridge"
    installed_bridge_project = installed_bridge_source / "FlaUIBridge.csproj"
    assert installed_bridge_project.is_file(), (
        f"wheel did not install bridge source: {installed_bridge_project}"
    )

    bridge_output = tmp_path / "installed-wheel-bridge"
    framework_dependent = os.environ.get("NETCOREDBG_MCP_TEST_BRIDGE_FRAMEWORK_DEPENDENT") == "1"
    publish_mode = "framework-dependent BridgeTestHost" if framework_dependent else "self-contained"
    print(f"Installed wheel bridge publish mode: {publish_mode}", flush=True)
    publish_options = (
        ["--self-contained", "false", "-p:BridgeTestHost=true"]
        if framework_dependent
        else ["--self-contained"]
    )
    bridge_publish = subprocess.run(
        [
            "dotnet",
            "publish",
            str(installed_bridge_project),
            "-c",
            "Release",
            "-r",
            "win-x64",
            *publish_options,
            "-o",
            str(bridge_output),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert bridge_publish.returncode == 0, (
        f"{publish_mode} bridge publish failed: {bridge_publish.stdout}{bridge_publish.stderr}"
    )
    bridge_path = bridge_output / "FlaUIBridge.exe"
    assert bridge_path.is_file(), f"packaged bridge publish did not produce: {bridge_path}"

    consumer_env = dict(os.environ)
    consumer_env.pop("PYTHONPATH", None)
    consumer_env.update(
        {
            "NETCOREDBG_MCP_CONSUMER_CLI": str(consumer_cli),
            "NETCOREDBG_MCP_WPF_ROOT": str(FIXTURE_ROOT),
            "FLAUI_BRIDGE_PATH": str(bridge_path),
        }
    )
    command = [str(consumer_python), str(SUBMENU_CONSUMER_PROOF)]
    if submenu_only:
        command.append("--submenu-only")
    consumer = subprocess.run(
        command,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=consumer_env,
        timeout=120,
        check=False,
    )
    print(consumer.stdout, end="")
    assert consumer.returncode == 0, consumer.stdout + consumer.stderr
    assert "WPF installed submenu evidence:" in consumer.stdout


def _build_installed_consumer(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Build the wheel and install it into an isolated consumer environment."""
    wheel_dir = tmp_path / "wheel"
    wheel_build = subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(wheel_dir)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert wheel_build.returncode == 0, wheel_build.stdout + wheel_build.stderr
    wheels = sorted(wheel_dir.glob("netcoredbg_mcp-*.whl"))
    assert len(wheels) == 1, f"expected one wheel, found: {wheels}"

    consumer_root = tmp_path / "consumer"
    create_consumer = subprocess.run(
        ["uv", "venv", "--python", sys.executable, str(consumer_root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert create_consumer.returncode == 0, create_consumer.stdout + create_consumer.stderr

    scripts_dir = consumer_root / "Scripts"
    consumer_python = scripts_dir / "python.exe"
    consumer_cli = scripts_dir / "netcoredbg-mcp.exe"
    install_wheel = subprocess.run(
        ["uv", "pip", "install", "--python", str(consumer_python), str(wheels[0])],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert install_wheel.returncode == 0, install_wheel.stdout + install_wheel.stderr
    assert consumer_cli.is_file(), f"wheel did not install CLI: {consumer_cli}"
    return consumer_python, consumer_cli, consumer_root


def _publish_installed_bridge(tmp_path: Path, consumer_root: Path) -> Path:
    installed_bridge_project = (
        consumer_root / "Lib" / "site-packages" / "netcoredbg_mcp" / "bridge" / "FlaUIBridge.csproj"
    )
    assert installed_bridge_project.is_file(), (
        f"wheel did not install bridge source: {installed_bridge_project}"
    )
    bridge_output = tmp_path / "installed-wheel-bridge"
    framework_dependent = os.environ.get("NETCOREDBG_MCP_TEST_BRIDGE_FRAMEWORK_DEPENDENT") == "1"
    publish_options = (
        ["--self-contained", "false", "-p:BridgeTestHost=true"]
        if framework_dependent
        else ["--self-contained"]
    )
    bridge_publish = subprocess.run(
        [
            "dotnet",
            "publish",
            str(installed_bridge_project),
            "-c",
            "Release",
            "-r",
            "win-x64",
            *publish_options,
            "-o",
            str(bridge_output),
        ],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert bridge_publish.returncode == 0, (
        f"bridge publish failed: {bridge_publish.stdout}{bridge_publish.stderr}"
    )
    bridge_path = bridge_output / "FlaUIBridge.exe"
    assert bridge_path.is_file(), f"packaged bridge publish did not produce: {bridge_path}"
    return bridge_path


@pytest.mark.gui_regression
def test_wpf_installed_media_correlation_proves_same_media_and_negatives(
    tmp_path: Path,
) -> None:
    """Prove opt-in media correlation through the installed wheel's real tools."""

    if sys.platform != "win32":
        pytest.skip("installed media correlation proof requires Windows")

    debugger_path = os.environ.get("NETCOREDBG_PATH")
    if not debugger_path or not Path(debugger_path).is_file():
        pytest.skip("installed media correlation proof requires NETCOREDBG_PATH")

    fixture_build = subprocess.run(
        ["dotnet", "build", str(FIXTURE_ROOT), "-c", "Debug"],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert fixture_build.returncode == 0, fixture_build.stdout + fixture_build.stderr

    consumer_python, consumer_cli, consumer_root = _build_installed_consumer(tmp_path)
    bridge_path = _publish_installed_bridge(tmp_path, consumer_root)

    consumer_env = dict(os.environ)
    consumer_env.pop("PYTHONPATH", None)
    consumer_env.update(
        {
            "NETCOREDBG_MCP_CONSUMER_CLI": str(consumer_cli),
            "NETCOREDBG_MCP_WPF_ROOT": str(FIXTURE_ROOT),
            "FLAUI_BRIDGE_PATH": str(bridge_path),
        }
    )
    consumer = subprocess.run(
        [str(consumer_python), str(MEDIA_CONSUMER_PROOF)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=consumer_env,
        timeout=300,
        check=False,
    )
    print(consumer.stdout, end="")
    assert consumer.returncode == 0, consumer.stdout + consumer.stderr
    assert "WPF installed media correlation evidence:" in consumer.stdout
    assert '"comparison": "SAME_MEDIA_INSTANCE"' in consumer.stdout
    assert '"missing_source"' in consumer.stdout


def test_wpf_media_consumer_uses_a_pauseless_independent_expectation() -> None:
    """The initial expectation must not depend on a running pause succeeding."""

    consumer = MEDIA_CONSUMER_PROOF.read_text(encoding="utf-8")

    assert "_media_identity_from_receipt" in consumer
    # The receipt oracle is a read-only UIA text read.
    assert '"ui_text"' in consumer
    assert '"mediaReceipt"' in consumer
    # The stopped route still exercises a real debug probe, not the receipt.
    assert "stopped_frame_identity" in consumer
    assert '"evaluate_expression"' in consumer
    # The independent expectation must be read before the first plan runs.
    assert consumer.index("_media_identity_from_receipt(session)") < consumer.index(
        "await _run_plan("
    )


def test_wpf_media_consumer_never_fabricates_diagnostics_json() -> None:
    """Every diagnostics artifact must come from the app, not the consumer."""

    consumer = MEDIA_CONSUMER_PROOF.read_text(encoding="utf-8")

    assert "_diagnostics_payload" not in consumer
    assert "write_text(" not in consumer, "the consumer must not write evidence files"
    # Paths are handed to the launched fixture through the real launch env.
    for variable in (
        "WPF_SMOKE_MEDIA_DIAGNOSTICS",
        "WPF_SMOKE_MEDIA_CONFLICT",
        "WPF_SMOKE_MEDIA_BASELINE",
        "WPF_SMOKE_MEDIA_SEED",
    ):
        assert variable in consumer, variable
    assert consumer.count("WPF_SMOKE_MEDIA_") >= 4


def test_wpf_media_consumer_controls_are_app_produced() -> None:
    """Conflict and stale controls must use real app artifacts."""

    consumer = MEDIA_CONSUMER_PROOF.read_text(encoding="utf-8")

    # The conflict control reads the app's contradictory artifact.
    assert "conflict_path" in consumer
    assert "app-diagnostics-conflict.json" in consumer
    # The stale control reads the app's one-shot startup baseline.
    assert "baseline_path" in consumer
    assert "app-diagnostics-baseline.json" in consumer
    # The stale control must not change verdict with the poll timeout.
    assert "stale_app_file" in consumer
    assert "for timeout_ms in (0, 2000, 5000):" in consumer


def test_wpf_media_tracepoint_resolver_rejects_ambiguity() -> None:
    """The tracepoint line must be resolved from source, never hardcoded."""

    consumer_module = _load_consumer_module()

    assert "TRACEPOINT_LINE = 495" not in MEDIA_CONSUMER_PROOF.read_text(encoding="utf-8")
    assert consumer_module.TRACEPOINT_STATEMENT == "PerformMediaAction();"

    import tempfile

    with tempfile.TemporaryDirectory() as temporary:
        source = Path(temporary) / "MainWindow.xaml.cs"
        source.write_text(
            "class A\n{\n    private void MediaPlayPause_Click()\n    {\n"
            "        PerformMediaAction();\n        PerformMediaAction();\n    }\n}\n",
            encoding="utf-8",
        )
        import pytest as _pytest

        with _pytest.raises(AssertionError, match="exactly one"):
            consumer_module.tracepoint_line_for(source)


def test_wpf_fixture_owns_a_real_debugger_rendezvous_frame() -> None:
    """The app must expose an app-owned frame, not rely on a native pause frame."""

    code = (FIXTURE_ROOT / "MainWindow.xaml.cs").read_text(encoding="utf-8")

    assert "WPF_SMOKE_MEDIA_WORKER" in code
    assert "Thread worker = new(RunMediaIdentityWorker)" in code
    assert "IsBackground = true" in code
    # The loop keeps an application frame on the stack for the debugger stop.
    worker = code[code.index("private static void RunMediaIdentityWorker()") :]
    worker_body = worker[: worker.index("\n    }\n")]
    assert "MediaIdentityRendezvous();" in worker_body
    assert "while (true)" in worker_body
    # The rendezvous touches the fixture type, so the frame can resolve it.
    rendezvous = code[code.index("private static void MediaIdentityRendezvous()") :]
    rendezvous_body = rendezvous[: rendezvous.index("\n    }\n")]
    assert "MainViewModel.MediaEngineId" in rendezvous_body


def test_wpf_media_consumer_drives_a_real_stopped_rendezvous() -> None:
    """The consumer must prove the frame for real, then resume before planning."""

    consumer = MEDIA_CONSUMER_PROOF.read_text(encoding="utf-8")

    assert "_await_stopped_thread" in consumer
    assert '"add_breakpoint"' in consumer
    assert '"remove_breakpoint"' in consumer
    assert '"get_call_stack"' in consumer
    assert "_prove_identity_resolves_at_rendezvous" in consumer
    # The rendezvous is verified before the measured plan starts.
    assert consumer.index("_await_stopped_thread(") < consumer.index(
        "await _run_plan("
    )
    # The breakpoint must be disarmed, or the worker loop re-traps mid-plan.
    assert consumer.index('"add_breakpoint"') < consumer.index('"remove_breakpoint"')
    # And the target must be resumed, so the measured action can still run.
    assert '"continue_execution"' in consumer


def test_wpf_media_identity_probe_declares_one_composite_read(tmp_path: Path) -> None:
    """A running identity probe selects the observed worker and reads one pair."""
    consumer_module = _load_consumer_module()
    plan = consumer_module._plan(
        diagnostics_path=tmp_path / "app.json",
        diagnostics_timeout_ms=100,
        tracepoint_file=tmp_path / "MainWindow.xaml.cs",
        tracepoint_line=37,
        worker_thread=4312,
    )
    probe = plan["cases"][0]["transitions"][0]["probes"][0]
    assert probe["thread_id"] == 4312
    assert probe["frame_name"] == consumer_module.WORKER_FRAME_NAME
    assert probe["identity"]["composite_expression"] == consumer_module.COMPOSITE_EXPRESSION

    assert probe["identity"]["separator"] == "|"


def test_wpf_media_consumer_decodes_one_dap_string_scalar() -> None:
    """A JSON-quoted DAP scalar must decode before splitting on the separator."""

    consumer_module = _load_consumer_module()

    assert consumer_module._decode_string_scalar('"a|b"') == "a|b"
    assert consumer_module._decode_string_scalar("a|b") == "a|b"
    # Truncated or non-string JSON stays untouched rather than raising.
    assert consumer_module._decode_string_scalar('"a|b') == '"a|b'
    assert consumer_module._decode_string_scalar("") == ""


def test_wpf_media_rendezvous_line_is_resolved_not_hardcoded() -> None:
    """The rendezvous statement must be located in fixture source."""

    consumer_module = _load_consumer_module()
    source = FIXTURE_ROOT / consumer_module.TRACEPOINT_FILE_NAME

    line = consumer_module.rendezvous_line_for(source)
    lines = source.read_text(encoding="utf-8").splitlines()

    assert lines[line - 1].strip() == consumer_module.RENDEZVOUS_STATEMENT

    import tempfile

    with tempfile.TemporaryDirectory() as temporary:
        ambiguous = Path(temporary) / "MainWindow.xaml.cs"
        ambiguous.write_text(
            "class A\n{\n    void M()\n    {\n"
            "        _ = MainViewModel.MediaEngineId.Length;\n"
            "        _ = MainViewModel.MediaEngineId.Length;\n    }\n}\n",
            encoding="utf-8",
        )
        import pytest as _pytest

        with _pytest.raises(AssertionError, match="exactly one rendezvous"):
            consumer_module.rendezvous_line_for(ambiguous)
