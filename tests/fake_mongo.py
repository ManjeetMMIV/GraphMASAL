"""A tiny in-memory stand-in for the pymongo calls ``src/courses/store.py`` makes (equality and ``$in``
filters, ``$set``/``$setOnInsert`` updates, upsert, projection by exclusion of ``_id`` with dotted-field
inclusion, sort)."""
from __future__ import annotations

import copy
import itertools
from types import SimpleNamespace

_ids = itertools.count(1)


def _match(doc, flt):
    for k, v in (flt or {}).items():
        if isinstance(v, dict) and "$in" in v:
            if doc.get(k) not in v["$in"]:
                return False
        elif doc.get(k) != v:
            return False
    return True


def _copy_path(src, dst, path):
    """Copy ``a.b.c`` from ``src`` into ``dst`` like a pymongo inclusion projection (missing parts skipped)."""
    head, _, rest = path.partition(".")
    if head not in src:
        return
    if not rest:
        dst[head] = src[head]
    elif isinstance(src[head], dict):
        _copy_path(src[head], dst.setdefault(head, {}), rest)


def _project(doc, projection):
    out = copy.deepcopy(doc)
    if projection and projection.get("_id") == 0:
        out.pop("_id", None)
        keep = [k for k, v in projection.items() if v == 1]
        if keep:
            projected = {}
            for k in keep:
                _copy_path(out, projected, k)
            out = projected
    return out


class Cursor(list):
    def sort(self, key, direction=1):
        if isinstance(key, list):
            key, direction = key[0]
        return Cursor(sorted(self, key=lambda d: str(d.get(key) or ""), reverse=direction == -1))

    def limit(self, n):
        return Cursor(self[:n])


class FakeCollection:
    def __init__(self):
        self.docs = []
        self.indexes = []

    def create_index(self, keys, **kw):
        self.indexes.append((keys, kw))

    def insert_one(self, doc):
        doc.setdefault("_id", next(_ids))
        self.docs.append(copy.deepcopy(doc))
        return SimpleNamespace(inserted_id=doc["_id"])

    def find(self, flt=None, projection=None):
        return Cursor(_project(d, projection) for d in self.docs if _match(d, flt))

    def find_one(self, flt=None, projection=None):
        found = self.find(flt, projection)
        return found[0] if found else None

    def _apply(self, doc, update, inserting):
        doc.update(copy.deepcopy(update.get("$set", {})))
        if inserting:
            doc.update(copy.deepcopy(update.get("$setOnInsert", {})))

    def update_one(self, flt, update, upsert=False):
        for d in self.docs:
            if _match(d, flt):
                self._apply(d, update, False)
                return SimpleNamespace(matched_count=1, upserted_id=None)
        if upsert:
            doc = {k: v for k, v in flt.items() if not isinstance(v, dict)}
            self._apply(doc, update, True)
            res = self.insert_one(doc)
            return SimpleNamespace(matched_count=0, upserted_id=res.inserted_id)
        return SimpleNamespace(matched_count=0, upserted_id=None)

    def update_many(self, flt, update):
        n = 0
        for d in self.docs:
            if _match(d, flt):
                self._apply(d, update, False)
                n += 1
        return SimpleNamespace(matched_count=n)

    def delete_one(self, flt):
        for i, d in enumerate(self.docs):
            if _match(d, flt):
                del self.docs[i]
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    def delete_many(self, flt):
        before = len(self.docs)
        self.docs = [d for d in self.docs if not _match(d, flt)]
        return SimpleNamespace(deleted_count=before - len(self.docs))


class FakeDB:
    def __init__(self):
        self._colls = {}

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return self._colls.setdefault(name, FakeCollection())

    __getitem__ = __getattr__


def install(monkeypatch):
    """Point the course store (and qa_store) at a fresh FakeDB and in-memory GridFS; returns the db (``db.files``)."""
    import src.storage.qa_store as qa_store
    from src.courses import store

    db = FakeDB()
    db.files = {}
    monkeypatch.setattr(store, "_db", lambda: db)
    monkeypatch.setattr(qa_store, "_get_db", lambda: db)   # sessions read through qa_store too

    def put_file(name, data, content_type):
        fid = f"gfs-{next(_ids)}"
        db.files[fid] = data
        return fid

    monkeypatch.setattr(store, "put_file", put_file)
    monkeypatch.setattr(store, "read_file", lambda fid: db.files[fid])
    monkeypatch.setattr(store, "delete_file", lambda fid: db.files.pop(fid, None))
    return db
