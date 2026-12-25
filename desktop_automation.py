"""Privacy-gated Windows desktop observation and UI Automation primitives for Skyfall V2."""
from __future__ import annotations
import hashlib
import ipaddress
import math
import os
import re
import threading
import time
from urllib.parse import urlparse

from safety import SafetyError

BROWSER_PROCESSES = frozenset({"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe"})
UNSUPPORTED_BROWSER_PROCESSES = frozenset({
    "vivaldi.exe", "chromium.exe", "yandex.exe", "waterfox.exe",
    "librewolf.exe", "zen.exe", "arc.exe", "msedgewebview2.exe", "browser.exe",
})
BROWSER_ADDRESS_IDS = ("omnibox", "addressEditBox", "urlbar-input")
_CAMERA_CACHE = {}
_CAMERA_LOCK = threading.RLock()
CLICKABLE_CONTROL_TYPES = frozenset({"Button", "Hyperlink", "TabItem", "MenuItem", "CheckBox", "RadioButton"})

class DesktopAutomationError(RuntimeError):
    """Raised when a desktop observation or UIA action cannot be completed."""

def _require_windows():
    if os.name != "nt":
        raise DesktopAutomationError("Skyfall V2 desktop automation requires Windows 10/11.")

def _ensure_per_monitor_dpi_awareness_v2():
    """Keep this thread's Win32 geometry APIs in physical PMv2 coordinates."""
    _require_windows()
    try:
        import ctypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        set_context = user32.SetThreadDpiAwarenessContext
        get_context = user32.GetThreadDpiAwarenessContext
        are_equal = user32.AreDpiAwarenessContextsEqual
        set_context.argtypes = [ctypes.c_void_p]
        set_context.restype = ctypes.c_void_p
        get_context.argtypes = []
        get_context.restype = ctypes.c_void_p
        are_equal.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        are_equal.restype = ctypes.c_bool

        per_monitor_v2 = ctypes.c_void_p(-4)
        previous = set_context(per_monitor_v2)
        if not previous:
            error_code = ctypes.get_last_error()
            raise DesktopAutomationError(
                f"Windows could not set Per-Monitor DPI Awareness v2 (error {error_code})."
            )
        current = get_context()
        if not are_equal(current, per_monitor_v2):
            set_context(previous)
            raise DesktopAutomationError(
                "Windows did not activate Per-Monitor DPI Awareness v2; coordinate capture is blocked."
            )
    except DesktopAutomationError:
        raise
    except Exception as exc:
        raise DesktopAutomationError(
            f"Per-Monitor DPI Awareness v2 could not be verified ({type(exc).__name__})."
        ) from None


def _active_window():
    _require_windows()
    try:
        from pywinauto import Desktop
        import psutil
        import win32gui

        # pywinauto Desktop has no get_active() method. Ask Windows for the
        # foreground HWND, then wrap that exact handle with the UIA backend.
        hwnd = int(win32gui.GetForegroundWindow())
        if hwnd <= 0:
            raise DesktopAutomationError("No active desktop window was found.")
        window = Desktop(backend="uia").window(handle=hwnd).wrapper_object()
        if window is None:
            raise DesktopAutomationError("Could not wrap the active desktop window.")
        title = (window.window_text() or "").strip()
        pid = int(window.process_id())
        if pid <= 0:
            raise DesktopAutomationError("Could not identify the active window process.")
        process_name = psutil.Process(pid).name()
        if not title or not process_name:
            raise DesktopAutomationError("Active window context is incomplete; refusing to inspect it.")
        return window, title, process_name, pid
    except DesktopAutomationError:
        raise
    except Exception as exc:
        raise DesktopAutomationError(f"Could not inspect the active Windows window ({type(exc).__name__}).") from exc

def _looks_like_web_address(value: str):
    raw = (value or "").strip()
    if not raw or any(ch.isspace() for ch in raw) or len(raw) > 4096:
        return None
    candidate = raw if "://" in raw else "https://" + raw
    try:
        parsed = urlparse(candidate)
        host = (parsed.hostname or "").casefold().rstrip(".")
        if parsed.scheme.casefold() not in {"http", "https"} or not host:
            return None
        try:
            ipaddress.ip_address(host)
            valid_host = True
        except ValueError:
            valid_host = (
                host == "localhost"
                or ("." in host and bool(re.fullmatch(r"[a-z0-9.-]+", host))
                    and not host.startswith(".") and not host.endswith(".") and ".." not in host)
            )
        if not valid_host or parsed.username or parsed.password:
            return None
        # Accessing .port validates malformed and out-of-range ports.
        _ = parsed.port
        return candidate
    except ValueError:
        return None


def _looks_like_browser_process(process_name: str) -> bool:
    """Conservatively recognize browser-like executable names for fail-closed routing."""
    name = os.path.basename(str(process_name or "")).casefold()
    stem = name[:-4] if name.endswith(".exe") else name
    if name in BROWSER_PROCESSES or name in UNSUPPORTED_BROWSER_PROCESSES:
        return True
    browser_markers = (
        "browser", "chrome", "chromium", "firefox", "brave", "opera",
        "msedge", "vivaldi", "yandex", "waterfox", "librewolf", "zen",
        "torbrowser", "floorp", "palemoon", "seamonkey", "midori",
        "maxthon", "slimjet", "sidekick", "wavebox", "thorium",
        "iridium", "centbrowser", "falkon", "qutebrowser", "epicweb",
    )
    return any(marker in stem for marker in browser_markers)


