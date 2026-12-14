"""
Deterministic train/val/test split of the router datasets (Phase 4; CLAUDE.md rule 4).

The 7 router datasets (``tests/data/router_eval_dataset*.json``) hold 350 single-turn messages
labelled ``diagnose`` or ``retrieve``. Each (domain, label) cell is split on its own:
``round(0.4 n)`` items go to test, ``round(0.3 n)`` to val and the rest to train. The shuffle is
seeded with ``random.Random(f"router-split:{seed}:{domain}:{label}")`` (string seeds hash with
SHA-512, so the split is stable across runs and machines).

Contamination: v1's router prompt contains 14 few-shot examples. A dataset item whose text is
close to one of them (difflib ratio >= 0.75 after lower-casing) would let the v1 LLM arm "see"
the answer, so it is forced into train and never scored in val or test. The examples are read
from the frozen ``baseline_v1`` router, and their SHA-256 is recorded.

Uses:
* train: fit the Tier-1 classifier (``eval/train_router_tier1.py``).
* val: calibrate the Tier-1 acceptance threshold (``eval/calibrate_router.py``).
* test: one locked evaluation (``eval/bench_router.py --split test``).

The split file is committed (``eval/splits/router_split_s<seed>.json``). ``load_router_split``
refuses to run if a dataset or the v1 few-shot block changed after the split was made.

Usage:
    uv run python -m eval.router_splits --seed 42
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import random
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eval.config import DATASETS_DIR, DEFAULT_SEED, EVAL_DIR, REPO_ROOT
from eval.splits import text_sha256

SPLITS_DIR = EVAL_DIR / "splits"
SPLIT_FORMAT_VERSION = 1
DOMAINS = ("os", "api", "dl", "db", "bio", "net", "qc")
# The five STEM curricula, whose router datasets post-date v1's hand-written cue lists
# (KNOWN_DATA_ISSUES R4). OS and API were written in the same commit as those cues.
STEM_DOMAINS = ("dl", "db", "bio", "net", "qc")
LABELS = ("diagnose", "retrieve")
TEST_FRACTION = 0.4
VAL_FRACTION = 0.3
CONTAMINATION_THRESHOLD = 0.75
SPLITS = ("train", "val", "test")


def dataset_path(domain: str, datasets_dir: Path = DATASETS_DIR) -> Path:
    name = "router_eval_dataset.json" if domain == "os" else f"router_eval_dataset_{domain}.json"
    return datasets_dir / name


def split_path(seed: int = DEFAULT_SEED, splits_dir: Path = SPLITS_DIR) -> Path:
    return splits_dir / f"router_split_s{seed}.json"


def _rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return str(path)


def v1_few_shot_block() -> str:
    """The frozen v1 router's few-shot block (the reference for contamination)."""
    from baseline_v1.agents.router_agent import _FEW_SHOT_EXAMPLES

    return _FEW_SHOT_EXAMPLES


def few_shot_messages(block: str) -> list[str]:
    return re.findall(r'Student says: "(.*)"', block)


def best_match(text: str, references: list[str]) -> tuple[float, str | None]:
    """Highest difflib ratio between ``text`` and any reference (both lower-cased and stripped)."""
    best, ref = 0.0, None
    a = text.strip().lower()
    for r in references:
        ratio = difflib.SequenceMatcher(None, a, r.strip().lower()).ratio()
        if ratio > best:
            best, ref = ratio, r
    return best, ref


def make_split(seed: int = DEFAULT_SEED, *, datasets_dir: Path = DATASETS_DIR,
               few_shot_block: str | None = None, threshold: float = CONTAMINATION_THRESHOLD) -> dict[str, Any]:
    block = v1_few_shot_block() if few_shot_block is None else few_shot_block
    references = few_shot_messages(block)
    if not references:
        raise ValueError("no few-shot messages found in the v1 router prompt block")
    domains: dict[str, Any] = {}
    contaminated: list[dict[str, Any]] = []
    for domain in DOMAINS:
        path = dataset_path(domain, datasets_dir)
        data = json.loads(path.read_text(encoding="utf-8"))
        assignment: dict[str, list[int]] = {s: [] for s in SPLITS}
        cells: dict[str, Any] = {}
        for label in LABELS:
            cell = [i for i, item in enumerate(data) if item["expected_route"] == label]
            dirty = []
            for i in cell:
                ratio, ref = best_match(data[i]["user_input"], references)
                if ratio >= threshold:
                    dirty.append(i)
                    contaminated.append({"qid": f"{domain}:{i}", "label": label, "ratio": round(ratio, 4),
                                         "matched_example": ref})
            clean = [i for i in cell if i not in dirty]
            random.Random(f"router-split:{seed}:{domain}:{label}").shuffle(clean)
            n = len(cell)
            n_test, n_val = round(n * TEST_FRACTION), round(n * VAL_FRACTION)
            if n_test + n_val > len(clean):
                raise ValueError(f"{domain}/{label}: {len(dirty)} contaminated items leave too few for val+test")
            test, val = clean[:n_test], clean[n_test:n_test + n_val]
            train = clean[n_test + n_val:] + dirty
            for name, idx in (("train", train), ("val", val), ("test", test)):
                assignment[name].extend(idx)
            cells[label] = {"n": n, "train": len(train), "val": len(val), "test": len(test),
                            "contaminated_in_train": len(dirty)}
        unknown = {item["expected_route"] for item in data} - set(LABELS)
        if unknown:
            raise ValueError(f"{path}: unexpected labels {sorted(unknown)}")
        domains[domain] = {"path": _rel(path), "sha256": text_sha256(path), "n": len(data), "cells": cells,
                           **{s: sorted(assignment[s]) for s in SPLITS}}
    return {
        "format_version": SPLIT_FORMAT_VERSION,
        "seed": seed,
        "fractions": {"test": TEST_FRACTION, "val": VAL_FRACTION, "train": "rest"},
        "method": ("per (domain, label) cell seeded shuffle of non-contaminated items: first round(0.4n) -> test, "
                   "next round(0.3n) -> val, rest + contaminated -> train"),
        "contamination": {
            "reference": "baseline_v1.agents.router_agent._FEW_SHOT_EXAMPLES",
            "reference_sha256": hashlib.sha256(block.replace("\r\n", "\n").encode("utf-8")).hexdigest(),
            "n_reference_messages": len(references),
            "metric": "difflib.SequenceMatcher ratio, lower-cased",
            "threshold": threshold,
            "items": sorted(contaminated, key=lambda c: c["qid"]),
        },
        "domains": domains,
    }


