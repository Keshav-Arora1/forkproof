"""Offline text embeddings with no model download and no API key.

Signed feature hashing over word tokens and character trigrams. The vectors
are good enough to reproduce the failure FORKPROOF guards against: two
metric definitions with near-identical wording land next to each other even
when their semantics differ. If ``sentence-transformers`` is installed and
``FORKPROOF_EMBEDDER=st`` is set, that model is used instead.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
from functools import lru_cache
from typing import List

from .schema import VECTOR_DIMENSIONS

_WORD = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> List[str]:
    text = text.lower().replace("_", " ")
    words = _WORD.findall(text)
    grams = []
    for w in words:
        padded = f"#{w}#"
        grams.extend(padded[i : i + 3] for i in range(len(padded) - 2))
    return [f"w:{w}" for w in words] + [f"g:{g}" for g in grams]


def _hash_embed(text: str, dims: int) -> List[float]:
    vec = [0.0] * dims
    for tok in _tokens(text):
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dims
        sign = 1.0 if digest[4] & 1 else -1.0
        weight = 2.0 if tok.startswith("w:") else 1.0
        vec[idx] += sign * weight
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


@lru_cache(maxsize=1)
def _st_model():
    from sentence_transformers import SentenceTransformer  # type: ignore

    return SentenceTransformer(os.environ.get("FORKPROOF_ST_MODEL", "all-MiniLM-L6-v2"))


def embed(text: str, dims: int = VECTOR_DIMENSIONS) -> List[float]:
    if os.environ.get("FORKPROOF_EMBEDDER") == "st":
        return list(map(float, _st_model().encode(text, normalize_embeddings=True)))
    return _hash_embed(text, dims)


def raw_cosine(a: List[float], b: List[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


def relate_score_to_raw_cosine(score: float) -> float:
    """Relate rescales cosine to [0, 1] as (1 + cos) / 2."""
    return 2.0 * score - 1.0
