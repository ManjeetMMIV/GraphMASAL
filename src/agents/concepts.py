"""
Active-curriculum concept catalog and strict concept-id resolution (Phase 4, fixes S1).

v1's Diagnoser mapped an LLM-supplied concept id with a substring fallback: when the exact alias
lookup missed, it returned the target of the *first* alias that contained the input or was
contained in it. Any fragment therefore matched something (``"state"`` -> ``qc-entanglement-bell``,
``""`` -> ``http-methods``). See eval/KNOWN_DATA_ISSUES.md, S1.

Here an id resolves only by exact match, after normalization (NFKC, lower case, whitespace and
underscores to ``-``, other punctuation dropped, repeated ``-`` collapsed), in this order:

1. a concept id in the active catalog;
2. an exact alias from ``CONCEPT_ALIASES`` whose target is in the active catalog;
3. the normalized name of exactly one concept in the catalog.

Anything else raises ``UnknownConceptError`` (the store's exception, so callers handle a rejected
id the same way wherever it is detected): empty, whitespace-only or punctuation-only input,
non-strings, single letters, word fragments, hallucinated ids, and aliases whose concept is not
loaded. Two concepts sharing a normalized id or name raise ``AmbiguousConceptError``. There is no
substring or fuzzy matching.

``get_active_catalog()`` reads every Concept through the Neo4j driver and fails loud
(``ConceptCatalogError``) when there is no driver, the query fails, or the graph is empty or
inconsistent. There is no hardcoded fallback list. The catalog is cached for ``CATALOG_TTL_S``
seconds per process (``clear_catalog_cache()`` resets it).
"""
from __future__ import annotations

import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Iterator, Mapping

from src.mastery.store import AmbiguousConceptError, UnknownConceptError

CATALOG_TTL_S = 60.0


class ConceptCatalogError(RuntimeError):
    """The active concept catalog could not be read, or the graph's concepts are unusable."""