def _browser_url(window, process_name: str) -> str:
    process = (process_name or "").casefold()
    if process in UNSUPPORTED_BROWSER_PROCESSES:
        raise DesktopAutomationError("Browser capture blocked: this browser is not yet supported.")
    if process not in BROWSER_PROCESSES:
        if _looks_like_browser_process(process):
            raise DesktopAutomationError("Browser capture blocked: this browser is not yet supported.")
        return ""

    # Only browser-owned, well-known chrome AutomationIds are trusted. Searching
    # arbitrary Edit descendants lets a webpage spoof its own search/address field.
    for automation_id in BROWSER_ADDRESS_IDS:
        try:
            address = window.child_window(auto_id=automation_id, control_type="Edit").wrapper_object()
            if not address.is_visible() or not address.is_enabled():
                continue
            info = address.element_info
            actual_id = str(getattr(info, "automation_id", "") or "")
            if actual_id != automation_id:
                continue
            try:
                is_password = _is_password_edit_control(address, info)
            except Exception:
                raise DesktopAutomationError(
                    "Browser capture blocked: address-bar sensitivity could not be verified."
                ) from None
            if is_password:
                raise DesktopAutomationError(
                    "Browser capture blocked: the trusted address control is marked as a password field."
                )
            normalized = _looks_like_web_address(address.get_value() or "")
            if normalized:
                return normalized
        except DesktopAutomationError:
            raise
        except Exception:
            continue
    raise DesktopAutomationError("Browser capture blocked: trusted browser address control for the current URL was not found.")

def _window_handle(window):
    """Read a pywinauto HWND whether the wrapper exposes handle as a method or int."""
    try:
        handle_attr = getattr(window, "handle")
        handle = handle_attr() if callable(handle_attr) else handle_attr
        if isinstance(handle, bool):
            raise TypeError("Boolean is not a valid HWND.")
        hwnd = int(handle)
        if hwnd <= 0:
            raise ValueError("HWND must be positive.")
        return hwnd
    except Exception as exc:
        raise DesktopAutomationError("Could not identify the active window handle.") from exc


def _process_created_at(pid: int) -> float:
    """Return the OS process creation time used to detect PID/HWND reuse."""
    try:
        import psutil
        created_at = float(psutil.Process(pid).create_time())
    except Exception:
        raise DesktopAutomationError(
            "Desktop capture blocked: the target process incarnation could not be verified."
        ) from None
    if not math.isfinite(created_at) or created_at <= 0:
        raise DesktopAutomationError(
            "Desktop capture blocked: the target process incarnation is invalid."
        )
    return created_at


def _context(safety_gate, target=None):
    _ensure_per_monitor_dpi_awareness_v2()
    if safety_gate is None or not callable(getattr(safety_gate, "assert_capture_allowed", None)):
        raise DesktopAutomationError("A privacy SafetyGate is required for desktop observation.")
    if target:
        window, title, process_name, pid, hwnd = _resolve_window_target(target)
    else:
        window, title, process_name, pid = _active_window()
        hwnd = _window_handle(window)
    process_key = process_name.casefold()
    # Known browser processes and recognizable vendor/browser names must use
    # the trusted URL-aware route. Unknown browser-like executables fail closed.
    if _looks_like_browser_process(process_name) and process_key not in BROWSER_PROCESSES:
        raise DesktopAutomationError("Desktop capture blocked: this browser's URL cannot be verified.")
    process_created_at = _process_created_at(pid)

    # Apply title/process privacy rules before reading browser UI for its URL.
    safety_gate.assert_capture_allowed(title, process_name, url="")
    url = _browser_url(window, process_name)
    # Re-check with the confirmed URL so URL-based privacy rules remain fail-closed.
    safety_gate.assert_capture_allowed(title, process_name, url=url)

    is_browser = process_key in BROWSER_PROCESSES
    title_digest = hashlib.sha256(title.casefold().encode("utf-8")).hexdigest()
    # Browser titles and the full current URL may contain user data, page names,
    # query tokens and fragments. They are used transiently for the local
    # blocklist check only; never return them in observation metadata.
    return window, {
        "title": "" if is_browser else title,
        "title_sha256": title_digest,
        "process_name": process_name,
        "process_id": pid,
        "process_created_at": process_created_at,
        "url": "",
        "hwnd": hwnd,
    }

def _stop(stop_check):
    if stop_check:
        stop_check()


def _iter_controls(window, *, max_nodes=2000, timeout_seconds=2.0, stop_check=None, raise_on_limit=True):
    """Lazily traverse UIA descendants with a node and wall-clock budget."""
    iterator_factory = getattr(window, "iter_descendants", None)
    if callable(iterator_factory):
        iterator = iter(iterator_factory())
    else:
        # Compatibility fallback for wrappers without a lazy iterator. The
        # fallback is node-limited after materialization, so it cannot protect
        # against a provider that blocks inside descendants(); callers still
        # get cooperative checks once the wrapper returns.
        iterator = iter(window.descendants())
    deadline = time.monotonic() + max(0.05, float(timeout_seconds))
    visited = 0
    limit = max(1, int(max_nodes))
    while True:
        _stop(stop_check)
        if time.monotonic() >= deadline:
            raise DesktopAutomationError("UI Automation traversal exceeded its time budget.")
        try:
            control = next(iterator)
        except StopIteration:
            return
        if visited >= limit:
            if raise_on_limit:
                raise DesktopAutomationError("UI Automation traversal exceeded its node budget.")
            return
        visited += 1
        yield control


def _is_password_edit_control(control, info):
    """Read the standard UIA IsPassword property from a pywinauto UIA element."""
    # A bool property can be supplied by a wrapper or test double. The standard
    # pywinauto UIAElementInfo API instead exposes the underlying COM element.
    value = getattr(info, "is_password", None)
    if isinstance(value, bool):
        return value

    element = getattr(info, "element", None)
    getter = getattr(element, "GetCurrentPropertyValue", None)
    if callable(getter):
        # UIA_IsPasswordPropertyId from UIAutomationClient.h.
        # GetCurrentPropertyValue returns the property's documented default
        # (FALSE) when a provider does not implement it.
        value = getter(30019)
        if isinstance(value, bool):
            return value

    # Compatibility with wrappers that expose password status directly.
    probe = getattr(control, "is_password", None)
    if isinstance(probe, bool):
        return probe
    if callable(probe):
        value = probe()
        if isinstance(value, bool):
            return value

    raise DesktopAutomationError(
        "UI Automation could not return a boolean IsPassword value for an Edit control."
    )


