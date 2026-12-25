from datetime import datetime, timedelta, timezone
import hashlib, time
from orchestrator.action_contract import DesktopObservation, EvidenceSource, ObservedElement, WindowIdentity

def observation(obs_id="obs-1", label="Save", control_type="Button", window_title="Untitled - Notepad"):
    window = WindowIdentity(123, 456, "notepad.exe", hashlib.sha256(window_title.encode("utf-8")).hexdigest(), (0,0,1200,800))
    element = ObservedElement(label, control_type, "saveButton", True, True, (10,10,100,50))
    return DesktopObservation(obs_id, EvidenceSource.UIA, window, (element,), time.monotonic(), 10.0)
