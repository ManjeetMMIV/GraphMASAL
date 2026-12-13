"""
Deterministic val/test split of the RAGAS question sets (CLAUDE.md rule 4).

- In-domain: dl, db, bio, net, qc. These curricula are seeded in Neo4j; 10 questions each.
- OOD: os, api. Their curricula are *not* in the current Neo4j instance (20 questions each).
  They are real out-of-corpus questions, used to tune and test abstention.

Each domain is split on its own: ``round(n * val_fraction)`` questions go to val, the rest to
test. The shuffle is seeded with ``random.Random(f"ragas-split:{seed}:{domain}")``, which is
stable across runs because string seeds are hashed with SHA-512, not ``hash()``.

The split file is committed (``eval/splits/ragas_split_s<seed>.json``) and records every
dataset's SHA-256. ``load_split`` refuses to run if a dataset changed after the split was made.

Usage:
    uv run python -m eval.splits --seed 42
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from eval.config import DATASETS_DIR, DEFAULT_SEED, EVAL_DIR, REPO_ROOT

SPLITS_DIR = EVAL_DIR / "splits"
SPLIT_FORMAT_VERSION = 1
VAL_FRACTION = 0.4
IN_DOMAIN = ("dl", "db", "bio", "net", "qc")
OOD = ("os", "api")
DOMAIN_LABELS = {
    "dl": "Deep Learning", "db": "Database Systems", "bio": "Molecular Genetics",
    "net": "Computer Networks", "qc": "Quantum Computing",
    "os": "Operating Systems", "api": "REST API Design",
}


def text_sha256(path: Path) -> str:
    """SHA-256 of the file's text with CRLF normalised to LF, so Windows (autocrlf) and Linux
    checkouts of the same committed file hash identically."""
    text = path.read_bytes().decode("utf-8").replace("\r\n", "\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def dataset_path(domain: str, datasets_dir: Path = DATASETS_DIR) -> Path:
    name = "ragas_eval_dataset.json" if domain == "os" else f"ragas_eval_dataset_{domain}.json"
    return datasets_dir / name


def split_path(seed: int = DEFAULT_SEED, splits_dir: Path = SPLITS_DIR) -> Path:
    return splits_dir / f"ragas_split_s{seed}.json"


def _rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return str(path)


def make_split(seed: int = DEFAULT_SEED, val_fraction: float = VAL_FRACTION, *,
               datasets_dir: Path = DATASETS_DIR) -> dict[str, Any]:
    domains: dict[str, Any] = {}
    for role, names in (("in_domain", IN_DOMAIN), ("ood", OOD)):
        for domain in names:
            path = dataset_path(domain, datasets_dir)
            n = len(json.loads(path.read_text(encoding="utf-8")))
            order = list(range(n))
            random.Random(f"ragas-split:{seed}:{domain}").shuffle(order)
            n_val = round(n * val_fraction)
            domains[domain] = {
                "role": role, "label": DOMAIN_LABELS[domain], "path": _rel(path),
                "sha256": text_sha256(path), "n": n,
                "val": sorted(order[:n_val]), "test": sorted(order[n_val:]),
            }
    return {"format_version": SPLIT_FORMAT_VERSION, "seed": seed, "val_fraction": val_fraction,
            "method": "per-domain seeded shuffle; first round(n*val_fraction) -> val", "domains": domains}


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


def load_split(seed: int = DEFAULT_SEED, *, path: Path | None = None, verify: bool = True) -> dict[str, Any]:
    path = path or split_path(seed)
    if not path.exists():
        raise FileNotFoundError(f"{path} not found; create it with `python -m eval.splits --seed {seed}`")
    doc = json.loads(path.read_text(encoding="utf-8"))
    if verify:
        for domain, entry in doc["domains"].items():
            ds = REPO_ROOT / entry["path"]
            actual = text_sha256(ds)
            if actual != entry["sha256"]:
                raise ValueError(f"dataset {entry['path']} changed since the split was made "
                                 f"({actual[:12]} != {entry['sha256'][:12]}); the split is no longer valid")
        val = {(d, i) for d, e in doc["domains"].items() for i in e["val"]}
        test = {(d, i) for d, e in doc["domains"].items() for i in e["test"]}
        if val & test:
            raise ValueError("split file has overlapping val/test questions")
    doc["_path"] = str(path)
    doc["_sha256"] = text_sha256(path)
    return doc


@dataclass(frozen=True)
class Question:
    qid: str            # "<domain>:<index in dataset>"
    domain: str
    role: str           # in_domain | ood
    split: str          # val | test
    index: int
    question: str
    ground_truth: str


def questions(split_doc: dict[str, Any], which: str, *, roles: Iterable[str] = ("in_domain", "ood"),
              domains: Iterable[str] | None = None) -> list[Question]:
    """Questions of one split, ordered by (role: in_domain first, domain order, index)."""
    if which not in ("val", "test"):
        raise ValueError("which must be 'val' or 'test'")
    roles = tuple(roles)
    wanted = set(domains) if domains else None
    out: list[Question] = []
    for domain in (*IN_DOMAIN, *OOD):
        entry = split_doc["domains"].get(domain)
        if entry is None or entry["role"] not in roles or (wanted and domain not in wanted):
            continue
        data = json.loads((REPO_ROOT / entry["path"]).read_text(encoding="utf-8"))
        for i in entry[which]:
            out.append(Question(f"{domain}:{i}", domain, entry["role"], which, i,
                                data[i]["question"], data[i]["ground_truth"]))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--force", action="store_true", help="overwrite an existing, different split file")
    args = parser.parse_args(argv)
    path = write_split(args.seed, force=args.force)
    doc = load_split(args.seed, path=path)
    for domain, e in doc["domains"].items():
        print(f"{domain:<4} {e['role']:<9} n={e['n']:<3} val={len(e['val']):<3} test={len(e['test'])}")
    print(f"Split file: {path}  sha256={doc['_sha256'][:16]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
