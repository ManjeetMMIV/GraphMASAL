"""
Create the frozen v1 baseline snapshot in ``baseline_v1/``.

The v1 router / diagnoser / planner / tutor, retrieval, mastery and path-planning
modules are copied from ``src/`` **as committed at a given git revision** (not
from the working tree). The only transformation is rewriting import lines that
reference a snapshotted ``src.<module>`` to ``baseline_v1.<module>`` so the
snapshot is self-contained and keeps working after ``src/`` is fixed in place.

The v1 ablation baselines that live inside the legacy eval scripts
(hybrid / vector-only context builders, the answer-generation prompt and the BFS
path baseline) are extracted verbatim via ``ast`` into ``baseline_v1/legacy_eval.py``.

A ``baseline_v1/MANIFEST.json`` records the source commit and SHA-256 hashes
(over LF-normalised UTF-8 text) of every source and snapshot unit, so tests can
prove the snapshot is unmodified v1 code.

Usage:
    uv run python scripts/snapshot_baseline_v1.py                # snapshot HEAD
    uv run python scripts/snapshot_baseline_v1.py --commit bada4c4
    uv run python scripts/snapshot_baseline_v1.py --check        # verify, write nothing
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEST_PKG = "baseline_v1"
DEST_ROOT = REPO_ROOT / DEST_PKG

# Every module the v1 LangGraph pipeline needs at runtime (agents + retrieval +
# mastery + pathing), plus qa_store because workflow.py imports it at module level.
SNAPSHOT_MODULES = [
    "src/agents/state.py",
    "src/agents/llm.py",
    "src/agents/tools.py",
    "src/agents/router_agent.py",
    "src/agents/diagnoser_agent.py",
    "src/agents/planner_agent.py",
    "src/agents/tutor_agent.py",
    "src/agents/workflow.py",
    "src/graph/db.py",
    "src/graph/models.py",
    "src/graph/student.py",
    "src/retrieval/search.py",
    "src/retrieval/reranker.py",
    "src/retrieval/hybrid.py",
    "src/retrieval/compressor.py",
    "src/retrieval/crag.py",
    "src/retrieval/query_transform.py",
    "src/pathing/graph_adapter.py",
    "src/pathing/state.py",
    "src/pathing/msms.py",
    "src/pathing/roadmap.py",
    "src/storage/qa_store.py",
]

# (source file, top-level names to extract verbatim, note)
LEGACY_UNITS = [
    (
        "tests/eval_ragas_ablation.py",
        ["STUDENT_ID", "retrieve_hybrid", "retrieve_vector_only", "generate_answer"],
        "RAGAS ablation baselines (CH-RAG 'hybrid' contexts, vector-only contexts, answer prompt).",
    ),
    (
        "tests/eval_pathsim_multi.py",
        ["bfs_shortest_paths"],
        "BFS path baseline. Frozen from eval_pathsim_multi.py (the 5-domain eval); the copies in "
        "eval_pathsim_ablation.py / eval_pathsim_api.py differ: they do not catch nx.NodeNotFound.",
    ),
]

LEGACY_HEADER_IMPORTS = """\
import networkx as nx
from langchain_core.messages import SystemMessage, HumanMessage

