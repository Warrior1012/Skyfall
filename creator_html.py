"""Static HTML pages and 1280x720 thumbnails generated from fixed templates.

No model writes code here. Every piece of user text is HTML-escaped, colours are validated,
images are embedded as data URIs after a magic-byte check, and each page carries a
Content-Security-Policy that blocks scripts and network access, so the file is inert.
"""
from __future__ import annotations

import base64
import html
import shutil
import tempfile
import webbrowser

from creator_common import (
    CreatorError, find_executable, hex_to_rgb, parse_color, png_dimensions, run_bounded,
    unique_output, validate_input_file,
)

IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
MAX_IMAGE_BYTES = 8 * 1024 * 1024
THUMB_SIZE = (1280, 720)
_CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'"
_BROWSER_CANDIDATES = (
    r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
    r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
    r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
    r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
    r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
)


def _clean(text: str, limit: int, field: str, required: bool = False) -> str:
    value = "".join(ch for ch in str(text or "") if ch.isprintable()).strip()
    if required and not value:
        raise CreatorError(f"A {field} is required.")
    if len(value) > limit:
        raise CreatorError(f"The {field} is too long (maximum {limit} characters).")
    return value


def _shade(color: str, factor: float) -> str:
    return "#" + "".join(f"{max(0, min(255, int(c * factor))):02x}" for c in hex_to_rgb(color))


def image_data_uri(path_text: str) -> str:
    path = validate_input_file(path_text, IMAGE_EXTS, kind="image", max_bytes=MAX_IMAGE_BYTES)
    data = path.read_bytes()
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        raise CreatorError("That file is not a real PNG, JPEG or WebP image.")
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _page(title: str, css: str, body: str) -> str:
    return (
        "<!doctype html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
        f"<meta http-equiv=\"Content-Security-Policy\" content=\"{_CSP}\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        f"<title>{html.escape(title)}</title>\n<style>{css}</style>\n</head>\n<body>\n{body}\n</body>\n</html>\n"
    )


_BASE_CSS = (
    "*{box-sizing:border-box}body{margin:0;font-family:'Segoe UI',system-ui,Arial,sans-serif;"
    "color:#101418;background:#f6f7f9}a{color:inherit}"
)


def build_page(template: str, title: str, tagline: str = "", accent: str = "#ff3b30") -> str:
    title = _clean(title, 80, "title", required=True)
    tagline = _clean(tagline, 140, "tagline")
    color = parse_color(accent)
    dark = _shade(color, 0.45)
    t, g = html.escape(title), html.escape(tagline)
    vars_css = f":root{{--accent:{color};--dark:{dark}}}"
    if template == "landing":
        css = _BASE_CSS + vars_css + (
            ".hero{padding:96px 24px;text-align:center;color:#fff;background:linear-gradient(135deg,var(--accent),var(--dark))}"
            "h1{font-size:clamp(2rem,6vw,3.6rem);margin:0 0 12px}p.tag{font-size:1.25rem;opacity:.92;margin:0 0 28px}"
            ".btn{display:inline-block;padding:14px 28px;border-radius:999px;background:#fff;color:var(--dark);"
            "font-weight:700;text-decoration:none}.grid{display:grid;gap:20px;max-width:960px;margin:48px auto;padding:0 24px;"
            "grid-template-columns:repeat(auto-fit,minmax(240px,1fr))}.card{background:#fff;border-radius:16px;padding:24px;"
            "box-shadow:0 6px 24px rgba(0,0,0,.08)}.card h2{margin-top:0;color:var(--dark)}"
        )
        body = (f"<section class=\"hero\"><h1>{t}</h1><p class=\"tag\">{g}</p><a class=\"btn\" href=\"#features\">Learn more</a></section>"
                "<section class=\"grid\" id=\"features\"><div class=\"card\"><h2>Feature one</h2><p>Describe your first feature here.</p></div>"
                "<div class=\"card\"><h2>Feature two</h2><p>Describe your second feature here.</p></div>"
                "<div class=\"card\"><h2>Feature three</h2><p>Describe your third feature here.</p></div></section>")
    elif template == "portfolio":
        css = _BASE_CSS + vars_css + (
            "header{padding:64px 24px 24px;max-width:960px;margin:auto}h1{font-size:clamp(2rem,5vw,3rem);margin:0;color:var(--dark)}"
            "p.tag{font-size:1.15rem;color:#4a5560}.grid{display:grid;gap:20px;max-width:960px;margin:24px auto 64px;padding:0 24px;"
            "grid-template-columns:repeat(auto-fit,minmax(260px,1fr))}.card{background:#fff;border-radius:14px;overflow:hidden;"
            "box-shadow:0 6px 24px rgba(0,0,0,.08)}.thumb{height:140px;background:linear-gradient(135deg,var(--accent),var(--dark))}"
            ".card div.t{padding:16px}.card h2{margin:0 0 6px;font-size:1.1rem}"
        )
        cards = "".join(f"<div class=\"card\"><div class=\"thumb\"></div><div class=\"t\"><h2>Project {n}</h2><p>Short description of project {n}.</p></div></div>" for n in ("one", "two", "three"))
        body = f"<header><h1>{t}</h1><p class=\"tag\">{g}</p></header><section class=\"grid\">{cards}</section>"
    elif template == "links":
        initials = html.escape("".join(w[0] for w in title.split()[:2]).upper() or "S")
        css = _BASE_CSS + vars_css + (
            "body{background:linear-gradient(160deg,var(--accent),var(--dark));min-height:100vh;display:flex;justify-content:center}"
            "main{width:min(420px,92vw);padding:56px 0;text-align:center;color:#fff}.av{width:96px;height:96px;border-radius:50%;"
            "background:rgba(255,255,255,.2);display:grid;place-items:center;font-size:2rem;font-weight:700;margin:0 auto 16px}"
            "h1{margin:0 0 6px}p.tag{margin:0 0 28px;opacity:.9}a.l{display:block;margin:12px 0;padding:16px;border-radius:14px;"
            "background:#fff;color:var(--dark);font-weight:600;text-decoration:none}"
        )
        links = "".join(f"<a class=\"l\" href=\"#\">Link {n}</a>" for n in ("one", "two", "three", "four"))
        body = f"<main><div class=\"av\">{initials}</div><h1>{t}</h1><p class=\"tag\">{g}</p>{links}</main>"
    else:
        raise CreatorError("Unknown page template.")
    return _page(title, css, body)


