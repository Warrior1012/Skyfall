# V3 manual acceptance (real Windows machine)

The automated suite proves the logic with fakes (and real FFmpeg where installed). These checks prove the parts
that need real hardware. Keep passwords, OTPs, banking and private messages out of view and out of earshot.

Install once:

```powershell
python -m pip install -r requirements.txt -r requirements-voice.txt
winget install Gyan.FFmpeg          # then open a NEW terminal
# Blender: install from blender.org (or set $env:SKYFALL_BLENDER)
```

## A. Creator tools (no microphone needed)

1. `python agent.py` then `video info "C:\path\to\any.mp4"` → YES. Expect duration, size and audio info.
2. `video trim "C:\path\to\any.mp4" from 00:00:02 to 00:00:08` → YES. Expect `verification passed` and a new file under `%LOCALAPPDATA%\Skydive-Lite\creator\video`. Open it and confirm 6 seconds.
3. `video vertical ...`, `video compress ...`, `video audio ...`, `video frame ... at 00:00:03` → each creates a new file; the original is untouched.
4. Run the same trim twice: two different output files (nothing overwritten).
5. If you have an NVIDIA GPU: note the `encoder` shown (`h264_nvenc` or `libx264`). Force software with `$env:SKYFALL_VIDEO_ENCODER="libx264"`.
6. `make html landing Test Page tagline Hello and preview` → YES. Your browser opens a clean page.
7. `make thumbnail iPad mini vs Mac mini tagline Which one to buy accent #0a84ff` → YES. Open the PNG: text readable, exactly 1280x720.
8. Repeat 7 with `image "C:\path\to\cutout.png"`. The image appears on the right.
9. `make blender character robot named Bolt color blue and open` → YES. Blender should open the `.blend`; the folder also holds `Bolt.glb` and `Bolt_preview.png`. Repeat for `hero` and `creature`. **If Blender reports a Python error, copy the last lines and open an issue: the script is validated and tested against a stand-in bpy, not against every Blender version.**

### A2. Review-fix checks (real Windows)

10. NVENC: on a machine with an NVIDIA GPU run `video vertical ...`; the result should say `h264_nvenc`. Then `$env:SKYFALL_VIDEO_ENCODER="libx264"` and repeat; it should say `libx264`. (On a machine without NVIDIA the result should say `libx264`, with no error.)
11. Process-tree cleanup: start `video compress` on a long clip (or `make blender character ...`), then type/press the stop command (or Ctrl+Alt+Esc). Open Task Manager: no `ffmpeg.exe` / `blender.exe` may remain after a few seconds. Repeat with Ctrl+C in the console, and for `make thumbnail ...` check no `msedge.exe`/`chrome.exe` started by Skyfall remains (your own browser windows are unaffected).
12. Run the opt-in real-Windows test: `python -m pytest tests/test_v3_review_fixes.py -k windows_real -v` (needs `pip install psutil`). It must PASS, not skip, on Windows.

## B. Voice session

1. `python agent.py --voice` (or type `voice session`) → type YES. Skyfall should speak that voice control is on.
2. Say nothing relevant (talk to someone): nothing should happen.
3. Say "Skyfall, open Notepad". Expect "Heard: open Notepad", then a spoken "Confirm: open the app Notepad. Say yes or no". Say "yes" (or "haan"). Notepad opens.
4. Say only "Skyfall" → it says "Yes?" → say "list windows".
5. Hindi/Hinglish: "Skyfall, calculator kholo", "Skyfall, resume dhundo" (answer the numbered choice by voice: "two", "cancel").
6. Say "Skyfall make html landing Voice Test" and answer **no**. Nothing is created.
7. Mumble or stay silent at a confirmation: it must cancel, not proceed.
8. Dangerous path: create `C:\temp\x.bat`, say "Skyfall open file C:\temp\x.bat". Saying only "yes" must NOT work; it needs "approve" plus the two-digit code it reads out. Say the wrong code: cancelled.
9. Spoken stop: start `video compress` on a long clip, say "stop" (or "ruko") while it runs. Expect the job to cancel and no partial file left behind.
10. Say "Skyfall exit voice". Typing works again.

Record: microphone model, Whisper model (`SKYFALL_WHISPER_MODEL`), language, any wake-word misses, and whether your speaker output triggered false commands (if so, lower the volume or use headphones).