from baseline_v1.retrieval.hybrid import HybridRetriever
from baseline_v1.retrieval.search import SemanticSearch
"""

IMPORT_RE = re.compile(r"^(?P<indent>[ \t]*)(?P<kw>from|import)[ \t]+src\.(?P<mod>[A-Za-z0-9_.]+)")
REWRITE_RULE = (
    "Import lines only: 'from|import src.<mod>' -> 'from|import baseline_v1.<mod>' when "
    "src/<mod>.py is in the snapshot set; any other src.* import aborts the snapshot."
)


def lf(text: str) -> str:
    return text.replace("\r\n", "\n")


def sha256_text(text: str) -> str:
    return hashlib.sha256(lf(text).encode("utf-8")).hexdigest()


def git(*args: str) -> str:
    out = subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, check=True)
    return out.stdout.decode("utf-8")


def git_show(commit: str, path: str) -> str:
    return lf(git("show", f"{commit}:{path}"))


def snapshot_module_names() -> set[str]:
    return {p[len("src/"):-len(".py")].replace("/", ".") for p in SNAPSHOT_MODULES}


def rewrite_imports(text: str, origin: str) -> str:
    """Rewrite `src.<mod>` import lines to `baseline_v1.<mod>`; fail on out-of-set imports."""
    allowed = snapshot_module_names()
    out_lines = []
    for lineno, line in enumerate(text.split("\n"), start=1):
        m = IMPORT_RE.match(line)
        if m:
            mod = m.group("mod")
            if mod not in allowed:
                raise SystemExit(f"{origin}:{lineno}: import of src.{mod} is outside the snapshot set")
            line = line.replace(f"{m.group('kw')} src.", f"{m.group('kw')} {DEST_PKG}.", 1)
        out_lines.append(line)
    return "\n".join(out_lines)


def extract_units(text: str, names: list[str], origin: str) -> dict[str, str]:
    tree = ast.parse(text)
    found: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in names:
            found[node.name] = ast.get_source_segment(text, node)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in names:
                    found[target.id] = ast.get_source_segment(text, node)
    missing = [n for n in names if n not in found]
    if missing:
        raise SystemExit(f"{origin}: could not find {missing}")
    return {n: found[n] for n in names}


def build(commit: str) -> tuple[dict[Path, str], dict]:
    """Return {destination path: content} and the manifest, without writing anything."""
    files: dict[Path, str] = {}
    manifest_files = []
    subpackages = set()

    for src_path in SNAPSHOT_MODULES:
        original = git_show(commit, src_path)
        snap = rewrite_imports(original, src_path)
        dst_rel = DEST_PKG + "/" + src_path[len("src/"):]
        files[REPO_ROOT / dst_rel] = snap
        subpackages.add(Path(dst_rel).parent)
        manifest_files.append({
            "src": src_path,
            "dst": dst_rel,
            "src_sha256": sha256_text(original),
            "dst_sha256": sha256_text(snap),
        })

    for pkg in sorted(subpackages):
        files[REPO_ROOT / pkg / "__init__.py"] = ""

    legacy_parts = [
        '"""\n'
        "GENERATED by scripts/snapshot_baseline_v1.py -- DO NOT EDIT.\n\n"
        "v1 ablation baselines copied verbatim (via ast) from the legacy eval scripts at\n"
        f"commit {commit}. Only `src.` import lines were rewritten to `baseline_v1.`.\n"
        '"""\n',
        LEGACY_HEADER_IMPORTS,
    ]
    manifest_units = []
    for src_path, names, note in LEGACY_UNITS:
        original = git_show(commit, src_path)
        units = extract_units(original, names, src_path)
        for name, unit_src in units.items():
            snap = rewrite_imports(unit_src, f"{src_path}::{name}")
            legacy_parts.append(f"\n# --- verbatim: {src_path}::{name} ---\n{snap}\n")
            manifest_units.append({
                "src": src_path,
                "name": name,
                "dst": f"{DEST_PKG}/legacy_eval.py",
                "src_sha256": sha256_text(unit_src),
                "dst_sha256": sha256_text(snap),
                "note": note,
            })
    legacy_text = "".join(legacy_parts)
    files[DEST_ROOT / "legacy_eval.py"] = legacy_text

    manifest = {
        "description": "Frozen v1 baseline snapshot of GraphMASAL (see scripts/snapshot_baseline_v1.py).",
        "source_commit": git("rev-parse", commit).strip(),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "hash_rule": "sha256 over LF-normalised UTF-8 text",
        "rewrite_rule": REWRITE_RULE,
        "files": manifest_files,
        "legacy_units": manifest_units,
        "legacy_eval_sha256": sha256_text(legacy_text),
    }
    return files, manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--commit", default="HEAD", help="git revision to snapshot (default: HEAD)")
    parser.add_argument("--check", action="store_true", help="verify the existing snapshot; write nothing")
    args = parser.parse_args()

    files, manifest = build(args.commit)
    manifest_path = DEST_ROOT / "MANIFEST.json"

    if args.check:
        bad = [str(p.relative_to(REPO_ROOT)) for p, content in files.items()
               if not p.exists() or lf(p.read_text(encoding="utf-8")) != content]
        if bad:
            print("Snapshot differs from a fresh build of", manifest["source_commit"][:7], ":", *bad, sep="\n  ")
            return 1
        print(f"Snapshot OK: {len(files)} files match commit {manifest['source_commit'][:7]}.")
        return 0

    for path, content in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
    with open(manifest_path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(manifest, fh, indent=2)
        fh.write("\n")

    print(f"Wrote {len(files)} files + MANIFEST.json to {DEST_PKG}/ from commit {manifest['source_commit'][:7]}.")
    print(f"  modules: {len(manifest['files'])}, legacy units: {len(manifest['legacy_units'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