# Aliases and subtopics mapping to canonical KG concept IDs
CONCEPT_ALIASES: dict[str, str] = {
    # REST API Domain
    "put": "http-methods",
    "patch": "http-methods",
    "get": "http-methods",
    "post": "http-methods",
    "delete": "http-methods",
    "http-method": "http-methods",
    "http-methods": "http-methods",
    "idempotency": "http-methods",
    "restful-api-design": "resource-naming",
    "resource-naming": "resource-naming",
    "uri-design": "resource-naming",
    "naming": "resource-naming",
    "endpoint-naming": "resource-naming",
    "status-codes": "status-codes-and-errors",
    "status-codes-and-errors": "status-codes-and-errors",
    "error-handling": "status-codes-and-errors",
    "rfc-9457": "status-codes-and-errors",
    "401": "status-codes-and-errors",
    "403": "status-codes-and-errors",
    "payload-design": "request-response-design",
    "request-response-design": "request-response-design",
    "json-styling": "request-response-design",
    "monetary-values": "request-response-design",
    "money": "request-response-design",
    "pagination": "pagination-and-filtering",
    "pagination-and-filtering": "pagination-and-filtering",
    "cursor-pagination": "pagination-and-filtering",
    "offset-pagination": "pagination-and-filtering",
    "idempotency-keys": "idempotency-and-retries",
    "idempotency-and-retries": "idempotency-and-retries",
    "retries": "idempotency-and-retries",
    "caching": "caching-and-etags",
    "caching-and-etags": "caching-and-etags",
    "etags": "caching-and-etags",
    "optimistic-locking": "caching-and-etags",
    "long-running-jobs": "long-running-jobs",
    "webhooks": "long-running-jobs",
    "async-operations": "long-running-jobs",
    "api-security": "api-security",
    "jwt": "api-security",
    "auth": "api-security",
    "cors": "api-security",
    "bola": "api-security",
    "streaming": "ai-and-streaming-apis",
    "ai-and-streaming-apis": "ai-and-streaming-apis",
    "sse": "ai-and-streaming-apis",
    "api-architectures": "api-architectures",
    "graphql": "api-architectures",
    "grpc": "api-architectures",
    # OS Domain
    "architecture": "computer-architecture",
    "computer-architecture": "computer-architecture",
    "hardware": "computer-architecture",
    "cpu": "cpu-virtualization",
    "cpu-virtualization": "cpu-virtualization",
    "process": "processes",
    "processes": "processes",
    "fork": "processes",
    "thread": "threads",
    "threads": "threads",
    "concurrency": "concurrency",
    "concurrency-and-threads": "concurrency",
    "scheduler": "scheduling",
    "scheduling": "scheduling",
    "round-robin": "scheduling",
    "mlfq": "scheduling",
    "virtual-memory": "memory-virtualization",
    "memory-virtualization": "memory-virtualization",
    "memory": "memory-virtualization",
    "page": "paging",
    "pages": "paging",
    "paging": "paging",
    "tlb": "paging",
    "lock": "locks",
    "locks": "locks",
    "mutex": "locks",
    "spinlock": "locks",
    "persistence": "persistence",
    "persistent": "persistence",
    "file": "file-systems",
    "files": "file-systems",
    "file-system": "file-systems",
    "file-systems": "file-systems",
    "inode": "file-systems",
    "inodes": "file-systems",
    "data-integrity": "data-integrity",
    "integrity": "data-integrity",
    "checksum": "data-integrity",
    "checksums": "data-integrity",
    "raid": "data-integrity",
    # Deep Learning Domain
    "supervised-learning": "dl-supervised-setup",
    "supervised-setup": "dl-supervised-setup",
    "dl-supervised-setup": "dl-supervised-setup",
    "cost-functions": "dl-cost-functions",
    "loss-functions": "dl-cost-functions",
    "dl-cost-functions": "dl-cost-functions",
    "gradient-descent": "dl-gradient-descent",
    "sgd": "dl-gradient-descent",
    "dl-gradient-descent": "dl-gradient-descent",
    "activation-functions": "dl-activation-functions",
    "relu": "dl-activation-functions",
    "sigmoid": "dl-activation-functions",
    "dl-activation-functions": "dl-activation-functions",
    "multilayer-perceptrons": "dl-multilayer-perceptrons",
    "mlp": "dl-multilayer-perceptrons",
    "dl-multilayer-perceptrons": "dl-multilayer-perceptrons",
    "vectorization": "dl-vectorization",
    "batch-vectorization": "dl-vectorization",
    "dl-vectorization": "dl-vectorization",
    "backpropagation": "dl-backpropagation",
    "backprop": "dl-backpropagation",
    "dl-backpropagation": "dl-backpropagation",
    "regularization": "dl-regularization",
    "overfitting": "dl-regularization",
    "dl-regularization": "dl-regularization",
    # Database Systems Domain
    "relational-model": "db-relational-model",
    "relational-algebra": "db-relational-model",
    "db-relational-model": "db-relational-model",
    "storage-hierarchy": "db-storage-hierarchy",
    "db-storage-hierarchy": "db-storage-hierarchy",
    "page-layout": "db-page-layout",
    "slotted-page": "db-page-layout",
    "db-page-layout": "db-page-layout",
    "storage-models": "db-storage-models",
    "row-store": "db-storage-models",
    "column-store": "db-storage-models",
    "db-storage-models": "db-storage-models",
    "buffer-pool": "db-buffer-pool",
    "db-buffer-pool": "db-buffer-pool",
    "replacement-policies": "db-replacement-policies",
    "lru": "db-replacement-policies",
    "clock": "db-replacement-policies",
    "db-replacement-policies": "db-replacement-policies",
    "b-plus-trees": "db-b-plus-trees",
    "b-tree": "db-b-plus-trees",
    "bplus-trees": "db-b-plus-trees",
    "db-b-plus-trees": "db-b-plus-trees",
    "locks-and-latches": "db-locks-and-latches",
    "latches": "db-locks-and-latches",
    "db-locks-and-latches": "db-locks-and-latches",
    # Molecular Genetics Domain
    "central-dogma": "bio-central-dogma",
    "genetic-code": "bio-central-dogma",
    "bio-central-dogma": "bio-central-dogma",
    "prokaryotic-transcription": "bio-prokaryotic-transcription",
    "bio-prokaryotic-transcription": "bio-prokaryotic-transcription",
    "eukaryotic-transcription": "bio-eukaryotic-transcription",
    "rna-polymerase-ii": "bio-eukaryotic-transcription",
    "bio-eukaryotic-transcription": "bio-eukaryotic-transcription",
    "rna-processing": "bio-rna-processing",
    "pre-mrna-processing": "bio-rna-processing",
    "bio-rna-processing": "bio-rna-processing",
    "splicing": "bio-splicing",
    "spliceosome": "bio-splicing",
    "bio-splicing": "bio-splicing",
    "trna-activation": "bio-trna-activation",
    "trna": "bio-trna-activation",
    "aminoacyl-trna": "bio-trna-activation",
    "bio-trna-activation": "bio-trna-activation",
    "translation": "bio-translation",
    "ribosomal-translation": "bio-translation",
    "bio-translation": "bio-translation",
    "mutations": "bio-mutations",
    "genetic-mutations": "bio-mutations",
    "bio-mutations": "bio-mutations",
    # Computer Networks Domain
    "layering": "net-layering",
    "layered-architecture": "net-layering",
    "net-layering": "net-layering",
    "application-protocols": "net-application-protocols",
    "http-dns": "net-application-protocols",
    "net-application-protocols": "net-application-protocols",
    "udp-transport": "net-udp-transport",
    "udp": "net-udp-transport",
    "net-udp-transport": "net-udp-transport",
    "reliable-transfer": "net-reliable-transfer",
    "rdt": "net-reliable-transfer",
    "net-reliable-transfer": "net-reliable-transfer",
    "tcp-connection": "net-tcp-connection",
    "tcp-handshake": "net-tcp-connection",
    "net-tcp-connection": "net-tcp-connection",
    "tcp-flow-control": "net-tcp-flow-control",
    "flow-control": "net-tcp-flow-control",
    "net-tcp-flow-control": "net-tcp-flow-control",
    "tcp-congestion": "net-tcp-congestion",
    "congestion-control": "net-tcp-congestion",
    "net-tcp-congestion": "net-tcp-congestion",
    "network-security": "net-network-security",
    "tls": "net-network-security",
    "tls-cryptography": "net-network-security",
    "net-network-security": "net-network-security",
    # Quantum Computing Domain
    "qubits-superposition": "qc-qubits-superposition",
    "superposition": "qc-qubits-superposition",
    "qc-qubits-superposition": "qc-qubits-superposition",
    "measurement-collapse": "qc-measurement-collapse",
    "wavefunction-collapse": "qc-measurement-collapse",
    "qc-measurement-collapse": "qc-measurement-collapse",
    "single-qubit-gates": "qc-single-qubit-gates",
    "pauli-gates": "qc-single-qubit-gates",
    "hadamard": "qc-single-qubit-gates",
    "qc-single-qubit-gates": "qc-single-qubit-gates",
    "multi-qubit-systems": "qc-multi-qubit-systems",
    "tensor-products": "qc-multi-qubit-systems",
    "qc-multi-qubit-systems": "qc-multi-qubit-systems",
    "entanglement-bell": "qc-entanglement-bell",
    "bell-states": "qc-entanglement-bell",
    "entanglement": "qc-entanglement-bell",
    "qc-entanglement-bell": "qc-entanglement-bell",
    "controlled-gates": "qc-controlled-gates",
    "cnot": "qc-controlled-gates",
    "qc-controlled-gates": "qc-controlled-gates",
    "no-cloning": "qc-no-cloning",
    "no-cloning-theorem": "qc-no-cloning",
    "qc-no-cloning": "qc-no-cloning",
    "quantum-teleportation": "qc-quantum-teleportation",
    "teleportation": "qc-quantum-teleportation",
    "qc-quantum-teleportation": "qc-quantum-teleportation",
}