def _assert_no_password_fields(window, stop_check=None):
    """Block capture before DXcam when UIA marks an Edit control as a password."""
    for control in _iter_controls(
        window, max_nodes=3000, timeout_seconds=2.0, stop_check=stop_check
    ):
        _stop(stop_check)
        try:
            info = control.element_info
            control_type = str(getattr(info, "control_type", "") or "").casefold()
        except Exception:
            # An unreadable UIA node might be a protected Edit control. Do not
            # assume that an inaccessible control is harmless before capture.
            raise SafetyError(
                "E_PRIV_02",
                "Screen capture blocked because UIA control sensitivity could not be verified.",
            ) from None
        if control_type != "edit":
            continue
        try:
            is_password = _is_password_edit_control(control, info)
        except Exception as exc:
            raise SafetyError(
                "E_PRIV_02",
                "Screen capture blocked because password-field status could not be verified.",
            ) from exc
        if is_password:
            raise SafetyError(
                "E_PRIV_02",
                "Screen capture blocked because a password field is present.",
            )

def _selected_state(control, control_type):
    """Return a trusted UIA Toggle/SelectionItem state, or None when unavailable."""
    kind = str(control_type or "").casefold()

    def as_bool(value):
        if type(value) is bool:
            return value
        if type(value) is int and value in (0, 1):
            return bool(value)
        return None

    if kind == "checkbox":
        probe = getattr(control, "get_toggle_state", None)
        if callable(probe):
            try:
                state = as_bool(probe())
                if state is not None:
                    return state
            except Exception:
                pass
        pattern = getattr(control, "iface_toggle", None)
        if pattern is not None:
            try:
                state = as_bool(getattr(pattern, "CurrentToggleState", None))
                if state is not None:
                    return state
            except Exception:
                pass
        return None

    if kind in {"radiobutton", "tabitem"}:
        probe = getattr(control, "is_selected", None)
        if callable(probe):
            try:
                state = as_bool(probe())
                if state is not None:
                    return state
            except Exception:
                pass
        pattern = getattr(control, "iface_selection_item", None)
        if pattern is not None:
            try:
                state = as_bool(getattr(pattern, "CurrentIsSelected", None))
                if state is not None:
                    return state
            except Exception:
                pass
    return None


def _element_record(control, *, suppress_browser_tab_metadata: bool = False):
    info = control.element_info
    control_type = (getattr(info, "control_type", "") or "").strip()
    sensitive = False
    automation_id = (getattr(info, "automation_id", "") or "").strip()
    if control_type.casefold() == "edit":
        try:
            sensitive = _is_password_edit_control(control, info)
        except Exception:
            raise SafetyError(
                "E_PRIV_02",
                "UIA observation blocked because Edit sensitivity could not be verified.",
            ) from None
    is_browser_address = (
        suppress_browser_tab_metadata
        and control_type.casefold() == "edit"
        and automation_id in BROWSER_ADDRESS_IDS
    )
    # The browser address Edit can expose the current URL as its UIA name.
    # Treat it as protected metadata, not an actionable field, in all snapshots.
    sensitive = sensitive or is_browser_address
    is_browser_tab = (
        suppress_browser_tab_metadata
        and control_type.casefold() in {"tab", "tabitem"}
    )
    try:
        rect = control.rectangle()
        bounds = [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)]
    except Exception:
        bounds = None
    try:
        enabled = bool(control.is_enabled())
    except Exception:
        enabled = False
    try:
        visible = bool(control.is_visible())
    except Exception:
        visible = False
    return {
        # A provider must never be able to serialize a password Edit's label.
        # Preserve a non-identifying marker so typed observation contracts can
        # retain the protected region without carrying its provider-supplied label.
        "name": (
            "[protected]" if sensitive else
            "[browser tab]" if is_browser_tab else
            (getattr(info, "name", "") or "").strip()
        ),
        "control_type": control_type,
        "automation_id": "" if sensitive or is_browser_tab else automation_id,
        "enabled": enabled,
        "visible": visible,
        "sensitive": sensitive,
        "selected": _selected_state(control, control_type),
        "bounds": bounds,
    }

def _fingerprint(records):
    stable = [
        (r["name"], r["control_type"], r["automation_id"], r["enabled"],
         r["visible"], r.get("selected"), r.get("sensitive", False))
        for r in records
    ]
    return hashlib.sha256(repr(stable).encode("utf-8")).hexdigest()

def _observe_window(window, context, *, max_elements: int = 80, stop_check=None):
    records = []
    suppress_browser_tabs = str(context.get("process_name") or "").casefold() in BROWSER_PROCESSES
    try:
        for control in _iter_controls(
            window, max_nodes=max(1, min(int(max_elements), 200)),
            timeout_seconds=1.5, stop_check=stop_check, raise_on_limit=False,
        ):
            _stop(stop_check)
            try:
                record = _element_record(
                    control, suppress_browser_tab_metadata=suppress_browser_tabs,
                )
            except SafetyError:
                raise
            except Exception:
                continue
            if record["name"] or record["control_type"]:
                records.append(record)
    except SafetyError:
        raise
    except Exception as exc:
        raise DesktopAutomationError(f"UI Automation tree could not be read ({type(exc).__name__}).") from None
    return {"window": context, "elements": records, "element_count": len(records), "fingerprint": _fingerprint(records)}

def observe_active_window(safety_gate, *, target=None, max_elements: int = 80, stop_check=None):
    """Return a bounded UIA snapshot. Sensitive contexts are rejected before tree traversal."""
    _stop(stop_check)
    window, context = _context(safety_gate, target=target)
    return _observe_window(window, context, max_elements=max_elements, stop_check=stop_check)

