# Changelog

## V3 + V2.1 (branch `v3-voice-creator`)

### Fixed (V2.1 audit)
- Audit rows for P0 input, OCR click and voice actions silently failed to save (execution layer not allowed by the database). Schema v3 adds the layers and migrates existing databases.
- `update_task` no longer erases a saved checkpoint or error code on status-only updates.
- The monthly budget cap no longer forgets earlier spend after the 14-day cleanup.
- App targeting no longer lets a browser tab titled "notepad" shadow Notepad; confirmation prompts name the window.
- Clicking controls labelled delete/send/pay/submit/install/reset etc. needs explicit approval.
- More executable and macro-capable file types need approval.
- File search includes OneDrive-redirected Desktop/Documents/Downloads.

### Added (V3)
- Hands-free voice sessions: wake word, Hindi/Hinglish commands, spoken L2/L3 confirmations (L3 needs a spoken random code), numbered voice choices, spoken stop watcher, Windows SAPI text-to-speech, transcript confidence, cached Whisper model, opt-in CUDA.
- Creator tools: FFmpeg (info, trim, audio, vertical, compress, frame), HTML pages and 1280x720 thumbnails, Blender low-poly characters (robot, hero, creature) with a statically validated script.
- Tests: hardening, voice, creator (real FFmpeg) and end-to-end agent flows.
