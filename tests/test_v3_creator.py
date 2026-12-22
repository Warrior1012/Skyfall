"""V3 creator track: command grammar, FFmpeg (real binary), HTML/thumbnails, Blender (stub bpy)."""
import base64
import json
import os
import runpy
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

import creator
import creator_blender as blender
import creator_common as common
import creator_ffmpeg as ffmpeg
import creator_html as html_tools
from creator_commands import parse_creator_command
from creator_common import CreatorError
from safety import SafetyError


@pytest.fixture(autouse=True)
def creator_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYFALL_CREATOR_DIR", str(tmp_path / "creator"))
    for name in ("SKYFALL_FFMPEG", "SKYFALL_BLENDER", "SKYFALL_BROWSER", "SKYFALL_VIDEO_ENCODER"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path / "creator"


def png_bytes(width, height):
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + width.to_bytes(4, "big") + height.to_bytes(4, "big") + b"\x08\x06\x00\x00\x00"


# ------------------------------------------------------------------ grammar
def test_video_commands_parse():
    assert parse_creator_command('video info "C:\\a b\\c.mp4"')["args"]["path"] == "C:\\a b\\c.mp4"
    assert parse_creator_command("video extract audio clip.mp4")["action"] == "video_audio"
    assert parse_creator_command("video vertical clip.mp4")["action"] == "video_vertical"
    trim = parse_creator_command('video trim "clip.mp4" from 00:00:05 to 20')
    assert (trim["action"], trim["args"]["start"], trim["args"]["end"]) == ("video_trim", "00:00:05", "20")
    assert parse_creator_command("video frame clip.mp4 at 3")["args"]["at"] == "3"


def test_spoken_style_commands_need_no_quotes():
    thumb = parse_creator_command("make thumbnail iPad mini vs Mac mini tagline Which one to buy accent #0a84ff")
    assert thumb["args"]["title"] == "iPad mini vs Mac mini" and thumb["args"]["tagline"] == "Which one to buy"
    page = parse_creator_command("make html landing Mac and PC tagline fast and private and preview")
    assert page["args"]["title"] == "Mac and PC" and page["args"]["tagline"] == "fast and private" and page["args"]["preview"]
    bot = parse_creator_command("make blender character knight named Sir Bolt color blue and open")
    assert bot["args"] == {"target": "hero", "template": "hero", "name": "Sir Bolt", "color": "blue", "open": True}


@pytest.mark.parametrize("text", [
    "video trim clip.mp4 from 5", "video trim clip.mp4 5 20", "video delete clip.mp4", "video info",
    "video audio a.mp4 extra words", "make html unknown Title", "make html landing", "make blender character dragon",
    "make thumbnail", "make blender robot named", "make html landing T tagline", "rm -rf /", "create a virus",
])
def test_anything_else_is_rejected_not_guessed(text):
    assert parse_creator_command(text) is None


def test_router_exposes_creator_and_voice_session_commands():
    import router
    assert router.route_instruction('video info "x.mp4"')["action"] == "video_info"
    assert router.route_instruction("voice session")["action"] == "voice_session"
    assert router.route_instruction("exit voice session")["action"] == "exit_voice"
    assert router.route_instruction("open notepad")["action"] == "open_app"
    assert router.route_instruction("make coffee")["action"] == "unknown"


# ------------------------------------------------------------------ shared helpers
@pytest.mark.parametrize("text, seconds", [("90", 90), ("1:30", 90), ("00:01:30", 90), ("00:01:30.5", 90.5), ("0.5", 0.5)])
def test_parse_timestamp(text, seconds):
    assert common.parse_timestamp(text) == pytest.approx(seconds)


@pytest.mark.parametrize("text", ["", "abc", "1:75", "99:99:99", "-5", "1:2:3:4", "25:00:01"])
def test_parse_timestamp_rejects_nonsense(text):
    with pytest.raises(CreatorError):
        common.parse_timestamp(text)


def test_parse_color():
    assert common.parse_color("Blue") == "#1e88e5" and common.parse_color("#f80") == "#ff8800"
    assert common.parse_color("", "#123456") == "#123456"
    for bad in ("javascript:alert(1)", "#12", "rgb(1,2,3)", "#gggggg", "url(x)"):
        with pytest.raises(CreatorError):
            common.parse_color(bad)


def test_outputs_are_new_files_in_the_creator_folder(creator_folder):
    first = common.unique_output("video", "../../evil name", ".mp4")
    first.write_bytes(b"x")
    second = common.unique_output("video", "../../evil name", ".mp4")
    assert first != second and first.parent == creator_folder / "video"
    assert ".." not in first.name and " " not in first.name


def test_input_validation(tmp_path):
    good = tmp_path / "a.mp4"
    good.write_bytes(b"x")
    assert common.validate_input_file(str(good), {".mp4"}) == good.resolve()
    exe = tmp_path / "evil.exe"
    exe.write_bytes(b"x")
    for bad, error in [(str(tmp_path / "nope.mp4"), CreatorError), (str(tmp_path), CreatorError), (str(exe), CreatorError),
                       ("", CreatorError), ("\\\\server\\share\\a.mp4", SafetyError), ("\\\\?\\C:\\a.mp4", SafetyError)]:
        with pytest.raises(error):
            common.validate_input_file(bad, {".mp4", ".exe"})
    big = tmp_path / "big.mp4"
    big.write_bytes(b"x" * 2048)
    with pytest.raises(CreatorError, match="larger"):
        common.validate_input_file(str(big), {".mp4"}, max_bytes=1024)


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX sleep")
def test_run_bounded_honors_stop_and_timeout():
    ticks = []

    def stop():
        ticks.append(1)
        if len(ticks) > 2:
            raise SafetyError("E_SEC_02", "stopped")

    with pytest.raises(SafetyError):
        common.run_bounded(["sleep", "5"], timeout=10, stop_check=stop)
    with pytest.raises(CreatorError, match="too long"):
        common.run_bounded(["sleep", "5"], timeout=0.3)
    code, err = common.run_bounded(["sh", "-c", "echo oops >&2; exit 3"], timeout=5)
    assert code == 3 and "oops" in err


# ------------------------------------------------------------------ FFmpeg, real binary
FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg is not installed")


@pytest.fixture
def clip(tmp_path):
    path = tmp_path / "in.mp4"
    subprocess.run([FFMPEG, "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=25:duration=6",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=6", "-c:v", "libx264", "-c:a", "aac", "-shortest", str(path)],
                   check=True)
    return path


@needs_ffmpeg
def test_ffmpeg_info(clip):
    result = ffmpeg.video_info(str(clip))
    assert result["verification"] == "passed" and "1280x720" in result["result"] and "with audio" in result["result"]


@needs_ffmpeg
def test_ffmpeg_trim_is_accurate_and_never_overwrites(clip, creator_folder):
    first = ffmpeg.video_trim(str(clip), "1", "00:00:04")
    assert first["verification"] == "passed"
    assert first["details"]["actual_seconds"] == pytest.approx(3.0, abs=0.75)
    second = ffmpeg.video_trim(str(clip), "1", "4")
    assert first["details"]["output"] != second["details"]["output"]
    assert len(list((creator_folder / "video").glob("*.mp4"))) == 2


@needs_ffmpeg
def test_ffmpeg_trim_clamps_end_and_rejects_bad_ranges(clip):
    assert ffmpeg.video_trim(str(clip), "4", "99")["details"]["actual_seconds"] == pytest.approx(2.0, abs=0.75)
    for start, end in (("5", "2"), ("3", "3"), ("50", "60")):
        with pytest.raises(CreatorError):
            ffmpeg.video_trim(str(clip), start, end)


@needs_ffmpeg
def test_ffmpeg_audio_vertical_compress_frame(clip):
    audio = ffmpeg.video_audio(str(clip))
    assert audio["verification"] == "passed" and audio["details"]["output"].endswith(".m4a")
    vertical = ffmpeg.video_vertical(str(clip))
    assert vertical["verification"] == "passed" and (vertical["details"]["width"], vertical["details"]["height"]) == (1080, 1920)
    small = ffmpeg.video_compress(str(clip))
    assert small["verification"] == "passed" and small["details"]["new_bytes"] > 0
    frame = ffmpeg.video_frame(str(clip), "2.5")
    assert frame["verification"] == "passed" and (frame["details"]["width"], frame["details"]["height"]) == (1280, 720)
    with pytest.raises(CreatorError, match="after the end"):
        ffmpeg.video_frame(str(clip), "60")


@needs_ffmpeg
def test_video_without_audio_cannot_have_audio_extracted(tmp_path):
    silent = tmp_path / "silent.mp4"
    subprocess.run([FFMPEG, "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=2",
                    "-c:v", "libx264", str(silent)], check=True)
    with pytest.raises(CreatorError, match="no audio"):
        ffmpeg.video_audio(str(silent))


@needs_ffmpeg
def test_failed_hardware_encoder_falls_back_to_software(clip, monkeypatch):
    software = ("libx264", ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"])
    broken = ("h264_nvenc", ["-c:v", "this_encoder_does_not_exist"])
    monkeypatch.setattr(ffmpeg, "_video_attempts", lambda *_a: [broken, software])
    result = ffmpeg.video_vertical(str(clip))
    assert result["verification"] == "passed" and result["details"]["encoder"] == "libx264"


@needs_ffmpeg
def test_non_media_and_unreadable_files_are_refused(tmp_path):
    fake = tmp_path / "fake.mp4"
    fake.write_bytes(b"this is not a video")
    with pytest.raises(CreatorError, match="could not read"):
        ffmpeg.video_info(str(fake))
    script = tmp_path / "run.bat"
    script.write_text("echo hi")
    with pytest.raises(CreatorError, match="Unsupported"):
        ffmpeg.video_info(str(script))


def test_missing_ffmpeg_gives_install_help(monkeypatch):
    monkeypatch.setattr(common.shutil, "which", lambda _name: None)
    monkeypatch.setattr(ffmpeg, "_WINDOWS_CANDIDATES", ())
    with pytest.raises(CreatorError, match="winget install"):
        ffmpeg.find_ffmpeg()


def test_stopping_mid_encode_leaves_no_partial_file(monkeypatch, tmp_path, creator_folder):
    source = tmp_path / "in.mp4"
    source.write_bytes(b"x")
    monkeypatch.setattr(ffmpeg, "find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(ffmpeg, "probe", lambda *_a, **_k: {"duration": 10.0, "width": 10, "height": 10, "has_video": True, "has_audio": True})
    monkeypatch.setattr(ffmpeg, "_video_attempts", lambda *_a: [("libx264", [])])

    def fake_run(args, **_kw):
        out = common.Path(args[-1])
        out.write_bytes(b"partial")
        raise SafetyError("E_SEC_02", "stopped")

    monkeypatch.setattr(ffmpeg, "run_bounded", fake_run)
    with pytest.raises(SafetyError):
        ffmpeg.video_vertical(str(source))
    assert list((creator_folder / "video").glob("*.mp4")) == []


# ------------------------------------------------------------------ HTML pages and thumbnails
def test_pages_escape_user_text_and_cannot_run_scripts(creator_folder):
    for template in ("landing", "portfolio", "links"):
        result = html_tools.make_html({"template": template, "title": 'Mac <script>alert(1)</script> & "PC"',
                                       "tagline": "<img src=x onerror=alert(1)>", "accent": "blue"})
        page = open(result["details"]["output"], encoding="utf-8").read()
        assert "<script" not in page and "<img src=x" not in page and "onerror=alert" not in page.replace("&lt;img src=x onerror=alert(1)&gt;", "")
        assert "&lt;script&gt;" in page and "default-src 'none'" in page and result["verification"] == "passed"
        assert "http://" not in page and "https://" not in page


def test_pages_reject_bad_input():
    for bad in ({"template": "landing", "title": ""}, {"template": "landing", "title": "x" * 200},
                {"template": "landing", "title": "x", "accent": "expression(alert(1))"}, {"template": "evil", "title": "x"},
                {"template": "landing", "title": "x", "tagline": "y" * 500}):
        with pytest.raises(CreatorError):
            html_tools.make_html(bad)


def test_preview_opens_only_the_generated_file():
    opened = []
    result = html_tools.make_html({"template": "links", "title": "Me", "preview": True}, opener=opened.append)
    assert len(opened) == 1 and opened[0].startswith("file:///") and opened[0].endswith(".html")
    assert os.path.basename(result["details"]["output"]) in opened[0]


def test_image_embedding_checks_the_real_file_type(tmp_path):
    good = tmp_path / "pic.png"
    good.write_bytes(png_bytes(4, 4))
    assert html_tools.image_data_uri(str(good)).startswith("data:image/png;base64,")
    disguised = tmp_path / "evil.png"
    disguised.write_bytes(b"<svg onload=alert(1)>")
    with pytest.raises(CreatorError, match="not a real"):
        html_tools.image_data_uri(str(disguised))
    svg = tmp_path / "x.svg"
    svg.write_text("<svg/>")
    with pytest.raises(CreatorError, match="Unsupported"):
        html_tools.image_data_uri(str(svg))


def test_thumbnail_html_has_the_image_and_no_network(tmp_path):
    pic = tmp_path / "cut.png"
    pic.write_bytes(png_bytes(8, 8))
    page = html_tools.build_thumbnail_html("iPad mini vs Mac mini", "Which one?", "#0a84ff", html_tools.image_data_uri(str(pic)))
    assert 'class="i"' in page and "1280px" in page and "https://" not in page and "<script" not in page


def _fake_browser(monkeypatch, width=1280, height=720, exit_code=0, write=True):
    seen = {}
    monkeypatch.setattr(html_tools, "find_browser", lambda: "msedge")

    def fake_run(args, **_kw):
        seen["args"] = args
        shot = [a for a in args if a.startswith("--screenshot=")][0].split("=", 1)[1]
        if write:
            open(shot, "wb").write(png_bytes(width, height))
        return exit_code, ""

    monkeypatch.setattr(html_tools, "run_bounded", fake_run)
    return seen


def test_thumbnail_render_passes_with_exact_size_and_uses_a_throwaway_profile(monkeypatch):
    seen = _fake_browser(monkeypatch)
    result = html_tools.render_thumbnail({"title": "Mac vs PC", "tagline": "Pick one", "accent": "red"})
    assert result["verification"] == "passed" and (result["details"]["width"], result["details"]["height"]) == (1280, 720)
    args = seen["args"]
    assert "--headless=new" in args and "--window-size=1280,720" in args and "--no-sandbox" not in args
    profile = [a for a in args if a.startswith("--user-data-dir=")][0].split("=", 1)[1]
    assert not os.path.exists(profile)                 # temp profile removed
    assert args[-1].startswith("file:///")


def test_thumbnail_wrong_size_is_reported_not_hidden(monkeypatch):
    _fake_browser(monkeypatch, width=1280, height=640)
    result = html_tools.render_thumbnail({"title": "T"})
    assert result["verification"] == "failed" and "1280x640" in result["result"]


def test_thumbnail_without_browser_still_saves_the_html(monkeypatch, creator_folder):
    monkeypatch.setattr(html_tools, "find_browser", lambda: None)
    with pytest.raises(CreatorError, match="HTML is saved"):
        html_tools.render_thumbnail({"title": "T"})
    assert list((creator_folder / "html").glob("*.html"))


def test_thumbnail_browser_failure_cleans_up(monkeypatch, creator_folder):
    _fake_browser(monkeypatch, exit_code=1, write=False)
    with pytest.raises(CreatorError, match="did not produce"):
        html_tools.render_thumbnail({"title": "T"})


# ------------------------------------------------------------------ Blender
def test_shipped_blender_script_passes_the_validator():
    blender.validate_script(blender.SCRIPT_PATH.read_text(encoding="utf-8"))


@pytest.mark.parametrize("source", [
    "import os", "import subprocess", "from socket import socket", "open('x')", "exec('1')", "eval('1')",
    "__import__('os')", "import bpy\nbpy.ops.wm.open_mainfile(filepath='x')", "import bpy\nbpy.ops.script.python_file_run()",
    "import bpy\nbpy.app.binary_path", "import bpy\nbpy.utils.register_class", "x = ().__class__.__bases__",
    "getattr(1, 'real')", "def broken(:",
])
def test_validator_blocks_anything_beyond_building_geometry(source):
    with pytest.raises(CreatorError):
        blender.validate_script(source)


class _Collection:
    def __init__(self):
        self.items = []

    def link(self, obj):
        self.items.append(obj)


class _Obj:
    def __init__(self, name, data=None):
        self.name, self.data, self.scale, self.parent = name, data or SimpleNamespace(materials=[]), (1, 1, 1), None
        self.location, self.rotation_euler = (0, 0, 0), (0, 0, 0)
        self.constraints = SimpleNamespace(new=lambda _kind: SimpleNamespace())


class FakeBpy:
    """Just enough of bpy to run build_character.py and record what it asked Blender to do."""

    def __init__(self):
        self.calls, self.parts, self.materials = [], [], []
        scene = SimpleNamespace(
            collection=SimpleNamespace(objects=_Collection()), camera=None, world=None,
            render=SimpleNamespace(image_settings=SimpleNamespace()), display=SimpleNamespace(shading=SimpleNamespace()),
        )
        self.context = SimpleNamespace(scene=scene, active_object=None)
        mats = SimpleNamespace(new=self._new_material)
        self.data = SimpleNamespace(
            materials=mats, objects=SimpleNamespace(new=lambda name, data=None: _Obj(name, data)),
            cameras=SimpleNamespace(new=lambda name: SimpleNamespace()), lights=SimpleNamespace(new=lambda name, kind: SimpleNamespace()),
            worlds=SimpleNamespace(new=lambda name: SimpleNamespace()))

        def prim(kind):
            def add(**_kw):
                obj = _Obj("new")
                self.parts.append((kind, obj))
                self.context.active_object = obj
            return add

        def record(name, action=None):
            def op(**kw):
                self.calls.append(name)
                if action:
                    action(kw)
            return op

        def save(kw):
            open(kw["filepath"], "wb").write(b"BLENDER-v400")

        def gltf(kw):
            open(kw["filepath"], "wb").write(b"glTF" + bytes(40))

        def render(_kw):
            open(self.context.scene.render.filepath, "wb").write(png_bytes(800, 800))

        self.ops = SimpleNamespace(
            object=SimpleNamespace(select_all=record("select_all"), delete=record("delete")),
            mesh=SimpleNamespace(primitive_cube_add=prim("cube"), primitive_uv_sphere_add=prim("sphere"),
                                 primitive_cylinder_add=prim("cylinder"), primitive_cone_add=prim("cone")),
            wm=SimpleNamespace(save_as_mainfile=record("save", save)),
            export_scene=SimpleNamespace(gltf=record("gltf", gltf)),
            render=SimpleNamespace(render=record("render", render)))

    def _new_material(self, name):
        mat = SimpleNamespace(name=name, node_tree=SimpleNamespace(nodes=SimpleNamespace(get=lambda _n: None)))
        self.materials.append(mat)
        return mat


def run_character_script(monkeypatch, tmp_path, template, color=(0.1, 0.5, 0.9)):
    fake = FakeBpy()
    params = {"template": template, "name": "Tester", "color": list(color), "blend_path": str(tmp_path / "t.blend"),
              "glb_path": str(tmp_path / "t.glb"), "preview_path": str(tmp_path / "t.png")}
    monkeypatch.setitem(sys.modules, "bpy", fake)
    monkeypatch.setattr(sys, "argv", ["blender", "--", base64.b64encode(json.dumps(params).encode()).decode()])
    runpy.run_path(str(blender.SCRIPT_PATH), run_name="__main__")
    return fake


@pytest.mark.parametrize("template, minimum_parts", [("robot", 16), ("hero", 17), ("creature", 12)])
def test_character_script_builds_exports_and_renders(monkeypatch, tmp_path, template, minimum_parts):
    fake = run_character_script(monkeypatch, tmp_path, template)
    assert len(fake.parts) >= minimum_parts
    assert all(obj.parent is not None and obj.data.materials for _kind, obj in fake.parts)
    assert fake.calls[0:2] == ["select_all", "delete"] and fake.calls[-3:] == ["save", "gltf", "render"]
    assert (tmp_path / "t.glb").read_bytes()[:4] == b"glTF"
    assert common.png_dimensions(tmp_path / "t.png") == (800, 800)
    assert fake.context.scene.render.engine == "BLENDER_WORKBENCH" and fake.context.scene.camera is not None


def test_character_script_uses_the_requested_colour(monkeypatch, tmp_path):
    fake = run_character_script(monkeypatch, tmp_path, "robot", color=(0.9, 0.1, 0.1))
    body = [m for m in fake.materials if m.name == "Body"][0]
    assert body.diffuse_color == pytest.approx((0.9, 0.1, 0.1, 1.0))


def _fake_blender_run(monkeypatch, tmp_path, *, exit_code=0, break_output=None):
    monkeypatch.setattr(blender, "find_blender", lambda: "blender.exe")
    captured = {}

    def fake_run(args, **_kw):
        captured["args"] = args
        encoded = args[args.index("--") + 1]
        params = json.loads(base64.b64decode(encoded))
        captured["params"] = params
        fake = FakeBpy()
        monkeypatch.setitem(sys.modules, "bpy", fake)
        monkeypatch.setattr(sys, "argv", ["blender", "--", encoded])
        runpy.run_path(args[args.index("--python") + 1], run_name="__main__")
        if break_output:
            os.remove(params[break_output])
        return exit_code, "Error: something broke"

    monkeypatch.setattr(blender, "run_bounded", fake_run)
    return captured


def test_build_character_end_to_end_with_sanitised_parameters(monkeypatch, tmp_path, creator_folder):
    captured = _fake_blender_run(monkeypatch, tmp_path)
    opened = []
    result = blender.build_character({"template": "robot", "name": "..\\..\\Evil/Name!", "color": "teal", "open": True},
                                     opener=opened.append)
    assert result["verification"] == "passed" and result["details"]["problems"] == []
    params, args = captured["params"], captured["args"]
    assert args[:3] == ["blender.exe", "--background", "--factory-startup"]
    assert "--disable-autoexec" in args and "--python-exit-code" in args and "1" in args
    folder = creator_folder / "blender"
    for key in ("blend_path", "glb_path", "preview_path"):
        assert os.path.commonpath([params[key], str(folder)]) == str(folder)   # nothing escapes the creator folder
    assert ".." not in params["name"] and "/" not in params["name"] and "\\" not in params["name"]
    assert params["color"] == pytest.approx([0x00 / 255, 0x89 / 255, 0x7B / 255], abs=1e-3)
    assert opened and opened[0].endswith(".blend")
    assert (list(folder.glob("*/build_character.py")))      # the exact script that ran is kept for inspection


def test_missing_output_is_reported_as_failed(monkeypatch, tmp_path):
    _fake_blender_run(monkeypatch, tmp_path, break_output="glb_path")
    result = blender.build_character({"template": "hero"})
    assert result["verification"] == "failed" and "glb" in result["result"]


def test_blender_crash_without_outputs_is_an_error(monkeypatch):
    monkeypatch.setattr(blender, "find_blender", lambda: "blender.exe")
    monkeypatch.setattr(blender, "run_bounded", lambda *_a, **_k: (1, "Traceback\nNameError: boom"))
    with pytest.raises(CreatorError, match="boom"):
        blender.build_character({"template": "creature"})


def test_blender_inputs_are_validated(monkeypatch):
    monkeypatch.setattr(blender, "find_blender", lambda: "blender.exe")
    with pytest.raises(CreatorError, match="Unknown character"):
        blender.build_character({"template": "dragon"})
    with pytest.raises(CreatorError, match="not a colour"):
        blender.build_character({"template": "robot", "color": "red; rm -rf /"})


def test_tampered_script_is_refused_before_blender_starts(monkeypatch, tmp_path):
    evil = tmp_path / "evil.py"
    evil.write_text("import os\nos.system('calc')\n")
    monkeypatch.setattr(blender, "SCRIPT_PATH", evil)
    monkeypatch.setattr(blender, "find_blender", lambda: "blender.exe")
    started = []
    monkeypatch.setattr(blender, "run_bounded", lambda *a, **k: started.append(1) or (0, ""))
    with pytest.raises(CreatorError, match="blocked module"):
        blender.build_character({"template": "robot"})
    assert started == []


def test_find_blender_prefers_the_newest_installed_version(monkeypatch, tmp_path):
    for version in ("Blender 3.6", "Blender 4.2", "Blender 4.10"):
        folder = tmp_path / "Blender Foundation" / version
        folder.mkdir(parents=True)
        (folder / "blender.exe").write_bytes(b"x")
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setattr(blender, "find_executable", lambda *_a, **_k: None)
    assert "Blender 4.10" in blender.find_blender()


def test_dispatcher_routes_every_creator_action(monkeypatch):
    calls = []
    for name in ("video_info", "video_audio", "video_vertical", "video_compress"):
        monkeypatch.setattr(creator.creator_ffmpeg, name, lambda path, stop_check=None, _n=name: calls.append(_n) or {"result": "ok"})
    monkeypatch.setattr(creator.creator_ffmpeg, "video_trim", lambda p, s, e, stop_check=None: calls.append("video_trim") or {})
    monkeypatch.setattr(creator.creator_ffmpeg, "video_frame", lambda p, a, stop_check=None: calls.append("video_frame") or {})
    monkeypatch.setattr(creator.creator_html, "make_html", lambda a, stop_check=None: calls.append("html_page") or {})
    monkeypatch.setattr(creator.creator_html, "render_thumbnail", lambda a, stop_check=None: calls.append("make_thumbnail") or {})
    monkeypatch.setattr(creator.creator_blender, "build_character", lambda a, stop_check=None, opener=None: calls.append("blender_character") or {})
    for action in sorted(creator.CREATOR_ACTIONS):
        creator.run(action, {"path": "x", "start": "1", "end": "2", "at": "1"})
    assert sorted(calls) == sorted(creator.CREATOR_ACTIONS)
    with pytest.raises(CreatorError):
        creator.run("format_c", {})
