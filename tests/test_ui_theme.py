"""COMPASS branding and dark-navy theme: static checks on the page, CSS and UI scripts."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
INDEX = REPO / "src" / "ui" / "templates" / "index.html"
PUBLIC = REPO / "public"
NODE = shutil.which("node")

# Light beige/indigo values of the previous theme that must not come back in the UI
OLD_THEME_HEX = ("#f7f4ef", "#f0ebe3", "#fffcf7", "#fffdf7", "#e5ddd0", "#6366f1", "#4f46e5")


def _index() -> str:
    return INDEX.read_text(encoding="utf-8")


def test_page_is_branded_compass():
    html = _index()
    assert "<title>COMPASS | AI Tutor</title>" in html
    assert re.search(r"<h1[^>]*>\s*COMPASS\s*</h1>", html)
    assert "fa-compass" in html
    assert "GraphMASAL" not in html


@pytest.mark.parametrize("script", ["app.js", "teacher_console.js", "student_courses.js"])
def test_scripts_show_no_old_brand(script):
    src = (PUBLIC / "js" / script).read_text(encoding="utf-8")
    # window.GraphMasalState is an internal global (app_state.js) and stays; the visible name does not
    assert "GraphMASAL" not in src


def test_api_title_is_compass():
    assert 'FastAPI(title="COMPASS API"' in (REPO / "src" / "api" / "server.py").read_text(encoding="utf-8")


def test_body_uses_dark_theme_and_tokens():
    html = _index()
    assert re.search(r'<body class="[^"]*\btheme-compass\b', html)
    for token in ("primary: '#3b82f6'", "accent: '#06b6d4'", "dark: '#070d1a'", "card: '#101b30'"):
        assert token in html, token


def test_no_old_light_theme_colours_in_ui():
    files = [INDEX, PUBLIC / "styles.css", *sorted((PUBLIC / "js").glob("*.js"))]
    for f in files:
        text = f.read_text(encoding="utf-8").lower()
        for hex_ in OLD_THEME_HEX:
            assert hex_ not in text, f"{f.name} still uses {hex_}"


def test_login_has_3d_compass_canvas_and_three_importmap():
    html = _index()
    assert '<canvas id="compassBg"' in html
    m = re.search(r'<script type="importmap">\s*(\{.*?\})\s*</script>', html, re.S)
    assert m, "three.js import map missing"
    assert json.loads(m.group(1))["imports"]["three"].startswith("https://")
    # The module loads after the classic scripts (it only needs the overlay element)
    assert html.index('src="/static/js/compass_bg.js') > html.index("/static/js/app.js")
    assert re.search(r'<script type="module" src="/static/js/compass_bg\.js', html)


def test_compass_bg_follows_the_login_overlay():
    src = (PUBLIC / "js" / "compass_bg.js").read_text(encoding="utf-8")
    assert "import * as THREE from 'three'" in src
    assert "getElementById('onboardingOverlay')" in src
    assert "MutationObserver" in src and "cancelAnimationFrame" in src
    assert "prefers-reduced-motion" in src
    assert "Math.min(window.devicePixelRatio || 1, 2)" in src


@pytest.mark.skipif(NODE is None, reason="node not installed")
@pytest.mark.parametrize("script", ["compass_bg.js", "app.js", "teacher_console.js", "student_courses.js"])
def test_ui_scripts_parse(script):
    path = PUBLIC / "js" / script
    if script == "compass_bg.js":
        # ES module: node --check needs the .mjs hint
        proc = subprocess.run([NODE, "--input-type=module", "--check"], input=path.read_text(encoding="utf-8"),
                              capture_output=True, text=True, encoding="utf-8")
    else:
        proc = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
