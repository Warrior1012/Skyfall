"""CLI entry point for Skyfall V2 desktop automation."""
import sys
import json
import ctypes
import uuid
from pathlib import Path
from config import DB_PATH, load_config
from db import Database
from router import route_instruction
from safety import PermissionLevel, SafetyError, SafetyGate, StopController
import tools
import desktop_automation
import visual_perception
import input_automation


ACTION_LAYER = {
    "open_app": "WIN_API",
    "open_path": "WIN_API",
    "open_url": "WIN_API",
    "search_files": "PYTHON_SCRIPT",
    "inspect_window": "UIA",
    "list_windows": "WIN_API",
    "inspect_app": "UIA",
    "focus_app": "WIN_API",
    "capture_screen_for_app": "VISUAL_AI",
    "click_control_in_app": "UIA",
    "capture_screen": "VISUAL_AI",
    "analyze_screen": "VISUAL_AI",
    "analyze_screen_for_app": "VISUAL_AI",
    "click_control_expect_text": "UIA",
    "click_control": "UIA",
    "type_text": "INPUT",
    "press_keys": "INPUT",
    "scroll": "INPUT",
    "click_point": "INPUT",
    "click_ocr_text": "VISUAL_INPUT",
    "detect_visual_controls": "VISUAL_AI",
    "detect_visual_controls_for_app": "VISUAL_AI",
    "voice_input": "VOICE_LOCAL",
}


