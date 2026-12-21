"""Regression tests for the V3 code-review findings (NVENC detection, process cleanup, Blender validator).

Windows-only behaviour is marked explicitly:
  * `windows_real`  - needs a real Windows machine (job objects / taskkill actually killing a tree)
  * POSIX tests that use `sh`/`/proc` are skipped on Windows.
The Windows branch of run_bounded is ALSO exercised everywhere with mocks, so its logic is covered in CI
on every platform; only the real kernel behaviour needs a Windows run.
"""
import ast
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

import creator_blender as blender
import creator_common as common
import creator_ffmpeg as ffmpeg
from creator_common import CreatorError
from safety import SafetyError

ROOT = Path(__file__).resolve().parent.parent
FFMPEG = shutil.which("ffmpeg")
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX shell/process model")
linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc to check process state")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg is not installed")
windows_real = pytest.mark.skipif(sys.platform != "win32", reason="real Windows process-tree test (opt-in on a Windows machine)")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYFALL_CREATOR_DIR", str(tmp_path / "creator"))
    for name in ("SKYFALL_FFMPEG", "SKYFALL_VIDEO_ENCODER", "SKYFALL_BLENDER"):
        monkeypatch.delenv(name, raising=False)
    ffmpeg._ENCODER_CACHE.clear()
    yield
    ffmpeg._ENCODER_CACHE.clear()


# =========================================================================================
# P0 - NVENC detection: `ffmpeg -encoders` prints on STDOUT
# =========================================================================================
NVENC_ROW = " V....D h264_nvenc           NVIDIA NVENC H.264 encoder (codec h264)"
X264_ROW = " V....D libx264              libx264 H.264 / AVC / MPEG-4 AVC (codec h264)"
LISTING_WITH_NVENC = f" Encoders:\n ------\n{X264_ROW}\n{NVENC_ROW}\n A....D aac                  AAC (Advanced Audio Coding)\n"
LISTING_WITHOUT_NVENC = f" Encoders:\n ------\n{X264_ROW}\n A....D aac                  AAC\n"


def write_fake_ffmpeg(tmp_path, mode):
    """A real executable that behaves like ffmpeg for `-encoders` (stdout!) and delegates encodes to real ffmpeg.

    mode: 'fail'  - lists NVENC; any NVENC encode fails like a machine without an NVIDIA GPU
          'ok'    - lists NVENC; NVENC encodes 'work' (silently done in software so the file is genuine)
          'none'  - does not list NVENC
    """
    script = tmp_path / "ffmpeg"
    script.write_text(f'''#!{sys.executable}
import os, sys
args, log, mode = sys.argv[1:], os.environ["FAKE_LOG"], os.environ["FAKE_MODE"]
if "-encoders" in args:
    print({LISTING_WITH_NVENC!r} if mode != "none" else {LISTING_WITHOUT_NVENC!r})
    sys.exit(0)
if "h264_nvenc" in args:
    open(log, "a").write("nvenc attempted\\n")
    if mode == "fail":
        sys.stderr.write("No NVENC capable devices found\\n")
        sys.exit(1)
    out, i = [], 0
    while i < len(args):
        if args[i] == "h264_nvenc":
            out.append("libx264")
        elif args[i] in ("-preset", "-cq", "-b:v"):
            i += 1
        else:
            out.append(args[i])
        i += 1
    args = out
elif "-loglevel" in args:              # a real encode (probes use -hide_banner -nostdin -i only)
    open(log, "a").write("software attempted\\n")
os.execv(os.environ["REAL_FFMPEG"], [os.environ["REAL_FFMPEG"]] + args)
''')
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