def observe_active_window_for_hybrid(safety_gate, *, target=None, max_elements: int = 80, stop_check=None):
    """Return ephemeral, privacy-filtered UIA metadata for hybrid action contracts.

    No screenshots or control values are captured. _context() applies the
    existing privacy gate before UIA traversal and validates browser origins.
    Password Edit controls are marked sensitive; an unknown IsPassword value
    causes a fail-closed error.
    """
    _stop(stop_check)
    if type(max_elements) is not int or not 1 <= max_elements <= 80:
        raise DesktopAutomationError("Hybrid UIA observation is limited to 1–80 controls.")
    window, context = _context(safety_gate, target=target)
    suppress_browser_tabs = str(context.get("process_name") or "").casefold() in BROWSER_PROCESSES
    records = []
    tree_complete = True
    try:
        for control_index, control in enumerate(_iter_controls(
            window, max_nodes=max_elements + 1, timeout_seconds=1.5,
            stop_check=stop_check, raise_on_limit=True,
        )):
            if control_index >= max_elements:
                tree_complete = False
                break
            _stop(stop_check)
            try:
                record = _element_record(
                    control, suppress_browser_tab_metadata=suppress_browser_tabs,
                )
                sensitive = bool(record.get("sensitive", False))
                if record["name"] or record["control_type"]:
                    records.append({
                        "name": record["name"][:160],
                        "control_type": record["control_type"][:40],
                        "automation_id": record["automation_id"][:100],
                        "enabled": record["enabled"],
                        "visible": record["visible"],
                        "sensitive": sensitive,
                        "selected": record.get("selected"),
                        "bounds": record.get("bounds"),
                    })
            except SafetyError:
                raise
            except Exception:
                continue
    except SafetyError:
        raise
    except Exception as exc:
        raise DesktopAutomationError(
            f"Hybrid UIA observation failed ({type(exc).__name__})."
        ) from None
    return {
        "window": {
            "title_sha256": context["title_sha256"],
            "process_name": context["process_name"],
            "process_id": context["process_id"],
            "process_created_at": context["process_created_at"],
            "hwnd": context["hwnd"],
        },
        "elements": records,
        "element_count": len(records),
        "tree_complete": tree_complete,
        "uia_fingerprint": _fingerprint(records),
        "source": "uia",
    }

def _window_is_foreground(window):
    try:
        import win32gui
        handle_attr = getattr(window, "handle")
        handle = int(handle_attr() if callable(handle_attr) else handle_attr)
        return handle > 0 and int(win32gui.GetForegroundWindow()) == handle
    except Exception:
        return False


def click_control_exact(name: str, safety_gate, *, window_target=None, control_type: str = "", automation_id: str = "", expected_fingerprint: str = "", stop_check=None):
    """Search the full UIA tree; prefer InvokePattern and only use click_input in foreground."""
    wanted = (name or "").strip()
    if not wanted:
        raise DesktopAutomationError("Control name cannot be empty.")
    if automation_id and (not isinstance(automation_id, str) or len(automation_id) > 100):
        raise DesktopAutomationError("Automation ID is invalid or too long.")
    _stop(stop_check)
    if window_target:
        focus_target_window(window_target, safety_gate, stop_check=stop_check)
    window, context = _context(safety_gate, target=window_target)
    before = _observe_window(window, context, stop_check=stop_check)
    if expected_fingerprint and before["fingerprint"] != expected_fingerprint:
        raise DesktopAutomationError("The UIA fingerprint changed immediately before clicking.")
    matches = []
    try:
        for control in _iter_controls(window, max_nodes=5000, timeout_seconds=3.0, stop_check=stop_check):
            _stop(stop_check)
            try:
                record = _element_record(control)
            except Exception:
                continue
            if (record["name"].casefold() == wanted.casefold()
                and record["control_type"] in CLICKABLE_CONTROL_TYPES
                and (not control_type or record["control_type"].casefold() == control_type.casefold())
                and (not automation_id or record["automation_id"] == automation_id)
                and record["enabled"] and record["visible"]):
                matches.append(control)
    except Exception as exc:
        raise DesktopAutomationError(f"UI Automation search failed ({type(exc).__name__}).") from exc
    if not matches:
        raise DesktopAutomationError(f"No visible, enabled clickable control named '{wanted}' was found.")
    if len(matches) != 1:
        raise DesktopAutomationError(f"More than one clickable control is named '{wanted}'. Use a more specific control type.")
    selected = matches[0]
    selected_record = _element_record(selected)
    _stop(stop_check)

    # Best-effort visual baseline. The privacy gate runs again inside capture_screen.
    frame_before = None
    visual_before_error = None
    try:
        frame_before, _ = capture_screen(safety_gate, stop_check=stop_check)
    except Exception as exc:
        # A privacy denial is not a recoverable visual-verification miss.
        if str(getattr(exc, "code", "")).startswith("E_PRIV"):
            raise
        visual_before_error = type(exc).__name__

    invoke = getattr(selected, "invoke", None)
    invoked = False
    if callable(invoke):
        try:
            invoke()
            invoked = True
        except Exception:
            # Some wrappers expose invoke() even when the provider has no InvokePattern.
            invoked = False
    if not invoked:
        if not _window_is_foreground(window):
            raise DesktopAutomationError("UIA InvokePattern is unavailable and the target window is not foregrounded; refusing coordinate-based click.")
        try:
            selected.click_input()
        except Exception as exc:
            raise DesktopAutomationError(f"UI Automation click fallback failed ({type(exc).__name__}).") from exc
    _stop(stop_check)
    after_window, after_context = _context(safety_gate, target=window_target)
    if after_context["process_id"] != context["process_id"]:
        raise DesktopAutomationError("The active application changed after the click; post-action verification was skipped.")
    after = _observe_window(after_window, after_context, stop_check=stop_check)
    uia_changed = before["fingerprint"] != after["fingerprint"]

    visual = {"available": False, "changed": False, "reason": visual_before_error or "capture_unavailable"}
    frame_after = None
    if frame_before is not None:
        try:
            frame_after, _ = capture_screen(safety_gate, stop_check=stop_check)
            visual = {"available": True, **compare_frames(frame_before, frame_after)}
        except Exception as exc:
            visual = {"available": False, "changed": False, "reason": type(exc).__name__}
        finally:
            del frame_before
            if frame_after is not None:
                del frame_after

    verified = uia_changed or bool(visual.get("changed"))
    return {
        "control_name": wanted,
        "control_type": selected_record["control_type"],
        "before_fingerprint": before["fingerprint"],
        "after_fingerprint": after["fingerprint"],
        "uia_changed": uia_changed,
        "visual_verification": visual,
        "verified": verified,
        "verification": (
            "The UIA tree or screen pixels changed after the click."
            if verified else
            "No UIA or visual change was detected; the click may still have taken effect."
        ),
    }



