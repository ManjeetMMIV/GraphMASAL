"""
Reproducible evaluation infrastructure for GraphMASAL / KgMASAL.

- ``eval.config``: seeds, model names, paths, pricing, run configuration, common CLI flags.
- ``eval.cache``: disk-backed SHA-256 JSON cache for LLM (LangChain global cache) and RAGAS calls.
- ``eval.logger``: per-sample JSONL artifacts plus token/cost tracking and run summaries.

Import submodules explicitly (``from eval import config``). Do not ``import eval``
bare, because that name would shadow the built-in ``eval()`` in the importing module.
"""