def _configure_utf8_console():
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _safe_db(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except Exception as db_exc:
        print(f"[DB warning] Could not record event: {type(db_exc).__name__}")


def _prompt_confirmation(level: PermissionLevel, action: str, target: str) -> str:
    if level == PermissionLevel.L3_EXPLICIT:
        ans = input(f"Explicit approval required for {action} ({target}). Type APPROVE to continue: ").strip()
        return ans
    if level == PermissionLevel.L2_CONFIRM:
        ans = input(f"Confirmation required for {action} ({target}). Type YES to continue: ").strip().upper()
        return ans
    return None


def _prompt_path_choice(matches, stop_check=None):
    """CLI selector; future voice/visual frontends can render the same matches."""
    print("\nMultiple folders found. Which one should I open?")
    for index, path in enumerate(matches, 1):
        print(f"  [{index}] {path}")
    print("  [0] Cancel")

    while True:
        if stop_check:
            stop_check()
        try:
            answer = input(f"Choose a folder (0-{len(matches)}) > ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nFolder selection cancelled.")
            return None
        if stop_check:
            stop_check()
        if answer == "0":
            return None
        if answer.isdigit() and 1 <= int(answer) <= len(matches):
            return matches[int(answer) - 1]
        print(f"Enter a number from 0 to {len(matches)}.")


def _prompt_file_choice(matches, stop_check=None):
    """Display file search matches and return the selected path, or None to cancel."""
    print("\nMatching files. Which one should I open?")
    for index, item in enumerate(matches, 1):
        path = Path(item)
        suffix = path.suffix.lower() or "no extension"
        print(f"  [{index}] {path.name} ({suffix})")
        print(f"      {path}")
    print("  [0] Cancel")

    while True:
        if stop_check:
            stop_check()
        try:
            answer = input(f"Choose a file (0-{len(matches)}) > ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nFile selection cancelled.")
            return None
        if stop_check:
            stop_check()
        if answer == "0":
            return None
        if answer.isdigit() and 1 <= int(answer) <= len(matches):
            return matches[int(answer) - 1]
        print(f"Enter a number from 0 to {len(matches)}.")


def _set_per_monitor_dpi_awareness():
    """Request Per-Monitor V2 coordinates before UIA or DXcam initialization."""
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        # Older Windows builds or an already-established awareness context may reject it.
        pass


def main():
    _set_per_monitor_dpi_awareness()
    _configure_utf8_console()

    if sys.platform != "win32":
        print("Skyfall V2 currently requires Windows 10/11.")
        return

    config = load_config()
    if config.privacy_mode not in ("PRIVATE", "FREE_CLOUD_OPT_IN", "PAID_BYOK"):
        print("Invalid privacy mode. Refusing to start.")
        return

    db = Database(DB_PATH, retention_days=config.retention_days)
    safety = SafetyGate(db, config.privacy_mode)
    stop = StopController()
    hotkey_ok = stop.start_global_hotkey(enable_esc_double_tap=True)

    print(f"\nSkyfall V2.0-alpha | {safety.privacy_mode.value} MODE")
    print(f"Database: {DB_PATH}")
    print('Commands: list windows | inspect app <name or pid:N> | focus app <name> | analyze screen [for <app>] | click control <name> in <app> expect text <text> | capture screen for <app> | click control <name> in <app> | inspect window | analyze screen | detect visual controls [for <app>] | capture screen | click control <exact name> | type text "..." in <app> | press keys CTRL+S in <app> | scroll down 3 in <app> | click point x,y in <app> | click text "..." in <app> | open app/folder/file/URL | search files | voice | stop | exit')
    if hotkey_ok:
        print("Global stop: Ctrl+Alt+Esc or double-tap Esc")
    else:
        print(f"Global hotkey unavailable ({stop.hotkey_error}); use the stop command or Ctrl+C.")
    print("V2 desktop observation is privacy-gated. Screen frames stay in memory and are not saved.\n")

    try:
        while True:
            try:
                instruction = input("You > ").strip()
            except (KeyboardInterrupt, EOFError):
                print("\nExiting.")
                break

            if not instruction:
                continue
            if instruction.casefold() in {"exit", "quit"}:
                break

            route = route_instruction(instruction)
            action = route["action"]
            if action == "voice_input":
                # Clear a previous stop before starting a new, explicitly requested command.
                stop.reset()
                voice_confirmation = _prompt_confirmation(
                    PermissionLevel.L2_CONFIRM, "voice_input", "local microphone"
                )
                from voice_input import listen_and_transcribe, VoiceInputError
                try:
                    safety.authorize_action(
                        "voice_input", instruction="explicit local voice capture",
                        confirmation=voice_confirmation, target="local microphone",
                    )
                    # A stop pressed during the confirmation prompt must prevent microphone capture.
                    stop.check()
                    spoken_instruction = listen_and_transcribe(stop_check=stop.check)
                except (SafetyError, VoiceInputError) as exc:
                    print(f"Voice input failed: {exc}")
                    continue
                print(f"Heard: {spoken_instruction}")
                instruction = spoken_instruction
                route = route_instruction(instruction)
                action = route["action"]
                if action in {"unknown", "voice_input"}:
                    print("The spoken instruction is not a supported Skyfall command. Nothing was executed.")
                    continue
                if action == "stop":
                    stop.request_stop()
                    print("Stop requested.")
                    continue
            if action == "stop":
                stop.request_stop()
                print("Stop requested. Any active loop will cancel; run a new command to continue or type exit.")
                continue
            if action == "unknown":
                print("I don't have a supported Skyfall V2.0-alpha tool for that instruction. Nothing was executed.")
                continue

            task_id = str(uuid.uuid4())
            target = route["args"].get("target") or route["args"].get("app", "")
            layer = ACTION_LAYER.get(action, "PYTHON_SCRIPT")
            level = PermissionLevel.L2_CONFIRM
            task_created = False

            try:
                db.create_task(
                    task_id,
                    instruction,
                    privacy_mode=safety.privacy_mode.value,
                    save_history=config.save_history,
                )
                task_created = True
                stop.reset()

                level = safety.classify_permission(action, instruction=instruction, target=target)
                confirmation = None
                if level in (PermissionLevel.L2_CONFIRM, PermissionLevel.L3_EXPLICIT):
                    confirmation = _prompt_confirmation(level, action, target)

                level = safety.authorize_action(
                    action,
                    instruction=instruction,
                    confirmation=confirmation,
                    target=target,
                    task_id=task_id,
                )
                stop.check()

                if action == "list_windows":
                    observation = desktop_automation.list_windows(safety, stop_check=stop.check)
                    result = json.dumps(observation, ensure_ascii=False, indent=2)
                    verification = "passed"
                    details = {"window_count": observation["window_count"]}
                elif action == "inspect_app":
                    app_target = route["args"]["app"]
                    observation = desktop_automation.observe_active_window(
                        safety, target=app_target, stop_check=stop.check
                    )
                    result = json.dumps(observation, ensure_ascii=False, indent=2)
                    verification = "passed"
                    details = {
                        "window_title": observation["window"]["title"],
                        "process_name": observation["window"]["process_name"],
                        "element_count": observation["element_count"],
                    }
                elif action == "focus_app":
                    app_target = route["args"]["app"]
                    focus_result = desktop_automation.focus_target_window(
                        app_target, safety, stop_check=stop.check
                    )
                    result = f"Focused {focus_result['window']['title']}."
                    verification = "passed"
                    details = focus_result
                elif action in {"detect_visual_controls", "detect_visual_controls_for_app"}:
                    app_target = route["args"].get("app")
                    observation = visual_perception.analyze_screen(
                        safety, target=app_target, stop_check=stop.check
                    )
                    result = json.dumps({
                        "window": observation["window"],
                        "visual": observation["visual"],
                        "stored": False,
                    }, ensure_ascii=False, indent=2)
                    verification = "passed"
                    details = {
                        "candidate_count": observation["visual"]["candidate_count"],
                        "score_type": observation["visual"]["score_type"],
                        "stored": False,
                    }
                elif action == "analyze_screen_for_app":
                    app_target = route["args"]["app"]
                    observation = visual_perception.analyze_screen(
                        safety, target=app_target, stop_check=stop.check
                    )
                    result = json.dumps(observation, ensure_ascii=False, indent=2)
                    verification = "passed"
                    details = {
                        "text_count": observation["ocr"]["text_count"],
                        "element_count": observation["ui"]["element_count"],
                        "stored": False,
                    }
                elif action == "analyze_screen":
                    observation = visual_perception.analyze_screen(
                        safety, stop_check=stop.check
                    )
                    result = json.dumps(observation, ensure_ascii=False, indent=2)
                    verification = "passed"
                    details = {
                        "text_count": observation["ocr"]["text_count"],
                        "element_count": observation["ui"]["element_count"],
                        "stored": False,
                    }
                elif action == "capture_screen_for_app":
                    app_target = route["args"]["app"]
                    frame, metadata = desktop_automation.capture_screen(
                        safety, target=app_target, stop_check=stop.check
                    )
                    result = (
                        f"Captured {metadata['width']}x{metadata['height']} frame from "
                        f"{metadata['window']['title']!r}. Frame remains in memory; not saved."
                    )
                    del frame
                    verification = "passed"
                    details = {"width": metadata["width"], "height": metadata["height"], "stored": False}
                elif action == "click_control_expect_text":
                    app_target = route["args"]["app"]
                    expected_text = route["args"]["expected_text"]
                    click_result = desktop_automation.click_control_exact(
                        target, safety, window_target=app_target, stop_check=stop.check
                    )
                    # The same explicit YES authorizes the bounded post-action screen check.
                    safety.authorize_action(
                        "analyze_screen",
                        instruction=f"verify expected text {expected_text}",
                        confirmation=confirmation,
                        target=app_target,
                        task_id=task_id,
                    )
                    observation = visual_perception.analyze_screen(
                        safety, target=app_target, stop_check=stop.check
                    )
                    matched = visual_perception.expected_text_present(
                        observation, expected_text
                    )
                    result = (
                        f"Expected text detected after the click: {expected_text!r}."
                        if matched else
                        f"Click was executed, but expected text was not detected: {expected_text!r}."
                    )
                    verification = "passed" if matched else "failed"
                    details = {
                        "expected_text_found": matched,
                        "text_count": observation["ocr"]["text_count"],
                        "element_count": observation["ui"]["element_count"],
                        "click_state_change_detected": click_result.get("verified", False),
                        "stored": False,
                    }
                elif action == "click_control_in_app":
                    app_target = route["args"]["app"]
                    click_result = desktop_automation.click_control_exact(
                        target, safety, window_target=app_target, stop_check=stop.check
                    )
                    result = click_result["verification"]
                    verification = "passed" if click_result["verified"] else "not_checked"
                    details = click_result
                elif action == "inspect_window":
                    observation = desktop_automation.observe_active_window(safety, stop_check=stop.check)
                    result = json.dumps(observation, ensure_ascii=False, indent=2)
                    verification = "passed"
                    details = {
                        "window_title": observation["window"]["title"],
                        "process_name": observation["window"]["process_name"],
                        "element_count": observation["element_count"],
                    }
                elif action == "capture_screen":
                    frame, metadata = desktop_automation.capture_screen(safety, stop_check=stop.check)
                    result = (
                        f"Captured {metadata['width']}x{metadata['height']} frame from "
                        f"{metadata['window']['title']!r}. Frame remains in memory; not saved."
                    )
                    del frame
                    verification = "passed"
                    details = {
                        "width": metadata["width"],
                        "height": metadata["height"],
                        "stored": False,
                    }
                elif action == "type_text":
                    input_result = input_automation.type_text(
                        route["args"]["text"], safety, target=route["args"]["app"],
                        stop_check=stop.check,
                    )
                    result = f"Dispatched {input_result['typed_characters']} text characters to {input_result['window']['title']}."
                    verification = "not_checked"
                    details = {"typed_characters": input_result["typed_characters"], "verification": input_result["verification"]}
                elif action == "press_keys":
                    input_result = input_automation.press_keys(
                        route["args"]["keys"], safety, target=route["args"]["app"],
                        stop_check=stop.check,
                    )
                    result = f"Dispatched {input_result['keys']} to {input_result['window']['title']}."
                    verification = "not_checked"
                    details = {"keys": input_result["keys"], "verification": input_result["verification"]}
                elif action == "scroll":
                    input_result = input_automation.scroll(
                        route["args"]["direction"], route["args"]["amount"], safety,
                        target=route["args"]["app"], stop_check=stop.check,
                    )
                    result = f"Scrolled {input_result['direction']} {input_result['amount']} steps in {input_result['window']['title']}."
                    verification = "not_checked"
                    details = {"direction": input_result["direction"], "amount": input_result["amount"], "verification": input_result["verification"]}
                elif action == "click_ocr_text":
                    input_result = input_automation.click_ocr_text(
                        route["args"]["text"], safety, target=route["args"]["app"],
                        stop_check=stop.check,
                    )
                    result = f"Clicked the unique OCR match {input_result['matched_text']!r} in {input_result['window']['title']}."
                    verification = "not_checked"
                    details = {"matched_text": input_result["matched_text"], "ocr_confidence": input_result["ocr_confidence"], "verification": input_result["verification"]}
                elif action == "click_point":
                    input_result = input_automation.click_point(
                        route["args"]["x"], route["args"]["y"], safety,
                        target=route["args"]["app"], stop_check=stop.check,
                    )
                    result = f"Clicked desktop coordinate ({input_result['x']}, {input_result['y']}) in {input_result['window']['title']}."
                    verification = "not_checked"
                    details = {"x": input_result["x"], "y": input_result["y"], "verification": input_result["verification"]}
                elif action == "click_control":
                    click_result = desktop_automation.click_control_exact(
                        target, safety, stop_check=stop.check
                    )
                    result = click_result["verification"]
                    verification = "passed" if click_result["verified"] else "not_checked"
                    details = click_result
                elif action == "open_app":
                    result = tools.open_app(target)
                    verification = "not_checked"
                    details = {"app": target.casefold()}
                elif action == "open_path":
                    try:
                        result = tools.open_path(
                            target,
                            expected_kind=route["args"].get("expected_kind"),
                            allow_executable=(level == PermissionLevel.L3_EXPLICIT and confirmation == "APPROVE"),
                            stop_check=stop.check,
                        )
                    except tools.AmbiguousPathError as exc:
                        selected = _prompt_path_choice(exc.matches, stop_check=stop.check)
                        if selected is None:
                            raise tools.SelectionCancelled("Folder selection cancelled.")
                        result = tools.open_path(
                            selected,
                            expected_kind="folder",
                            allow_executable=False,
                            stop_check=stop.check,
                        )
                    verification = "not_checked"
                    details = {"kind": route["args"].get("expected_kind") or "any"}
                elif action == "open_url":
                    result = tools.open_url(target)
                    verification = "not_checked"
                    details = {"scheme": target.split(":", 1)[0].casefold()}
                elif action == "search_files":
                    found = tools.search_files(target, stop_check=stop.check)
                    if not found:
                        result = "No matching files found."
                        verification = "passed"
                        details = {"match_count": 0}
                    else:
                        selected = _prompt_file_choice(found, stop_check=stop.check)
                        if selected is None:
                            raise tools.SelectionCancelled("File selection cancelled.")

                        selected_path = Path(selected)
                        selected_kind = "folder" if selected_path.is_dir() else "file"
                        open_instruction = f"open {selected_kind} {selected}"
                        open_level = safety.classify_permission(
                            "open_path", instruction=open_instruction, target=selected
                        )
                        open_confirmation = None
                        if open_level in (PermissionLevel.L2_CONFIRM, PermissionLevel.L3_EXPLICIT):
                            open_confirmation = _prompt_confirmation(
                                open_level, "open_path", selected
                            )
                        safety.authorize_action(
                            "open_path",
                            instruction=open_instruction,
                            confirmation=open_confirmation,
                            target=selected,
                            task_id=task_id,
                        )
                        stop.check()
                        result = tools.open_path(
                            selected,
                            expected_kind=selected_kind,
                            allow_executable=(
                                open_level == PermissionLevel.L3_EXPLICIT
                                and open_confirmation == "APPROVE"
                            ),
                            stop_check=stop.check,
                        )
                        verification = "not_checked"
                        details = {
                            "match_count": len(found),
                            "selected_path": str(selected_path),
                            "selected_kind": selected_kind,
                        }
                else:
                    raise tools.ToolError("Unsupported action.")

                stop.check()
                step_status = "failed" if verification == "failed" else "ok"
                task_status = "failed" if verification == "failed" else "completed"
                _safe_db(
                    db.log_step,
                    task_id, 1, action, layer, level.value, verification,
                    status=step_status, details=details,
                )
                _safe_db(
                    db.update_task, task_id, task_status,
                    checkpoint={"completed_action": action},
                )
                print(result)
            except tools.SelectionCancelled as exc:
                if task_created:
                    _safe_db(db.update_task, task_id, "cancelled", error_code="E_SEC_02")
                print(str(exc))
            except SafetyError as exc:
                task_status = "cancelled" if exc.code == "E_SEC_02" else "blocked"
                step_status = "skipped" if exc.code == "E_SEC_02" else "blocked"
                if task_created:
                    _safe_db(
                        db.log_step,
                        task_id, 1, action, layer, level.value, "failed",
                        status=step_status,
                        error_code=exc.code,
                        details={"reason_code": exc.code},
                    )
                    _safe_db(db.update_task, task_id, task_status, error_code=exc.code)
                _safe_db(db.log_security_event, exc.code, "warning", str(exc), task_id=task_id if task_created else None)
                print(f"Blocked [{exc.code}]: {exc}")
            except Exception as exc:
                code = "E_WIN_01" if "DPI" in str(exc) else "E_WIN_00"
                if task_created:
                    _safe_db(
                        db.log_step,
                        task_id, 1, action, layer, level.value, "failed",
                        status="failed",
                        error_code=code,
                        details={"error_type": type(exc).__name__},
                    )
                    _safe_db(db.update_task, task_id, "failed", error_code=code)
                _safe_db(db.log_security_event, code, "error", type(exc).__name__, task_id=task_id if task_created else None)
                print(f"Task failed [{code}]: {exc}")
    finally:
        desktop_automation.release_cameras()
        stop.cleanup()


if __name__ == "__main__":
    main()