def set_edit_text_exact(name: str, text: str, safety_gate, *, window_target=None,
                        automation_id: str = "", expected_fingerprint: str = "",
                        expected_title_sha256: str = "", expected_process_name: str = "",
                        expected_process_id: int | None = None, stop_check=None):
    """Set text in one exact, non-password UIA Edit control; never sends keystrokes."""
    wanted = (name or "").strip()
    if not wanted or len(wanted) > 160:
        raise DesktopAutomationError("Edit control name must contain 1–160 characters.")
    if not isinstance(text, str) or not text or len(text) > 2000:
        raise DesktopAutomationError("Text input must contain 1–2000 characters.")
    if any(ord(char) < 32 and char not in "\n\t" for char in text):
        raise DesktopAutomationError("Text input contains unsupported control characters.")
    if automation_id and (not isinstance(automation_id, str) or len(automation_id) > 100):
        raise DesktopAutomationError("Automation ID is invalid or too long.")

    _stop(stop_check)
    if window_target:
        focus_target_window(window_target, safety_gate, stop_check=stop_check)
    window, context = _context(safety_gate, target=window_target)
    if expected_process_id is not None and context.get("process_id") != expected_process_id:
        raise DesktopAutomationError("The target process changed after inspection; no value was written.")
    if expected_process_name and str(context.get("process_name") or "").casefold() != expected_process_name.casefold():
        raise DesktopAutomationError("The target application changed after inspection; no value was written.")
    title_digest = str(context.get("title_sha256") or hashlib.sha256(
        str(context.get("title") or "").casefold().encode("utf-8")
    ).hexdigest())
    if expected_title_sha256 and title_digest != expected_title_sha256:
        raise DesktopAutomationError("The target window changed after inspection; no value was written.")
    _assert_no_password_fields(window, stop_check=stop_check)
    if not _window_is_foreground(window):
        raise DesktopAutomationError("The selected application is not foregrounded; refusing text entry.")

    matches = []
    records = []
    try:
        for control in _iter_controls(
            window, max_nodes=80, timeout_seconds=1.5,
            stop_check=stop_check, raise_on_limit=False,
        ):
            _stop(stop_check)
            try:
                info = control.element_info
                record = _element_record(control)
            except SafetyError:
                raise
            except Exception:
                continue
            if record.get("sensitive") and record.get("control_type", "").casefold() == "edit":
                raise DesktopAutomationError("Password fields are never eligible for automated text entry.")
            if record["name"] or record["control_type"]:
                records.append(record)
            if (
                record["name"].casefold() != wanted.casefold()
                or record["control_type"].casefold() != "edit"
                or not record["enabled"] or not record["visible"]
                or (automation_id and record["automation_id"] != automation_id)
            ):
                continue
            if _is_password_edit_control(control, info):
                raise DesktopAutomationError("Password fields are never eligible for automated text entry.")
            matches.append(control)
        if expected_fingerprint and _fingerprint(records) != expected_fingerprint:
            raise DesktopAutomationError("The UIA fingerprint changed immediately before text entry; no value was written.")
    except DesktopAutomationError:
        raise
    except Exception as exc:
        raise DesktopAutomationError(
            f"UI Automation could not identify the requested edit control ({type(exc).__name__})."
        ) from exc

    if not matches:
        raise DesktopAutomationError("No unique visible, enabled UIA Edit control matched the inspection snapshot.")
    if len(matches) != 1:
        raise DesktopAutomationError("More than one UIA Edit control matched; add its exact AutomationId and inspect again.")
    selected = matches[0]
    setter = getattr(selected, "set_edit_text", None)
    getter = getattr(selected, "get_value", None)
    if not callable(setter) or not callable(getter):
        raise DesktopAutomationError("The selected control does not expose safe UIA set_edit_text/get_value methods.")

    _stop(stop_check)
    if not _window_is_foreground(window):
        raise DesktopAutomationError("Foreground window changed before text entry; no value was written.")
    _assert_foreground_window(context.get("hwnd"))
    try:
        setter(text)
    except Exception as exc:
        raise DesktopAutomationError(f"UIA text entry failed ({type(exc).__name__}).") from exc
    _stop(stop_check)
    try:
        verified_value = getter()
    except Exception as exc:
        raise DesktopAutomationError(
            f"UIA could not verify the text entry ({type(exc).__name__}); outcome may be unknown."
        ) from exc
    if verified_value != text:
        raise DesktopAutomationError("UIA text entry was dispatched but exact value verification failed.")
    # Capture the verification time inside the trusted adapter, immediately
    # after the in-memory exact comparison, rather than after returning to host code.
    readback_observed_monotonic = time.monotonic()
    return {
        "verified": True,
        "readback_observed_monotonic": readback_observed_monotonic,
        "control_name": wanted,
        "control_type": "Edit",
        "summary": "The exact UIA Edit value was read back and matched in memory.",
    }