def normalize_concept_key(raw: str) -> str:
    """Canonical lookup key: NFKC, lower case, whitespace/underscores -> '-', other punctuation
    dropped, repeated '-' collapsed, leading/trailing '-' stripped."""
    text = unicodedata.normalize("NFKC", raw).strip().lower()
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"[^a-z0-9-]", "", text)
    return re.sub(r"-{2,}", "-", text).strip("-")


@dataclass(frozen=True)
class Concept:
    id: str
    name: str
    description: str


@dataclass(frozen=True)
class ConceptResolution:
    concept_id: str
    method: str          # "id" | "alias" | "name"
    raw: str


class ConceptCatalog:
    """The concepts of the active curriculum graph, with strict resolution."""

    def __init__(self, concepts: Iterable[Concept]):
        ordered = sorted(concepts, key=lambda c: c.id)
        if not ordered:
            raise ConceptCatalogError("the curriculum graph has no Concept nodes; nothing can be diagnosed")
        self._by_id: dict[str, Concept] = {}
        self._id_keys: dict[str, list[str]] = {}
        self._name_keys: dict[str, list[str]] = {}
        for c in ordered:
            if c.id in self._by_id:
                raise ConceptCatalogError(f"duplicate Concept id {c.id!r} in the graph")
            self._by_id[c.id] = c
            self._id_keys.setdefault(normalize_concept_key(c.id), []).append(c.id)
            name_key = normalize_concept_key(c.name) if c.name else ""
            if name_key:
                self._name_keys.setdefault(name_key, []).append(c.id)
        self.concepts: tuple[Concept, ...] = tuple(ordered)

    @classmethod
    def from_rows(cls, rows: Iterable[Mapping[str, Any]]) -> "ConceptCatalog":
        """Rows with ``id``, ``name`` and ``description`` (or ``desc``). Ids must be non-empty strings."""
        concepts = []
        for row in rows:
            cid = row["id"]
            if not isinstance(cid, str) or not cid.strip() or cid != cid.strip():
                raise ConceptCatalogError(f"Concept has an unusable id {cid!r}")
            name = row.get("name")
            if name is not None and not isinstance(name, str):
                raise ConceptCatalogError(f"Concept {cid!r} has a non-string name {name!r}")
            desc = row.get("description", row.get("desc"))
            concepts.append(Concept(cid, name or "", desc if isinstance(desc, str) else ""))
        return cls(concepts)

    def __len__(self) -> int:
        return len(self.concepts)

    def __iter__(self) -> Iterator[Concept]:
        return iter(self.concepts)

    def __contains__(self, concept_id: object) -> bool:
        return concept_id in self._by_id

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(c.id for c in self.concepts)

    def resolve(self, raw: Any, aliases: Mapping[str, str] = CONCEPT_ALIASES) -> ConceptResolution:
        """Resolve an LLM-supplied concept reference; see the module docstring for the rules."""
        if not isinstance(raw, str):
            raise UnknownConceptError(f"no Concept matches a non-string concept id ({type(raw).__name__} {raw!r}); "
                                      f"mastery not recorded")
        key = normalize_concept_key(raw)
        if not key:
            raise UnknownConceptError(f"no Concept matches the empty concept id {raw!r}; mastery not recorded")
        ids = self._id_keys.get(key)
        if ids:
            if len(ids) > 1:
                raise AmbiguousConceptError(f"{raw!r} matches the ids of {len(ids)} concepts {ids}; mastery not recorded")
            return ConceptResolution(ids[0], "id", raw)
        target = aliases.get(key)
        if target is not None and target in self._by_id:
            return ConceptResolution(target, "alias", raw)
        names = self._name_keys.get(key)
        if names:
            if len(names) > 1:
                raise AmbiguousConceptError(f"{raw!r} matches the names of {len(names)} concepts {names}; "
                                            f"mastery not recorded")
            return ConceptResolution(names[0], "name", raw)
        if target is not None:
            # An alias of a curriculum that is not loaded never stands in for a loaded concept.
            raise UnknownConceptError(f"no Concept matches {raw!r}: it is an alias of {target!r}, which is not in the "
                                      f"active curriculum graph; mastery not recorded")
        raise UnknownConceptError(f"no Concept has id, alias or name {raw!r} in the active curriculum "
                                  f"({len(self)} concepts); mastery not recorded")

    def resolve_id(self, raw: Any) -> str:
        return self.resolve(raw).concept_id