def write_split(seed: int = DEFAULT_SEED, *, force: bool = False, splits_dir: Path = SPLITS_DIR,
                datasets_dir: Path = DATASETS_DIR) -> Path:
    path = split_path(seed, splits_dir)
    doc = make_split(seed, datasets_dir=datasets_dir)
    if path.exists() and not force:
        existing = json.loads(path.read_text(encoding="utf-8"))
        if existing != doc:
            raise FileExistsError(f"{path} exists with different content; pass --force to overwrite")
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return path


def verify_split(doc: dict[str, Any], *, check_reference: bool = True) -> None:
    """Raise if a dataset or the v1 few-shot block changed, or if the splits overlap or leak."""
    seen: dict[tuple[str, int], str] = {}
    for domain, entry in doc["domains"].items():
        actual = text_sha256(REPO_ROOT / entry["path"])
        if actual != entry["sha256"]:
            raise ValueError(f"dataset {entry['path']} changed since the split was made "
                             f"({actual[:12]} != {entry['sha256'][:12]}); the split is no longer valid")
        for s in SPLITS:
            for i in entry[s]:
                if (domain, i) in seen:
                    raise ValueError(f"{domain}:{i} is in both {seen[(domain, i)]} and {s}")
                seen[(domain, i)] = s
        if sorted(i for (d, i) in seen if d == domain) != list(range(entry["n"])):
            raise ValueError(f"{domain}: split does not assign every item exactly once")
    for item in doc["contamination"]["items"]:
        d, i = item["qid"].split(":")
        if seen.get((d, int(i))) != "train":
            raise ValueError(f"contaminated item {item['qid']} is outside train")
    if check_reference:
        block = v1_few_shot_block()
        sha = hashlib.sha256(block.replace("\r\n", "\n").encode("utf-8")).hexdigest()
        if sha != doc["contamination"]["reference_sha256"]:
            raise ValueError("the v1 router few-shot block changed since the split was made")


def load_router_split(seed: int = DEFAULT_SEED, *, path: Path | None = None, verify: bool = True) -> dict[str, Any]:
    path = path or split_path(seed)
    if not path.exists():
        raise FileNotFoundError(f"{path} not found; create it with `python -m eval.router_splits --seed {seed}`")
    doc = json.loads(path.read_text(encoding="utf-8"))
    if verify:
        verify_split(doc)
    doc["_path"] = str(path)
    doc["_sha256"] = text_sha256(path)
    return doc


@dataclass(frozen=True)
class RouterItem:
    qid: str            # "<domain>:<index in dataset>"
    domain: str
    index: int
    split: str
    text: str
    label: str


def router_items(split_doc: dict[str, Any], which: str | tuple[str, ...]) -> list[RouterItem]:
    """Items of one or more splits, ordered by (domain order, index)."""
    wanted = (which,) if isinstance(which, str) else tuple(which)
    if not set(wanted) <= set(SPLITS):
        raise ValueError(f"split must be among {SPLITS}")
    out: list[RouterItem] = []
    for domain in DOMAINS:
        entry = split_doc["domains"][domain]
        data = json.loads((REPO_ROOT / entry["path"]).read_text(encoding="utf-8"))
        membership = {i: s for s in SPLITS for i in entry[s]}
        for i in range(entry["n"]):
            if membership[i] in wanted:
                out.append(RouterItem(f"{domain}:{i}", domain, i, membership[i],
                                      data[i]["user_input"], data[i]["expected_route"]))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--force", action="store_true", help="overwrite an existing, different split file")
    args = parser.parse_args(argv)
    path = write_split(args.seed, force=args.force)
    doc = load_router_split(args.seed, path=path)
    for domain, e in doc["domains"].items():
        print(f"{domain:<4} n={e['n']:<3} train={len(e['train']):<3} val={len(e['val']):<3} test={len(e['test'])}")
    totals = {s: sum(len(e[s]) for e in doc["domains"].values()) for s in SPLITS}
    print(f"total train={totals['train']} val={totals['val']} test={totals['test']}")
    print("contaminated (forced to train): " + ", ".join(
        f"{c['qid']} ({c['ratio']})" for c in doc["contamination"]["items"]))
    print(f"Split file: {path}  sha256={doc['_sha256'][:16]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