def _monitor_for_window(hwnd):
    """Resolve HWND monitor identity to DXcam's exact (device_idx, output_idx) pair."""
    import win32api
    import win32con
    import dxcam
    monitor = win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST)
    info = win32api.GetMonitorInfo(monitor)
    monitor_device = str(info.get("Device", "")).casefold()
    if not monitor_device:
        raise DesktopAutomationError("Windows did not provide a monitor device name for the target window.")
    # DXcam output indices are local to each DXGI adapter. Match the monitor
    # device identity instead of assuming GDI enumeration order equals DXGI order.
    factory = getattr(dxcam, "__factory", None)
    outputs_by_device = getattr(factory, "outputs", None)
    if outputs_by_device is None:
        raise DesktopAutomationError("This DXcam version does not expose output identity mapping; refusing an uncertain monitor capture.")
    for device_idx, outputs in enumerate(outputs_by_device):
        for output_idx, output in enumerate(outputs):
            name = getattr(output, "devicename", None) or getattr(output, "device_name", None)
            if str(name or "").casefold() == monitor_device:
                left, top, right, bottom = info["Monitor"]
                return device_idx, output_idx, (int(left), int(top), int(right), int(bottom))
    raise DesktopAutomationError(f"Could not map Windows monitor {info.get('Device')} to a DXcam output.")


def _get_camera(device_idx, output_idx):
    key = (int(device_idx), int(output_idx))
    with _CAMERA_LOCK:
        camera = _CAMERA_CACHE.get(key)
        if camera is None:
            import dxcam
            camera = dxcam.create(device_idx=key[0], output_idx=key[1], output_color="BGR")
            if camera is None:
                raise DesktopAutomationError("dxcam could not initialize the selected monitor.")
            _CAMERA_CACHE[key] = camera
        return camera


def release_cameras():
    """Release all cached DXcam instances; safe to call more than once."""
    with _CAMERA_LOCK:
        cameras = list(_CAMERA_CACHE.values())
        _CAMERA_CACHE.clear()
    for camera in cameras:
        try:
            camera.release()
        except Exception:
            pass


def _crop_to_window(frame, window_bounds, monitor_bounds):
    """Crop physical desktop coordinates to the target window, clamped to monitor/frame."""
    import numpy as np
    ml, mt, mr, mb = monitor_bounds
    wl, wt, wr, wb = window_bounds
    left = max(0, min(int(max(ml, wl) - ml), frame.shape[1]))
    top = max(0, min(int(max(mt, wt) - mt), frame.shape[0]))
    right = max(left, min(int(min(mr, wr) - ml), frame.shape[1]))
    bottom = max(top, min(int(min(mb, wb) - mt), frame.shape[0]))
    if right <= left or bottom <= top:
        raise DesktopAutomationError("Target window does not intersect the captured monitor frame.")
    # Always return an independent crop so the temporary full-monitor copy
    # can be overwritten before the crop leaves this function.
    return np.array(frame[top:bottom, left:right], copy=True, order="C")


def _wipe_capture_buffer(frame) -> bool:
    """Overwrite one temporary app-owned capture buffer when it is mutable."""
    if frame is None:
        return True
    try:
        frame.fill(0)
        return True
    except Exception:
        return False


def capture_screen(safety_gate, *, target=None, stop_check=None, activate_target: bool = True):
    """Capture a selected window; scoped read-only callers may require it already foreground."""
    if type(activate_target) is not bool:
        raise DesktopAutomationError("activate_target must be a boolean.")
    _stop(stop_check)
    frame = None
    cropped = None
    # Resolve and privacy-check the target before changing foreground focus.
    # Password inspection also happens before activation so sensitive windows
    # are never focused merely to be rejected.
    window, context = _context(safety_gate, target=target)
    _stop(stop_check)
    if str(context.get("process_name") or "").casefold() in BROWSER_PROCESSES:
        # A whole-window screenshot necessarily includes browser chrome and
        # potentially private tab titles, URL paths, query tokens and fragments.
        # Until a trusted viewport-only source-crop backend exists, do not
        # acquire any pixels from browser windows.
        raise DesktopAutomationError(
            "Browser screenshot capture is disabled because URL and tab metadata cannot be safely redacted at source."
        )
    _assert_no_password_fields(window, stop_check=stop_check)

    if target and activate_target:
        focus_target_window(
            target, safety_gate, stop_check=stop_check,
            _prevalidated=(window, context),
        )

    try:
        import win32gui
        import win32api
        import win32con
        hwnd = int(context.get("hwnd") or _window_handle(window))
        # DXcam captures the monitor, then Skyfall crops to the target window.
        # A different foreground HWND could cover the target and contaminate
        # the crop, so keep the exact-HWND check fail-closed.
        if target:
            _assert_foreground_window(hwnd)
        device_idx, output_idx, monitor_bounds = _monitor_for_window(hwnd)
        window_bounds = win32gui.GetWindowRect(hwnd)
        camera = _get_camera(device_idx, output_idx)

        # DXcam one-shot grab(new_frame_only=True) can legitimately return
        # None when Windows has not produced a new desktop-duplication frame.
        # Start a short-lived capture loop for this request instead: its first
        # buffered frame is acquired after the target has passed foreground
        # verification. Always stop/join the loop before returning.
        frame = None
        with _CAMERA_LOCK:
            if camera.is_capturing:
                raise DesktopAutomationError(
                    "DXcam camera is already capturing; refusing an overlapping capture request."
                )
            try:
                _stop(stop_check)
                if target:
                    _assert_foreground_window(hwnd)
                camera.start(target_fps=60, video_mode=False)
                frame = camera.get_latest_frame(copy=True)
            finally:
                if camera.is_capturing:
                    camera.stop()
        if frame is None:
            raise DesktopAutomationError(
                "DXcam capture loop did not produce a frame. "
                "Refusing to use a cached frame; ensure the display is active and retry."
            )
        if target:
            _assert_foreground_window(hwnd)
        cropped = _crop_to_window(frame, window_bounds, monitor_bounds)
        if not _wipe_capture_buffer(frame):
            _wipe_capture_buffer(cropped)
            cropped = None
            raise DesktopAutomationError(
                "Temporary full-monitor frame could not be cleared safely."
            )
        frame = None
        height, width = cropped.shape[:2]
        frame_origin = (max(monitor_bounds[0], window_bounds[0]),
                        max(monitor_bounds[1], window_bounds[1]))
        virtual_left = int(win32api.GetSystemMetrics(win32con.SM_XVIRTUALSCREEN))
        virtual_top = int(win32api.GetSystemMetrics(win32con.SM_YVIRTUALSCREEN))
        virtual_width = int(win32api.GetSystemMetrics(win32con.SM_CXVIRTUALSCREEN))
        virtual_height = int(win32api.GetSystemMetrics(win32con.SM_CYVIRTUALSCREEN))
        if virtual_width <= 0 or virtual_height <= 0:
            raise DesktopAutomationError("Windows did not provide valid virtual desktop bounds.")
        return cropped, {"window": context, "width": int(width), "height": int(height),
                         "stored": False, "monitor_device_idx": device_idx,
                         "monitor_output_idx": output_idx, "cropped": True,
                         "frame_origin": [int(frame_origin[0]), int(frame_origin[1])],
                         "window_bounds": [int(value) for value in window_bounds],
                         "virtual_screen_bounds": [
                             virtual_left, virtual_top,
                             virtual_left + virtual_width, virtual_top + virtual_height,
                         ],
                         "dpi_scale": [1.0, 1.0]}
    except DesktopAutomationError:
        if frame is not None:
            _wipe_capture_buffer(frame)
        if cropped is not None:
            _wipe_capture_buffer(cropped)
        raise
    except Exception as exc:
        if frame is not None:
            _wipe_capture_buffer(frame)
        if cropped is not None:
            _wipe_capture_buffer(cropped)
        raise DesktopAutomationError(f"Screen capture failed ({type(exc).__name__}).") from None