def build_thumbnail_html(title: str, tagline: str, accent: str, image_uri: str = "") -> str:
    title = _clean(title, 80, "title", required=True)
    tagline = _clean(tagline, 100, "tagline")
    color = parse_color(accent)
    size = 104 if len(title) <= 20 else 88 if len(title) <= 34 else 70 if len(title) <= 50 else 56
    width = "58%" if image_uri else "88%"
    css = (
        "*{box-sizing:border-box}html,body{margin:0;width:1280px;height:720px;overflow:hidden}"
        f"body{{font-family:'Segoe UI Black','Segoe UI',Arial,sans-serif;color:#fff;position:relative;"
        f"background:linear-gradient(100deg,rgba(0,0,0,.50),rgba(0,0,0,.05) 70%),linear-gradient(135deg,{color},{_shade(color, 0.35)})}}"
        f".t{{position:absolute;left:64px;top:50%;transform:translateY(-50%);width:{width}}}"
        f"h1{{margin:0;font-size:{size}px;line-height:1.02;font-weight:900;text-shadow:0 6px 24px rgba(0,0,0,.45)}}"
        ".g{display:inline-block;margin-top:28px;padding:12px 26px;font-size:38px;font-weight:700;border-radius:999px;"
        "background:rgba(255,255,255,.2)}"
        ".i{position:absolute;right:40px;bottom:0;max-width:38%;max-height:94%;object-fit:contain;filter:drop-shadow(0 18px 28px rgba(0,0,0,.5))}"
    )
    tag = f"<div class=\"g\">{html.escape(tagline)}</div>" if tagline else ""
    img = f"<img class=\"i\" alt=\"\" src=\"{image_uri}\">" if image_uri else ""
    return _page(title, css, f"<div class=\"t\"><h1>{html.escape(title)}</h1>{tag}</div>{img}")


def find_browser():
    return find_executable("SKYFALL_BROWSER", ("msedge", "chrome", "google-chrome", "chromium"), _BROWSER_CANDIDATES)


def make_html(args: dict, *, stop_check=None, opener=webbrowser.open) -> dict:
    template = str(args.get("template", "")).casefold()
    content = build_page(template, args.get("title", ""), args.get("tagline", ""), args.get("accent", "#ff3b30"))
    if stop_check:
        stop_check()
    out = unique_output("html", f"{template}_{args.get('title', 'page')}", ".html")
    out.write_text(content, encoding="utf-8")
    message = f"Created a {template} page."
    if args.get("preview"):
        opener(out.as_uri())
        message += " Opened it in your browser."
    return {"result": f"{message}\nSaved: {out}", "verification": "passed" if out.stat().st_size > 0 else "failed",
            "details": {"output": str(out), "template": template, "bytes": out.stat().st_size}}


def render_thumbnail(args: dict, *, stop_check=None) -> dict:
    image_uri = image_data_uri(args["image"]) if str(args.get("image", "")).strip() else ""
    content = build_thumbnail_html(args.get("title", ""), args.get("tagline", ""), args.get("accent", "#ff3b30"), image_uri)
    if stop_check:
        stop_check()
    html_path = unique_output("html", "thumbnail_" + str(args.get("title", "thumb")), ".html")
    html_path.write_text(content, encoding="utf-8")
    browser = find_browser()
    if not browser:
        raise CreatorError(f"Microsoft Edge or Chrome was not found, so I could not render the PNG. The HTML is saved at {html_path}.")
    png_path = unique_output("thumbnails", str(args.get("title", "thumb")), ".png")
    profile = tempfile.mkdtemp(prefix="skyfall-render-")
    try:
        code, err = run_bounded([
            browser, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
            "--no-default-browser-check", "--disable-extensions", "--disable-background-networking",
            "--disable-component-update", "--force-device-scale-factor=1", "--virtual-time-budget=2000",
            f"--user-data-dir={profile}", f"--window-size={THUMB_SIZE[0]},{THUMB_SIZE[1]}",
            f"--screenshot={png_path}", html_path.as_uri(),
        ], timeout=90, stop_check=stop_check)
    except BaseException:
        png_path.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(profile, ignore_errors=True)
    if not png_path.exists() or png_path.stat().st_size == 0:
        raise CreatorError(f"The browser did not produce an image (exit code {code}). The HTML is saved at {html_path}.")
    dims = png_dimensions(png_path)
    exact = dims == THUMB_SIZE
    note = "" if exact else f" Note: the image is {dims[0]}x{dims[1]}, not 1280x720." if dims else " Note: the output is not a valid PNG."
    return {"result": f"Rendered a 1280x720 thumbnail.{note}\nSaved: {png_path}\nSource page: {html_path}",
            "verification": "passed" if exact else "failed",
            "details": {"output": str(png_path), "html": str(html_path), "width": dims[0] if dims else None,
                        "height": dims[1] if dims else None, "has_image": bool(image_uri)}}
