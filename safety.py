"""Deterministic safety, privacy, blocklist, and multi-stop engine for Skyfall V2."""
from enum import Enum
import ntpath
import re
import threading
import time
from urllib.parse import urlparse


class PrivacyMode(str, Enum):
    PRIVATE = "PRIVATE"
    FREE_CLOUD_OPT_IN = "FREE_CLOUD_OPT_IN"
    PAID_BYOK = "PAID_BYOK"


class PermissionLevel(str, Enum):
    L1_AUTO = "L1_AUTO"
    L2_CONFIRM = "L2_CONFIRM"
    L3_EXPLICIT = "L3_EXPLICIT"
    L4_NEVER = "L4_NEVER"


class SafetyError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


EXECUTABLE_EXTENSIONS = frozenset({
    ".exe", ".bat", ".cmd", ".ps1", ".psm1", ".psd1",
    ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh",
    ".hta", ".reg", ".msi", ".msp", ".msix", ".scr",
    ".lnk", ".url", ".com", ".pif", ".cpl", ".msc",
    ".jar", ".py", ".pyw", ".sh", ".application", ".appref-ms",
    # Macro-enabled Office files, installers/packages, disk images, and shell-handled types.
    ".docm", ".xlsm", ".pptm", ".dotm", ".xltm", ".potm", ".xlam", ".ppam", ".xll", ".wll",
    ".chm", ".iso", ".img", ".vhd", ".vhdx", ".appx", ".appxbundle", ".msixbundle",
    ".inf", ".rdp", ".settingcontent-ms", ".library-ms", ".search-ms", ".gadget",
    ".ws", ".cab", ".diagcab", ".ps1xml", ".psc1", ".dll", ".ocx", ".sys",
})


def has_executable_extension(path_str: str) -> bool:
    """Detect risky Windows executable/script extensions, resisting trailing dots/spaces and ADS."""
    if not path_str:
        return False
    base = ntpath.basename(path_str.strip())
    # Windows ignores trailing spaces and dots when resolving filenames.
    base = base.rstrip(" .")
    # Strip NTFS alternate data stream suffixes if present (e.g., foo.bat:stream).
    if ":" in base:
        base = base.split(":", 1)[0].rstrip(" .")
    _, ext = ntpath.splitext(base)
    return ext.casefold() in EXECUTABLE_EXTENSIONS


def is_unc_or_device_path(path_str: str) -> bool:
    raw = (path_str or "").strip()
    if raw.startswith("\\\\") or raw.startswith("//"):
        return True
    lowered = raw.casefold()
    return lowered.startswith(chr(92) * 2 + "?" + chr(92)) or lowered.startswith(chr(92) * 2 + "." + chr(92))


class StopController:
    """Thread-safe cooperative stop signal with optional global hotkey and Esc double-tap."""

    def __init__(self):
        self._event = threading.Event()
        self._last_esc = 0.0
        self._esc_lock = threading.Lock()
        self._keyboard = None
        self._hotkey_handles = []
        self._esc_hook = None
        self.hotkey_error = None

    def request_stop(self):
        self._event.set()

    def is_stopped(self) -> bool:
        return self._event.is_set()

    def reset(self):
        self._event.clear()

    def check(self):
        if self._event.is_set():
            raise SafetyError("E_SEC_02", "Stop requested; action cancelled.")

    def start_global_hotkey(self, enable_esc_double_tap: bool = True) -> bool:
        self.hotkey_error = None
        try:
            import keyboard
        except Exception as exc:
            self.hotkey_error = f"{type(exc).__name__}: {exc}"
            return False

        try:
            self._keyboard = keyboard
            handle = keyboard.add_hotkey("ctrl+alt+esc", self.request_stop)
            self._hotkey_handles.append(handle)
            if enable_esc_double_tap:
                self._esc_hook = keyboard.on_press_key("esc", lambda _event: self.handle_escape_tap())
            return True
        except Exception as exc:
            self.hotkey_error = f"{type(exc).__name__}: {exc}"
            self.cleanup()
            return False

    def handle_escape_tap(self, window_seconds: float = 0.55) -> bool:
        now = time.monotonic()
        with self._esc_lock:
            if self._last_esc > 0.0 and (now - self._last_esc) <= window_seconds:
                self._last_esc = 0.0
                self.request_stop()
                return True
            self._last_esc = now
            return False

    def cleanup(self):
        if self._keyboard is None:
            return
        for handle in self._hotkey_handles:
            try:
                self._keyboard.remove_hotkey(handle)
            except Exception:
                pass
        self._hotkey_handles.clear()
        if self._esc_hook is not None:
            try:
                self._keyboard.unhook(self._esc_hook)
            except Exception:
                pass
            self._esc_hook = None
        self._keyboard = None


