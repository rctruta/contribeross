"""Deterministic, zero-dependency local embeddings for Relate VECTOR indexes.

Computes L2-normalized FLOAT32 feature-hashing vectors combining word tokens,
word bigrams, path segments, and character 4-grams using SHA-256. Runs offline
in <0.1 ms per document with zero API keys or external model weights, so every
Relate `.rl` snapshot works reproducibly anywhere.
"""

from __future__ import annotations

import hashlib
import math
import re

EMBEDDING_DIM = 256

_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "when",
        "where",
        "have",
        "has",
        "are",
        "was",
        "were",
        "not",
        "but",
        "can",
        "all",
        "any",
        "use",
        "using",
        "add",
        "fix",
        "update",
        "via",
    }
)


def _hash_slot(feature: str, dim: int) -> tuple[int, float]:
    raw_bytes = hashlib.sha256(feature.encode("utf-8")).digest()
    slot = int.from_bytes(raw_bytes[:4], "little") % dim
    sign = -1.0 if (raw_bytes[4] & 1) else 1.0
    return slot, sign


def embed_text(text: str, dim: int = EMBEDDING_DIM) -> list[float]:
    """Return a deterministic L2-normalized embedding vector of length `dim`."""
    vec = [0.0] * dim
    lowered = text.lower().strip()
    if not lowered:
        vec[0] = 1.0
        return vec

    tokens = [t for t in _TOKEN_RE.findall(lowered) if len(t) >= 2 and t not in _STOPWORDS]
    if not tokens:
        tokens = _TOKEN_RE.findall(lowered)
    if not tokens:
        vec[0] = 1.0
        return vec

    # 1. Word unigrams (highest weight)
    for tok in tokens:
        slot, sign = _hash_slot(f"w:{tok}", dim)
        vec[slot] += sign * 2.0
        # Sub-word 4-grams capture camelCase / snake_case / filename stems
        if len(tok) >= 5:
            for i in range(len(tok) - 3):
                g_slot, g_sign = _hash_slot(f"c:{tok[i : i + 4]}", dim)
                vec[g_slot] += g_sign * 0.5

    # 2. Word bigrams (captures multi-word concepts like "checks write" or "rustdoc trim")
    for a, b in zip(tokens, tokens[1:], strict=False):
        slot, sign = _hash_slot(f"b:{a}_{b}", dim)
        vec[slot] += sign * 1.5

    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        vec[0] = 1.0
        return vec
    return [round(v / norm, 6) for v in vec]