def resolve_concept_id(raw: Any, catalog: ConceptCatalog) -> str:
    return catalog.resolve_id(raw)


# --------------------------------------------------------------------------- #
# Loading (fail loud) and the per-process TTL cache
# --------------------------------------------------------------------------- #

Q_CATALOG = """// concepts:catalog
MATCH (c:Concept)
RETURN c.id AS id, c.name AS name, c.description AS description
ORDER BY id"""


def _read_rows(tx) -> list[dict[str, Any]]:
    return [{"id": r["id"], "name": r["name"], "description": r["description"]} for r in tx.run(Q_CATALOG)]


def load_catalog(conn: Any, *, database: str | None = None) -> ConceptCatalog:
    """Read every Concept through ``conn.driver``. Never falls back to a built-in list."""
    driver = getattr(conn, "driver", None)
    if driver is None:
        raise ConceptCatalogError("no Neo4j driver (connection failed or closed); cannot read the concept catalog")
    session_kwargs = {"database": database} if database else {}
    try:
        with driver.session(**session_kwargs) as session:
            rows = session.execute_read(_read_rows)
    except Exception as exc:  # noqa: BLE001 - re-raised with context, never swallowed
        raise ConceptCatalogError(f"reading the concept catalog failed: {type(exc).__name__}: {exc}") from exc
    return ConceptCatalog.from_rows(rows)


_cache_lock = threading.Lock()
_cache: tuple[float, ConceptCatalog] | None = None


def clear_catalog_cache() -> None:
    global _cache
    with _cache_lock:
        _cache = None


def get_active_catalog(*, ttl_s: float = CATALOG_TTL_S, clock: Callable[[], float] = time.monotonic) -> ConceptCatalog:
    """The active catalog, re-read from Neo4j at most every ``ttl_s`` seconds."""
    global _cache
    with _cache_lock:
        if _cache is not None and clock() - _cache[0] < ttl_s:
            return _cache[1]
    from src.agents import tools  # deferred: tools pulls in the retrieval stack

    with tools._managed_connection() as conn:
        catalog = load_catalog(conn)
    with _cache_lock:
        _cache = (clock(), catalog)
    return catalog