def compare_frames(previous, current, *, pixel_threshold: int = 24):
    """Compare two in-memory BGR frames and report the changed-pixel ratio."""
    try:
        import cv2
        import numpy as np
    except Exception as exc:
        raise DesktopAutomationError("OpenCV and NumPy are required for frame comparison.") from exc
    if previous is None or current is None:
        raise DesktopAutomationError("Both frames are required for comparison.")
    if previous.shape != current.shape:
        return {"changed": True, "changed_ratio": 1.0, "mean_difference": None, "same_dimensions": False}
    if previous.size == 0:
        raise DesktopAutomationError("Frames must not be empty.")
    difference = cv2.absdiff(previous, current)
    gray = cv2.cvtColor(difference, cv2.COLOR_BGR2GRAY)
    ratio = float(np.count_nonzero(gray > max(0, int(pixel_threshold))) / gray.size)
    mean = float(np.mean(gray))
    return {"changed": ratio > 0.001, "changed_ratio": round(ratio, 6),
            "mean_difference": round(mean, 4), "same_dimensions": True}

# Generic top-level window discovery and target resolution. No application-specific
# automation code is required: matching is based on process name, title, or PID.
_APP_ALIASES = {
    "google chrome": "chrome.exe",
    "chrome": "chrome.exe",
    "microsoft edge": "msedge.exe",
    "edge": "msedge.exe",
    "vs code": "code.exe",
    "visual studio code": "code.exe",
    "notepad": "notepad.exe",
    "file explorer": "explorer.exe",
    "explorer": "explorer.exe",
}


def _enumerate_windows():
    """Return visible top-level windows as (hwnd, wrapper, title, process, pid)."""
    _require_windows()
    try:
        import psutil
        import win32gui
        import win32process
        from pywinauto import Desktop
        desktop = Desktop(backend="uia")
        handles = []

        def collect(hwnd, _extra):
            try:
                if win32gui.IsWindowVisible(hwnd):
                    title = (win32gui.GetWindowText(hwnd) or "").strip()
                    if title:
                        handles.append((int(hwnd), title))
            except Exception:
                pass
            return True

        win32gui.EnumWindows(collect, None)
        results = []
        seen = set()
        for hwnd, title in handles:
            if hwnd in seen:
                continue
            seen.add(hwnd)
            try:
                pid = int(win32process.GetWindowThreadProcessId(hwnd)[1])
                process = psutil.Process(pid).name()
                wrapper = desktop.window(handle=hwnd).wrapper_object()
                if pid > 0 and process and wrapper is not None:
                    results.append((hwnd, wrapper, title, process, pid))
            except Exception:
                continue
        return results
    except Exception as exc:
        raise DesktopAutomationError(
            f"Windows could not enumerate desktop windows ({type(exc).__name__})."
        ) from exc


def _safe_window_title(title: str, process_name: str) -> str:
    """Avoid emitting browser tab titles outside the local privacy-gate boundary."""
    if _looks_like_browser_process(process_name):
        return "Browser window"
    return str(title or "")[:160]


def _resolve_window_target(query: str):
    wanted = (query or "").strip()
    if not wanted:
        raise DesktopAutomationError("Application target cannot be empty.")
    windows = _enumerate_windows()
    if wanted.casefold().startswith("hwnd:") and wanted[5:].isdigit():
        matches = [item for item in windows if item[0] == int(wanted[5:])]
    elif wanted.casefold().startswith("pid:") and wanted[4:].isdigit():
        matches = [item for item in windows if item[4] == int(wanted[4:])]
    else:
        alias = _APP_ALIASES.get(wanted.casefold())
        process_query = (alias or wanted).casefold()
        expected_exe = process_query if process_query.endswith(".exe") else process_query + ".exe"
        # Prefer a real process match. Fall back to title text only when no process
        # matches, so a browser tab titled "notepad" cannot shadow the Notepad app.
        matches = [item for item in windows if item[3].casefold() in {process_query, expected_exe}]
        if not matches:
            matches = [item for item in windows if wanted.casefold() in item[2].casefold()]
    if not matches:
        raise DesktopAutomationError(
            "No visible application window matched the requested target. Try 'list windows' to see available targets."
        )
    if len(matches) > 1:
        choices = "; ".join(
            f"{_safe_window_title(item[2], item[3])} ({item[3]}, PID {item[4]}, HWND {item[0]})"
            for item in matches[:8]
        )
        raise DesktopAutomationError(
            f"Application target is ambiguous. Matches: {choices}. "
            "Use hwnd:<number> from list windows to select one exact window."
        )
    return matches[0][1], matches[0][2], matches[0][3], matches[0][4], matches[0][0]