@pytest.fixture
def clip(tmp_path):
    path = tmp_path / "in.mp4"
    subprocess.run([FFMPEG, "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=25:duration=3",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-c:v", "libx264", "-c:a", "aac", "-shortest", str(path)],
                   check=True)
    return path


@pytest.fixture
def fake_ffmpeg(tmp_path, monkeypatch):
    def install(mode):
        script = write_fake_ffmpeg(tmp_path, mode)
        log = tmp_path / "attempts.log"
        monkeypatch.setenv("SKYFALL_FFMPEG", str(script))
        monkeypatch.setenv("FAKE_LOG", str(log))
        monkeypatch.setenv("FAKE_MODE", mode)
        monkeypatch.setenv("REAL_FFMPEG", FFMPEG)
        return lambda: log.read_text().splitlines() if log.exists() else []
    return install


@posix_only
def test_root_cause_old_runner_could_not_see_stdout(tmp_path, fake_ffmpeg):
    fake_ffmpeg("fail")
    wrapper = os.environ["SKYFALL_FFMPEG"]
    assert common.run_bounded([wrapper, "-encoders"], timeout=20)[1] == ""             # stderr only: empty (the bug)
    code, stdout, _stderr = common.run_bounded_output([wrapper, "-encoders"], timeout=20)
    assert code == 0 and "h264_nvenc" in stdout                                        # stdout captured (the fix)


@posix_only
def test_encoder_list_is_read_from_stdout_end_to_end(fake_ffmpeg):
    fake_ffmpeg("ok")
    assert ffmpeg.has_nvenc(os.environ["SKYFALL_FFMPEG"]) is True


def _listing(monkeypatch, text, code=0):
    calls = []

    def fake(args, **_kw):
        calls.append(args)
        return code, text, ""

    monkeypatch.setattr(ffmpeg, "run_bounded_output", fake)
    return calls


def test_nvenc_is_selected_first_when_ffmpeg_reports_it(monkeypatch):
    _listing(monkeypatch, LISTING_WITH_NVENC)
    attempts = ffmpeg._video_attempts("ffmpeg", 20, 23)
    assert [name for name, _ in attempts] == ["h264_nvenc", "libx264"]       # software stays as the fallback
    assert attempts[0][1][:2] == ["-c:v", "h264_nvenc"]


def test_libx264_only_when_nvenc_is_not_available(monkeypatch):
    _listing(monkeypatch, LISTING_WITHOUT_NVENC)
    assert [name for name, _ in ffmpeg._video_attempts("ffmpeg", 20, 23)] == ["libx264"]


@pytest.mark.parametrize("text", [
    "",                                                                                  # ffmpeg printed nothing useful
    " V....D hevc_nvenc            NVIDIA NVENC hevc encoder\n",                          # other NVENC codecs do not count
    " V....D libx264               uses h264_nvenc-like settings (mentioned in a description)\n",
    " V..... h264_cuvid            a decoder-style name that merely contains the word\n_h264_nvenc",
    " A....D h264_nvenc            not a video row\n",
])
def test_nvenc_is_not_guessed_from_loose_text(monkeypatch, text):
    _listing(monkeypatch, text)
    assert ffmpeg.has_nvenc("ffmpeg") is False


def test_a_failed_listing_is_not_cached(monkeypatch):
    _listing(monkeypatch, "", code=1)
    assert ffmpeg.has_nvenc("ffmpeg") is False
    _listing(monkeypatch, LISTING_WITH_NVENC)
    assert ffmpeg.has_nvenc("ffmpeg") is True                                            # recovered on the next attempt


def test_successful_listing_is_cached_per_binary(monkeypatch):
    calls = _listing(monkeypatch, LISTING_WITH_NVENC)
    ffmpeg.has_nvenc("ffmpeg")
    ffmpeg.has_nvenc("ffmpeg")
    ffmpeg.has_nvenc("other-ffmpeg")
    assert len(calls) == 2


def test_environment_override_still_wins(monkeypatch):
    _listing(monkeypatch, LISTING_WITH_NVENC)
    monkeypatch.setenv("SKYFALL_VIDEO_ENCODER", "libx264")
    assert [n for n, _ in ffmpeg._video_attempts("ffmpeg", 20, 23)] == ["libx264"]
    _listing(monkeypatch, LISTING_WITHOUT_NVENC)
    monkeypatch.setenv("SKYFALL_VIDEO_ENCODER", "h264_nvenc")
    assert [n for n, _ in ffmpeg._video_attempts("ffmpeg", 20, 23)] == ["h264_nvenc", "libx264"]


@posix_only
@needs_ffmpeg
def test_nvenc_is_used_when_ffmpeg_reports_it_and_it_works(clip, fake_ffmpeg):
    attempts = fake_ffmpeg("ok")
    result = ffmpeg.video_vertical(str(clip))
    assert result["verification"] == "passed" and result["details"]["encoder"] == "h264_nvenc"
    assert attempts() == ["nvenc attempted"]                                              # no software attempt was needed


@posix_only
@needs_ffmpeg
def test_selected_nvenc_that_fails_falls_back_to_software(clip, fake_ffmpeg, tmp_path):
    attempts = fake_ffmpeg("fail")
    result = ffmpeg.video_vertical(str(clip))
    assert result["verification"] == "passed" and result["details"]["encoder"] == "libx264"
    assert attempts() == ["nvenc attempted", "software attempted"]                       # NVENC tried first, then software
    outputs = list((tmp_path / "creator" / "video").glob("*.mp4"))
    assert len(outputs) == 1 and outputs[0].stat().st_size > 0                           # no leftover partial file


@posix_only
@needs_ffmpeg
def test_no_nvenc_reported_goes_straight_to_software(clip, fake_ffmpeg):
    attempts = fake_ffmpeg("none")
    result = ffmpeg.video_compress(str(clip))
    assert result["verification"] == "passed" and result["details"]["encoder"] == "libx264"
    assert attempts() == ["software attempted"]


@posix_only
@needs_ffmpeg
def test_every_other_operation_still_works_through_the_wrapper(clip, fake_ffmpeg):
    fake_ffmpeg("fail")
    assert ffmpeg.video_trim(str(clip), "0", "2")["verification"] == "passed"
    assert ffmpeg.video_audio(str(clip))["verification"] == "passed"
    assert ffmpeg.video_frame(str(clip), "1")["verification"] == "passed"


# =========================================================================================
# run_bounded_output
# =========================================================================================
def test_stdout_and_stderr_are_captured_separately_with_the_exit_code():
    code, out, err = common.run_bounded_output(
        [sys.executable, "-c", "import sys; print('to-out'); print('to-err', file=sys.stderr); sys.exit(4)"], timeout=20)
    assert (code, out.strip(), err.strip()) == (4, "to-out", "to-err")


def test_large_output_does_not_deadlock_and_is_bounded():
    code, out, err = common.run_bounded_output(
        [sys.executable, "-c", "import sys; sys.stdout.write('o'*700000); sys.stderr.write('e'*700000)"], timeout=30)
    assert code == 0 and 0 < len(out) <= 262144 + 4 and 0 < len(err) <= 262144 + 4


def test_cwd_and_env_are_honoured(tmp_path):
    env = {**os.environ, "SKYFALL_PROBE": "hello"}
    _code, out, _err = common.run_bounded_output(
        [sys.executable, "-c", "import os; print(os.getcwd()); print(os.environ.get('SKYFALL_PROBE'))"],
        timeout=20, cwd=str(tmp_path), env=env)
    assert out.split() == [str(tmp_path.resolve()), "hello"] or out.split() == [str(tmp_path), "hello"]


def test_run_bounded_keeps_its_original_contract():
    code, err = common.run_bounded([sys.executable, "-c", "import sys; print('x', file=sys.stderr); sys.exit(3)"], timeout=20)
    assert code == 3 and "x" in err


# =========================================================================================
# P1 - cancellation kills the whole process TREE
# =========================================================================================
def process_is_running(pid: int) -> bool:
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat_text.rsplit(")", 1)[1].split()[0] != "Z"          # zombies are already dead


def wait_until(predicate, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


PARENT_WITH_CHILD = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
    "open(sys.argv[1], 'w').write(str(child.pid))\n"
    "time.sleep(120)\n"
)


def start_tree_and_cancel(tmp_path, *, how, parent_code=PARENT_WITH_CHILD):
    pidfile = tmp_path / "child.pid"

    def stop():
        if pidfile.exists() and pidfile.read_text().strip():
            if how == "stop":
                raise SafetyError("E_SEC_02", "stopped")
            if how == "interrupt":
                raise KeyboardInterrupt

    kwargs = {"timeout": 0.8} if how == "timeout" else {"timeout": 60}
    expected = {"stop": SafetyError, "interrupt": KeyboardInterrupt, "timeout": CreatorError}[how]
    with pytest.raises(expected):
        common.run_bounded([sys.executable, "-c", parent_code, str(pidfile)], stop_check=stop, **kwargs)
    return int(pidfile.read_text())


@linux_only
@pytest.mark.parametrize("how", ["stop", "timeout", "interrupt"])
def test_grandchildren_die_on_stop_timeout_and_interrupt(tmp_path, how):
    child_pid = start_tree_and_cancel(tmp_path, how=how)
    assert wait_until(lambda: not process_is_running(child_pid)), f"grandchild {child_pid} survived ({how})"


@linux_only
def test_stragglers_are_cleaned_up_after_a_normal_exit(tmp_path):
    pidfile = tmp_path / "bg.pid"
    code = ("import subprocess, sys\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
            "open(sys.argv[1], 'w').write(str(child.pid))\n")           # parent exits 0 at once, child keeps running
    exit_code, _err = common.run_bounded([sys.executable, "-c", code, str(pidfile)], timeout=30)
    assert exit_code == 0
    assert wait_until(lambda: not process_is_running(int(pidfile.read_text())))


@linux_only
def test_a_process_that_ignores_sigterm_is_force_killed(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "KILL_GRACE_SECONDS", 0.5)
    stubborn = ("import signal, sys, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "open(sys.argv[1], 'w').write(str(__import__('os').getpid()))\n"
                "time.sleep(120)\n")
    pid = start_tree_and_cancel(tmp_path, how="stop", parent_code=stubborn)
    assert wait_until(lambda: not process_is_running(pid))


@windows_real
def test_real_windows_process_tree_is_terminated(tmp_path):
    psutil = pytest.importorskip("psutil")
    for how in ("stop", "timeout"):
        child_pid = start_tree_and_cancel(tmp_path, how=how)
        assert wait_until(lambda: not psutil.pid_exists(child_pid), 10), f"child survived ({how}) on Windows"
        (tmp_path / "child.pid").unlink()


class FakeJob:
    def __init__(self, log):
        self.log = log

    def terminate(self):
        self.log.append("job.terminate")

    def close(self):
        self.log.append("job.close")


class FakePopen:
    instances = []

    def __init__(self, argv, **kwargs):
        self.argv, self.kwargs, self.pid, self.returncode = argv, kwargs, 4321, None
        self.exit_immediately = kwargs.pop("_exit", False)
        FakePopen.instances.append(self)

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = 1 if self.returncode is None else self.returncode
        return self.returncode

    def kill(self):
        self.returncode = -9


@pytest.fixture
def fake_windows(monkeypatch):
    """Run the Windows branch of run_bounded on any OS with the OS-level pieces replaced by recorders."""
    events = []
    FakePopen.instances.clear()
    monkeypatch.setattr(common, "_is_windows", lambda: True)
    monkeypatch.setattr(common.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(common, "_taskkill", lambda pid: events.append(f"taskkill:{pid}"))
    monkeypatch.setattr(common._WindowsJob, "create_for", classmethod(lambda cls, pid: FakeJob(events)))
    return events


def test_windows_stop_terminates_job_and_tree_and_closes_the_job(fake_windows):
    def stop():
        raise SafetyError("E_SEC_02", "stopped")

    with pytest.raises(SafetyError):
        common.run_bounded(["ffmpeg"], timeout=30, stop_check=stop)
    assert fake_windows == ["job.terminate", "taskkill:4321", "job.close"]
    kwargs = FakePopen.instances[0].kwargs
    assert kwargs["creationflags"] == 0x08000000 | 0x00000200 and "start_new_session" not in kwargs
    assert kwargs["shell"] is False


def test_windows_timeout_also_kills_the_tree(fake_windows):
    with pytest.raises(CreatorError, match="too long"):
        common.run_bounded(["blender"], timeout=0.2)
    assert fake_windows == ["job.terminate", "taskkill:4321", "job.close"]


def test_windows_ctrl_c_also_kills_the_tree(fake_windows):
    def interrupt():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        common.run_bounded(["msedge"], timeout=30, stop_check=interrupt)
    assert fake_windows == ["job.terminate", "taskkill:4321", "job.close"]


def test_windows_falls_back_to_taskkill_when_no_job_object_is_available(fake_windows, monkeypatch):
    monkeypatch.setattr(common._WindowsJob, "create_for", classmethod(lambda cls, pid: None))
    with pytest.raises(CreatorError):
        common.run_bounded(["ffmpeg"], timeout=0.2)
    assert fake_windows == ["taskkill:4321"]


def test_windows_normal_exit_closes_the_job_so_stragglers_die(fake_windows, monkeypatch):
    class Finished(FakePopen):
        def __init__(self, argv, **kwargs):
            super().__init__(argv, **kwargs)
            self.returncode = 0

    monkeypatch.setattr(common.subprocess, "Popen", Finished)
    assert common.run_bounded(["ffmpeg"], timeout=5)[0] == 0
    assert fake_windows == ["job.close"]                                                   # no taskkill on success


def test_taskkill_command_and_failure_handling(monkeypatch):
    seen = []
    monkeypatch.setattr(common.subprocess, "run", lambda args, **kw: seen.append((args, kw)))
    common._taskkill(123)
    assert seen[0][0] == ["taskkill", "/PID", "123", "/T", "/F"] and seen[0][1]["timeout"] == 10

    def boom(*_a, **_k):
        raise subprocess.TimeoutExpired("taskkill", 10)

    monkeypatch.setattr(common.subprocess, "run", boom)
    common._taskkill(123)                                                                  # must not raise
    monkeypatch.setattr(common.subprocess, "run", lambda *_a, **_k: (_ for _ in ()).throw(FileNotFoundError()))
    common._taskkill(123)


def test_job_object_creation_degrades_to_none_off_windows():
    if sys.platform != "win32":
        assert common._WindowsJob.create_for(os.getpid()) is None


# =========================================================================================
# P1 - Blender validator: strict allow-list, no aliasing, no extra file/process APIs
# =========================================================================================
SHIPPED = (ROOT / "blender_scripts" / "build_character.py").read_text(encoding="utf-8")

BYPASS_ATTEMPTS = {
    "aliased import": "import bpy as b\nb.ops.wm.open_mainfile(filepath='x')\n",
    "from-import of ops": "from bpy import ops\nops.wm.open_mainfile(filepath='x')\n",
    "from bpy.app": "from bpy.app import binary_path\n",
    "alias of bpy.ops": "import bpy\nops = bpy.ops\nops.wm.open_mainfile(filepath='x')\n",
    "alias of an operator group": "import bpy\nw = bpy.ops.wm\nw.open_mainfile(filepath='x')\n",
    "bare bpy value": "import bpy\nx = bpy\n",
    "sys.modules reaches os": "import sys\nsys.modules['os'].system('calc')\n",
    "sys.path": "import sys\nsys.path.append('C:/evil')\n",
    "sys.exit": "import sys\nsys.exit(0)\n",
    "json file load": "import json\njson.load(1)\n",
    "math.sys": "import math\nmath.__loader__\n",
    "images.load reads files": "import bpy\nbpy.data.images.load('C:/Users/x/secret.png')\n",
    "libraries.load": "import bpy\nbpy.data.libraries.load('C:/x.blend')\n",
    "texts.load": "import bpy\nbpy.data.texts.load('C:/x.py')\n",
    "bpy.data.filepath": "import bpy\nx = bpy.data.filepath\n",
    "preferences": "import bpy\nbpy.context.preferences.filepaths\n",
    "window manager": "import bpy\nbpy.context.window_manager\n",
    "other operator": "import bpy\nbpy.ops.wm.open_mainfile(filepath='x')\n",
    "script operator": "import bpy\nbpy.ops.script.python_file_run()\n",
    "operator write elsewhere": "import bpy\nP = {}\nbpy.ops.wm.save_as_mainfile(filepath='C:/Windows/evil.blend')\n",
    "render path literal": "import bpy\nbpy.context.scene.render.filepath = 'C:/x.png'\n",
    "shader script node": "import bpy\nm = bpy.data.materials.new('m')\nm.node_tree.nodes.new('ShaderNodeScript')\n",
    "constraint other than track": "import bpy\no = bpy.data.objects.new('o', None)\no.constraints.new('PYTHON')\n",
    "builtin type()": "x = type(1)\n",
    "builtin open": "x = open('f')\n",
    "builtin exec": "exec('1')\n",
    "builtin getattr": "getattr(1, 'real')\n",
    "builtin __import__": "__import__('os')\n",
    "dunder attribute": "x = ().__class__\n",
    "lambda": "f = lambda: 1\n",
    "class": "class A:\n    pass\n",
    "with statement": "with open('x') as f:\n    pass\n",
    "while loop": "while True:\n    pass\n",
    "global": "def f():\n    global x\n    x = 1\n",
    "starred call": "x = max(*[1, 2])\n",
    "kwargs call": "x = max(**{})\n",
    "call of a call": "def f():\n    return f\nf()()\n",
    "f-string": "x = f'{1}'\n",
    "assign to module name": "import json\njson = 1\n",
    "huge script": "x = 1\n" * 20000,
    "syntax error": "def broken(:\n",
}


@pytest.mark.parametrize("label", sorted(BYPASS_ATTEMPTS))
def test_validator_blocks(label):
    with pytest.raises(CreatorError):
        blender.validate_script(BYPASS_ATTEMPTS[label])


def test_shipped_script_passes():
    blender.validate_script(SHIPPED)


def test_allow_lists_have_no_slack():
    """Exactly the surface the shipped script uses; a new API or construct needs a deliberate, reviewed change."""
    tree = ast.parse(SHIPPED)
    assert {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} == set(blender.ALLOWED_ATTRIBUTES)
    assert {type(n).__name__ for n in ast.walk(tree)} == set(blender.ALLOWED_NODE_TYPES)
    assert {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} == set(blender.ALLOWED_MODULES)


@pytest.mark.parametrize("old, new", [
    ('filepath=P["blend_path"]', 'filepath="C:/Windows/x.blend"'),
    ('filepath=P["glb_path"]', 'filepath=P["preview_path"]'),
    ('filepath=P["glb_path"]', 'filepath=P["template"]'),
    ('scene.render.filepath = P["preview_path"]', 'scene.render.filepath = "C:/x.png"'),
    ('scene.render.filepath = P["preview_path"]', 'scene.render.filepath = P["blend_path"]'),
])
def test_file_destinations_must_come_from_the_sanitised_parameters(old, new):
    assert old in SHIPPED
    with pytest.raises(CreatorError, match="sanitised"):
        blender.validate_script(SHIPPED.replace(old, new))


@pytest.mark.parametrize("injection", [
    "import os\n", "import subprocess\n", "bpy.data.images.load('x')\n", "x = sys.modules\n", "bpy.ops.wm.quit_blender()\n",
    "scene.render.engine = open('x').read()\n", "bpy.data.materials.new('a').node_tree.nodes.new('ShaderNodeScript')\n",
])
def test_adding_anything_to_the_shipped_script_is_refused(injection):
    marker = "bpy.ops.render.render(write_still=True)"
    assert marker in SHIPPED
    with pytest.raises(CreatorError):
        blender.validate_script(SHIPPED.replace(marker, injection + marker))


def test_blender_runs_with_a_clean_environment_and_the_output_folder_as_cwd(monkeypatch, tmp_path):
    monkeypatch.setenv("PYTHONPATH", "C:/evil")
    monkeypatch.setenv("PYTHONSTARTUP", "C:/evil/start.py")
    monkeypatch.setenv("blender_user_scripts", "C:/evil")          # case-insensitive on Windows
    monkeypatch.setenv("BLENDER_SYSTEM_SCRIPTS", "C:/evil")
    monkeypatch.setenv("SKYFALL_HARMLESS", "keep-me")
    monkeypatch.setattr(blender, "find_blender", lambda: "blender.exe")
    seen = {}

    def fake_run(args, **kwargs):
        seen.update(kwargs)
        return 1, "boom"

    monkeypatch.setattr(blender, "run_bounded", fake_run)
    with pytest.raises(CreatorError):
        blender.build_character({"template": "robot"})
    env = seen["env"]
    assert not [k for k in env if k.upper().startswith(("PYTHON", "BLENDER_USER", "BLENDER_SYSTEM"))]
    assert env.get("SKYFALL_HARMLESS") == "keep-me" and "PATH" in {k.upper() for k in env}
    assert Path(seen["cwd"]).parent == tmp_path / "creator" / "blender"


# =========================================================================================
# Documentation must not overclaim
# =========================================================================================
def test_readme_does_not_overclaim_validator_or_voice_nlu():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    flat = " ".join(readme.split())
    assert "not a sandbox" in flat.casefold()
    assert "not a general natural-language" in flat.casefold() or "not general natural-language" in flat.casefold()
    assert "V3.1" in readme
    assert "statically validated (allow-listed imports and operators) before every run" not in flat
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "NVENC" in changelog and "process tree" in changelog.casefold()