class SafetyGate:
    """Deterministic fail-closed permission and privacy gate."""

    L1_AUTO_ACTIONS = frozenset({
        "open_path", "search_files", "stop", "inspect_window", "list_windows", "inspect_app",
    })
    CONFIRM_ACTIONS = frozenset({
        "open_app", "open_url", "move_many_files", "modify_important_document", "install_software",
    })
    SENSITIVE_ACTIONS = frozenset({
        "send_message", "make_payment", "permanent_delete", "share_sensitive",
    })

    # Checked against BOTH raw lowercased input and separator-normalized input.
    NEVER_REGEXES = tuple(
        re.compile(pattern, flags=re.IGNORECASE)
        for pattern in (
            r"\bformat(?:\.com)?\s+[a-z]\s*:",
            r"\bformat\s+(?:drive|disk|volume)\b",
            r"\b(?:diskpart|clear\s*disk|initialize\s*disk)\b",
            r"\bwipe\s+(?:drive|disk|pc|system|partition)\b",
            r"\b(?:disable|turn\s*off|stop|remove|kill)\s+(?:windows\s+)?(?:defender|antivirus|windefend|firewall)\b",
            r"\bset\s*mp\s*preference\b.*disablerealtimemonitoring",
            r"\bset\s*mp\s*preference\b.*disable\s+real\s*time\s+monitoring",
            r"\bsc(?:\.exe)?\s+(?:stop|config|delete)\s+windefend\b",
            r"\bnet\s+stop\s+windefend\b",
            r"\breg(?:\.exe)?\s+(?:add|delete)\b.*windows\s+defender\b",
            r"\b(?:delete|remove|wipe|erase)\s+system32\b",
            r"\b(?:rd|rmdir)\b\s+.*(?:/s|/q)\s+.*(?:system32|windows|[a-z]:\\\s*$)",
            r"\bdel(?:\.exe)?\b\s+.*(?:/s|/q).*(?:system32|windows)",
            r"\bremove\s*item\b.*recurse.*(?:system32|windows)",
            r"\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+(?:/|[a-z]:)",
        )
    )

    # Clicking something whose visible label means "destroy / send / pay" needs explicit approval.
    LABEL_CLICK_ACTIONS = frozenset({
        "click_control", "click_control_in_app", "click_control_expect_text", "click_ocr_text",
    })
    RISKY_LABEL_REGEX = re.compile(
        r"\b(?:delete|remove|erase|format|uninstall|install|send|submit|pay|purchase|buy|"
        r"order|transfer|confirm payment|place order|sign out|log out|empty|reset|wipe)\b",
        re.IGNORECASE,
    )

    def __init__(self, db, privacy_mode: str = "PRIVATE"):
        self.db = db
        self.privacy_mode = PrivacyMode(privacy_mode)

    def _safe_log(self, event_code: str, severity: str, message: str, task_id=None):
        if self.db is None:
            return
        try:
            self.db.log_security_event(event_code, severity, message, task_id=task_id)
        except Exception:
            pass

    @staticmethod
    def _normalize_for_match(text: str) -> str:
        # Collapse underscores, hyphens, dots, and whitespace so disable_defender.ps1 matches.
        normalized = re.sub(r"[_\-\.\t\r\n]+", " ", text)
        return re.sub(r"\s+", " ", normalized).strip().casefold()

    @staticmethod
    def _extract_host(url_or_host: str) -> str:
        raw = (url_or_host or "").strip()
        if not raw:
            return ""
        candidate = raw if "://" in raw else f"https://{raw}"
        try:
            host = (urlparse(candidate).hostname or "").strip().casefold().rstrip(".")
        except ValueError:
            return ""
        return host

    def classify_permission(self, action_name: str, instruction: str = "", target: str = "") -> PermissionLevel:
        action_key = (action_name or "").strip().casefold()
        combined_raw = f"{action_key} {instruction or ''} {target or ''}".casefold()
        combined_norm = self._normalize_for_match(combined_raw)

        for rx in self.NEVER_REGEXES:
            if rx.search(combined_raw) or rx.search(combined_norm):
                return PermissionLevel.L4_NEVER

        if action_key in self.SENSITIVE_ACTIONS:
            return PermissionLevel.L3_EXPLICIT
        if action_key in self.LABEL_CLICK_ACTIONS and self.RISKY_LABEL_REGEX.search(target or ""):
            return PermissionLevel.L3_EXPLICIT
        if action_key == "open_path" and (
            has_executable_extension(target) or has_executable_extension(instruction)
        ):
            return PermissionLevel.L3_EXPLICIT
        if action_key in self.CONFIRM_ACTIONS:
            return PermissionLevel.L2_CONFIRM
        if action_key in self.L1_AUTO_ACTIONS:
            return PermissionLevel.L1_AUTO

        # Fail-closed default for any unknown action.
        return PermissionLevel.L2_CONFIRM

    def _assert_block_all_target_allowed(self, instruction: str, target: str, task_id=None):
        """Reject actions whose explicit target matches a BLOCK_ALL privacy rule."""
        context = f"{instruction or ''} {target or ''}".casefold()
        for entry in self.db.get_blocklist():
            if entry.get("action") != "BLOCK_ALL":
                continue
            match_type = entry.get("match_type")
            pattern = (entry.get("pattern") or "").strip().casefold()
            if not pattern:
                continue
            matched = False
            if match_type == "title_contains":
                matched = bool(re.search(rf"(?<!\w){re.escape(pattern)}(?!\w)", context))
            elif match_type == "process_name":
                matched = ntpath.basename(pattern) in context
            elif match_type == "url_domain":
                domain = pattern.lstrip(".").rstrip(".")
                matched = bool(re.search(rf"(?<![a-z0-9.-])(?:[a-z0-9-]+\.)*{re.escape(domain)}(?![a-z0-9.-])", context))
            if matched:
                self._safe_log("E_PRIV_02", "warning", "Blocked action matched a BLOCK_ALL privacy rule", task_id=task_id)
                raise SafetyError("E_PRIV_02", "Operation blocked by an all-actions privacy rule.")

    def authorize_action(
        self,
        action_name: str,
        instruction: str = "",
        confirmation: str = None,
        target: str = "",
        task_id=None,
    ) -> PermissionLevel:
        self._assert_block_all_target_allowed(instruction, target, task_id=task_id)
        level = self.classify_permission(action_name, instruction=instruction, target=target)
        if level == PermissionLevel.L4_NEVER:
            self._safe_log("E_SAFE_04", "warning", f"Hard-blocked action: {action_name}", task_id=task_id)
            raise SafetyError("E_SAFE_04", "This operation is hard-blocked.")
        if level == PermissionLevel.L3_EXPLICIT and confirmation != "APPROVE":
            self._safe_log("E_SAFE_03", "warning", f"Explicit approval required: {action_name}", task_id=task_id)
            raise SafetyError("E_SAFE_03", "Explicit approval is required.")
        if level == PermissionLevel.L2_CONFIRM and confirmation not in ("YES", "APPROVE"):
            self._safe_log("E_SAFE_02", "warning", f"Confirmation required: {action_name}", task_id=task_id)
            raise SafetyError("E_SAFE_02", "Confirmation is required.")
        return level

    def authorize_cloud(
        self,
        payload,
        payload_cropped: bool = False,
        contains_sensitive: bool = False,
        user_consented: bool = False,
        task_id=None,
    ):
        if self.privacy_mode == PrivacyMode.PRIVATE:
            self._safe_log("E_PRIV_01", "warning", "Blocked cloud call in PRIVATE mode", task_id=task_id)
            raise SafetyError("E_PRIV_01", "Cloud access is disabled in PRIVATE mode.")
        if not user_consented:
            self._safe_log("E_PRIV_01", "warning", "Blocked cloud call without user consent", task_id=task_id)
            raise SafetyError("E_PRIV_01", "Cloud use requires explicit user consent.")
        if not payload_cropped:
            self._safe_log("E_PRIV_03", "warning", "Blocked uncropped cloud payload", task_id=task_id)
            raise SafetyError("E_PRIV_03", "Only cropped/minimized payloads are permitted.")
        if self.privacy_mode == PrivacyMode.FREE_CLOUD_OPT_IN and contains_sensitive:
            self._safe_log("E_PRIV_04", "warning", "Blocked sensitive payload in free-cloud mode", task_id=task_id)
            raise SafetyError("E_PRIV_04", "Sensitive content is blocked in free-cloud mode.")
        if not isinstance(payload, (str, bytes)) or not payload.strip():
            self._safe_log("E_PRIV_05", "warning", "Blocked empty/whitespace cloud payload", task_id=task_id)
            raise SafetyError("E_PRIV_05", "Empty cloud payload.")

    def assert_capture_allowed(self, window_title: str, process_name: str = "", url: str = "", task_id=None):
        """Must be called BEFORE any screenshot is taken. Fails closed on unknown context."""
        title = (window_title or "").casefold()
        process = ntpath.basename((process_name or "").strip()).casefold()
        url_host = self._extract_host(url)

        if not title.strip() and not process and not url_host:
            self._safe_log("E_PRIV_02", "warning", "Capture denied: unknown window context", task_id=task_id)
            raise SafetyError("E_PRIV_02", "Capture blocked because active window context is unknown.")

        for entry in self.db.get_blocklist():
            match_type = entry.get("match_type")
            pattern = (entry.get("pattern") or "").strip().casefold()
            if not pattern:
                continue
            matched = False
            if match_type == "title_contains":
                # Complete words/phrases avoid matching "upi" inside "Jupiter".
                matched = bool(re.search(rf"(?<!\w){re.escape(pattern)}(?!\w)", title))
            elif match_type == "process_name":
                matched = bool(process and ntpath.basename(pattern) == process)
            elif match_type == "url_domain" and url_host:
                domain = pattern.lstrip(".").rstrip(".")
                matched = url_host == domain or url_host.endswith("." + domain)
            if matched:
                action = entry.get("action", "SKIP_CAPTURE")
                if action == "BLOCK_ALL":
                    self._safe_log("E_PRIV_02", "warning", f"All interaction blocked by privacy rule:{match_type}", task_id=task_id)
                    raise SafetyError("E_PRIV_02", "Operation blocked by an all-actions privacy rule.")
                self._safe_log("E_PRIV_02", "info", f"Capture blocked by privacy rule:{match_type}", task_id=task_id)
                raise SafetyError("E_PRIV_02", "Capture blocked by privacy blocklist.")
