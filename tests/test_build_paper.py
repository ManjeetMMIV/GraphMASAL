"""Tests for scripts/build_paper.py (no TeX needed)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("build_paper", REPO / "scripts" / "build_paper.py")
bp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bp)


def test_find_tectonic_prefers_env_then_known_locations(tmp_path, monkeypatch):
    monkeypatch.setattr(bp.shutil, "which", lambda name: None)
    exe = tmp_path / "tectonic.exe"
    exe.write_text("", encoding="utf-8")
    assert bp.find_tectonic({"TECTONIC": str(exe)}) == str(exe)
    links = tmp_path / "Microsoft" / "WinGet" / "Links"
    links.mkdir(parents=True)
    (links / "tectonic.exe").write_text("", encoding="utf-8")
    assert bp.find_tectonic({"LOCALAPPDATA": str(tmp_path)}) == str(links / "tectonic.exe")
    assert bp.find_tectonic({}) is None


def test_tectonic_command_keeps_logs(tmp_path):
    cmd = bp.tectonic_command("tectonic", tmp_path)
    assert cmd[1] == bp.TEX_NAME and "--keep-logs" in cmd and str(tmp_path) in cmd


def test_box_warnings():
    log = "Overfull \\hbox (3.2pt too wide) in paragraph at lines 10--12\nfoo\nUnderfull \\vbox (badness 10000)\n"
    assert len(bp.box_warnings(log)) == 2


def test_smoke_test_without_tectonic(monkeypatch, capsys):
    monkeypatch.setattr(bp, "find_tectonic", lambda: None)
    assert bp.main(["--smoke-test"]) == 2
    monkeypatch.setattr(bp, "find_tectonic", lambda: "tectonic")
    assert bp.main(["--smoke-test", "--seed", "42"]) == 0
    assert "would run" in capsys.readouterr().out
