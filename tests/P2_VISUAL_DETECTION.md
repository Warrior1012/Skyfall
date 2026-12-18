# P2: local visual control candidates

P2 adds a local OpenCV geometry pass to the existing screen analysis pipeline.

## What it does

- Detects plausible rectangular UI regions from edges and contours.
- Separates compact square-ish regions from wider rectangular regions as candidate classes.
- Returns desktop-coordinate bounding boxes and centers, including the captured window origin.
- Ranks candidates with a documented heuristic score.
- Processes the captured frame in memory only. No image is saved or sent to a cloud provider.
- Exposes the result through `detect visual controls`, `detect visual controls for <app>`, and the `visual` section of `analyze screen`.

## What it does not do

This is **not** a trained object detector. It cannot reliably determine that a region is a button, identify an icon's meaning, or prove that a region is interactive. Borders, cards, text boxes, and decorative shapes can be false positives. The score is a ranking heuristic, not a probability.

P2 deliberately does not click a detected region automatically. Use UIA exact-name clicking when available, or review a candidate and separately authorize a coordinate click. A detected region is never permission to act.

## Tests

Run the offline unit tests:

```powershell
python -m pytest -q tests/test_p2_visual_detection.py
```

The opt-in real desktop suite also runs the detector on the captured window frame:

```powershell
$env:SKYFALL_RUN_WINDOWS_INTEGRATION = "1"
$env:SKYFALL_TEST_APP_TARGETS = "notepad.exe"
python -m pytest -v -m windows_integration tests/windows_integration
```

See `tests/CROSS_APP_ACCEPTANCE.md` for multi-application and browser fixture setup.

### CI hardening follow-up

The staged P2 branch also carries the repaired CLI help quoting and protected Ctrl+Alt+Delete rejection from the P0 input hardening fixes. These are covered by the shared regression suite; this documentation does not change P2 detection behavior.
