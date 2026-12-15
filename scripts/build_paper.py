"""
Build the paper PDF with Tectonic and fail on LaTeX errors or undefined references/citations.

Steps:
1. ``eval.paper_assets --check``: the generated macros, tables and evidence must match a rebuild
   (skip with ``--no-check``).
2. ``tectonic KGMASAL_IEEE_Report.tex --outdir paper/build --keep-logs`` (Tectonic runs BibTeX itself).
3. Parse ``paper/build/KGMASAL_IEEE_Report.log``: errors, undefined references or citations fail the
   build; overfull/underfull boxes are listed as warnings.

Usage::

    python scripts/build_paper.py                 # check + build + log check
    python scripts/build_paper.py --smoke-test    # only locate Tectonic and print the command
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from eval.config import add_common_args  # noqa: E402
from eval import verify_paper_claims  # noqa: E402

PAPER_DIR = REPO_ROOT / "paper"
TEX_NAME = "KGMASAL_IEEE_Report.tex"
BUILD_DIR = PAPER_DIR / "build"


def find_tectonic(env: dict[str, str] | None = None) -> str | None:
    """Tectonic from $TECTONIC, PATH, or the usual WinGet-links/cargo install locations."""
    env = dict(os.environ) if env is None else env
    if env.get("TECTONIC") and Path(env["TECTONIC"]).is_file():
        return env["TECTONIC"]
    found = shutil.which("tectonic")
    if found:
        return found
    candidates = []
    if env.get("LOCALAPPDATA"):
        candidates.append(Path(env["LOCALAPPDATA"]) / "Microsoft" / "WinGet" / "Links" / "tectonic.exe")
    if env.get("USERPROFILE"):
        candidates.append(Path(env["USERPROFILE"]) / ".cargo" / "bin" / "tectonic.exe")
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def tectonic_command(exe: str, build_dir: Path = BUILD_DIR) -> list[str]:
    return [exe, TEX_NAME, "--outdir", str(build_dir), "--keep-logs", "--keep-intermediates"]


def box_warnings(log_text: str) -> list[str]:
    """Overfull/underfull box lines, for the build report (not failures)."""
    return [m.group(0) for m in re.finditer(r"^(?:Overfull|Underfull) \\[hv]box[^\n]*", log_text, flags=re.M)]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    add_common_args(p)
    p.add_argument("--no-check", action="store_true", help="skip the generated-asset drift check")
    args = p.parse_args(argv)

    exe = find_tectonic()
    if exe is None:
        print("tectonic not found: unzip a release from github.com/tectonic-typesetting/tectonic/releases and put it on PATH or set $TECTONIC")
        return 2
    cmd = tectonic_command(exe)
    if args.smoke_test:
        print("smoke test: would run in", PAPER_DIR, ":", " ".join(cmd))
        return 0

    if not args.no_check:
        from eval import paper_assets
        rc = paper_assets.main(["--check", "--seed", str(args.seed)])
        if rc != 0:
            print("generated assets drifted; run `python -m eval.paper_assets` first")
            return rc

    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(cmd, cwd=PAPER_DIR)
    log = BUILD_DIR / TEX_NAME.replace(".tex", ".log")
    problems = verify_paper_claims.check_log(log)
    if log.is_file():
        boxes = box_warnings(log.read_text(encoding="utf-8", errors="replace"))
        print(f"boxes: {len(boxes)} over/underfull")
        for b in boxes:
            print("  ", b)
    if proc.returncode != 0:
        problems.append(f"tectonic exited with {proc.returncode}")
    for pr in problems:
        print("FAIL:", pr)
    pdf = BUILD_DIR / TEX_NAME.replace(".tex", ".pdf")
    print("BUILD:", "OK -> " + str(pdf) if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