def describe_target(query: str) -> str:
    """Human-readable 'window "<title>" (<process>)' for a confirmation prompt; '' if unresolved."""
    try:
        _window, title, process, _pid, _hwnd = _resolve_window_target(query)
    except Exception:
        return ""
    return f'window "{_safe_window_title(title, process)}" ({process})'


def list_windows(safety_gate, *, stop_check=None):
    """List privacy-eligible windows and aggregate why other windows were skipped.

    Blocked window titles, process names, URLs, and handles are deliberately not
    returned in the skip summary so the diagnostic cannot disclose private context.
    """
    _stop(stop_check)
    safe = []
    skipped = {
        "privacy_blocked": 0,
        "browser_url_unconfirmed": 0,
        "inspection_error": 0,
    }
    for hwnd, window, title, process_name, pid in _enumerate_windows():
        _stop(stop_check)
        try:
            # Reject title/process blocklist matches before reading browser UI for URL discovery.
            safety_gate.assert_capture_allowed(title, process_name, url="")
            url = _browser_url(window, process_name)
            safety_gate.assert_capture_allowed(title, process_name, url=url)
        except DesktopAutomationError as exc:
            if "Browser capture blocked" in str(exc):
                skipped["browser_url_unconfirmed"] += 1
            else:
                skipped["inspection_error"] += 1
            continue
        except Exception as exc:
            code = str(getattr(exc, "code", "") or "")
            if code.startswith("E_PRIV"):
                skipped["privacy_blocked"] += 1
            else:
                skipped["inspection_error"] += 1
            continue
        safe.append({
            "title": _safe_window_title(title, process_name),
            "process_name": process_name,
            "process_id": pid,
            "hwnd": hwnd,
        })
    skipped_count = sum(skipped.values())
    return {
        "windows": safe,
        "window_count": len(safe),
        "skipped_count": skipped_count,
        "skipped_by_reason": skipped,
    }


def _assert_foreground_window(hwnd):
    """Fail closed unless the requested HWND is the actual foreground window."""
    try:
        import win32gui
        actual = int(win32gui.GetForegroundWindow() or 0)
    except Exception as exc:
        raise DesktopAutomationError(
            f"Could not verify foreground window ({type(exc).__name__})."
        ) from exc
    if actual != int(hwnd):
        raise DesktopAutomationError(
            "The selected application is not the foreground window. "
            "Skyfall refused to capture another application's visible content. "
            "Bring the selected app to the front and retry."
        )


def focus_target_window(target: str, safety_gate, *, stop_check=None, _prevalidated=None):
    """Restore and foreground a selected app window, attaching input queues when needed."""
    _stop(stop_check)
    if _prevalidated is None:
        window, context = _context(safety_gate, target=target)
    else:
        window, context = _prevalidated
    hwnd = int(context.get("hwnd") or 0)
    if hwnd <= 0:
        raise DesktopAutomationError("The selected window handle is unavailable.")

    try:
        import win32gui
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, 9)

        # A redundant SetForegroundWindow call can itself fail on Windows 11.
        actual = int(win32gui.GetForegroundWindow() or 0)
        if actual != hwnd:
            import pywintypes
            import win32api
            import win32process

            foreground_hwnd = actual
            foreground_thread_id = (
                int(win32process.GetWindowThreadProcessId(foreground_hwnd)[0])
                if foreground_hwnd else 0
            )
            current_thread_id = int(win32api.GetCurrentThreadId())
            attached = False
            win32_focus_error = None

            try:
                if foreground_thread_id and foreground_thread_id != current_thread_id:
                    win32process.AttachThreadInput(
                        current_thread_id, foreground_thread_id, True
                    )
                    attached = True

                win32gui.BringWindowToTop(hwnd)
                win32gui.SetForegroundWindow(hwnd)
            except pywintypes.error as exc:
                # Windows may reject a foreground transition with errors such
                # as 158. The UIA wrapper is the documented fallback path.
                win32_focus_error = exc
            finally:
                if attached:
                    try:
                        win32process.AttachThreadInput(
                            current_thread_id, foreground_thread_id, False
                        )
                    except pywintypes.error as exc:
                        if win32_focus_error is None:
                            win32_focus_error = exc

            # If a Win32 API raised pywintypes.error, invoke the UIA
            # fallback before querying foreground state again. Otherwise,
            # verify the Win32 request first and only fall back if it did not
            # actually activate the requested window.
            actual = None
            if win32_focus_error is None:
                actual = int(win32gui.GetForegroundWindow() or 0)
            if win32_focus_error is not None or actual != hwnd:
                set_focus = getattr(window, "set_focus", None)
                if callable(set_focus):
                    try:
                        set_focus()
                    except Exception as exc:
                        focus_error = f"; UIA set_focus failed ({type(exc).__name__})"
                    else:
                        focus_error = ""
                    time.sleep(0.15)
                    actual = int(win32gui.GetForegroundWindow() or 0)
                else:
                    focus_error = "; UIA set_focus is unavailable"
                    actual = int(win32gui.GetForegroundWindow() or 0)

                if actual != hwnd:
                    win32_detail = (
                        f"; Win32 focus request failed ({type(win32_focus_error).__name__})"
                        if win32_focus_error is not None else ""
                    )
                    raise DesktopAutomationError(
                        f"Could not focus '{context.get('title', 'the selected application')}'"
                        f"{win32_detail}{focus_error}. Bring that window to the front and retry."
                    )

        _assert_foreground_window(hwnd)
        return {"focused": True, "window": context}
    except DesktopAutomationError:
        raise
    except Exception as exc:
        raise DesktopAutomationError(
            f"Could not focus the selected application ({type(exc).__name__}). "
            "Bring that window to the front and retry."
        ) from exc
