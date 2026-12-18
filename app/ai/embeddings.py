"""Sentence embeddings for semantic duplicate detection (stored in pgvector).

* `fastembed`: a multilingual ONNX model (paraphrase-multilingual-MiniLM-L12-v2, 384 dims) that
  maps English and Arabic descriptions of the same problem close together. Runs on CPU in a
  worker thread; downloaded on first use (~220 MB).
* `hash`: a deterministic feature-hashing embedder (words + character trigrams). No model, no
  network: used by tests and CI, and as a light fallback on tiny instances. Lexical only.

Each ticket stores the model name next to its vector, and similarity search only compares vectors
from the same model, so switching providers never mixes incompatible spaces.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import math
import os
import re
import threading
import unicodedata
from pathlib import Path
from typing import Any, Protocol

from app.core.logging import get_logger

log = get_logger(__name__)

EMBEDDING_DIM = 384

_ARABIC_DIACRITICS = re.compile(r"[ً-ٰٟـ]")
_WORD = re.compile(r"\w+", re.UNICODE)
_STOPWORDS = frozenset(
    (
        "the",
        "a",
        "an",
        "is",
        "are",
        "was",
        "in",
        "on",
        "at",
        "of",
        "to",
        "and",
        "or",
        "my",
        "our",
        "it",
        "its",
        "this",
        "that",
        "there",
        "with",
        "for",
        "from",
        "be",
        "been",
        "has",
        "have",
        "please",
        "not",
        "no",
        "very",
        "since",
        "also",
        "again",
        "still",
        "من",
        "في",
        "على",
        "عن",
        "الى",
        "إلى",
        "و",
        "يا",
        "هذا",
        "هذه",
    )
)


def normalize_text(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).lower()
    value = _ARABIC_DIACRITICS.sub("", value)
    return value.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا").replace("ة", "ه").replace("ى", "ي")


class Embedder(Protocol):
    model_name: str
    duplicate_threshold: float

    @property
    def ready(self) -> bool: ...

    async def warm_up(self) -> None: ...

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class HashEmbedder:
    model_name = "hash-v1"
    duplicate_threshold = 0.55

    @property
    def ready(self) -> bool:
        return True

    async def warm_up(self) -> None:
        return None

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_one(text) for text in texts]

    def embed_one(self, text: str) -> list[float]:
        vector = [0.0] * EMBEDDING_DIM
        words = [w for w in _WORD.findall(normalize_text(text)) if w not in _STOPWORDS]
        features: list[tuple[str, float]] = [(f"w:{w}", 1.0) for w in words]
        features += [(f"b:{a}_{b}", 0.6) for a, b in itertools.pairwise(words)]
        for word in words:
            padded = f"^{word}$"
            features += [(f"c:{padded[i : i + 3]}", 0.35) for i in range(max(len(padded) - 2, 1))]
        for feature, weight in features:
            digest = int.from_bytes(hashlib.blake2b(feature.encode(), digest_size=8).digest(), "big")
            index = digest % EMBEDDING_DIM
            sign = 1.0 if (digest >> 63) & 1 else -1.0
            vector[index] += sign * weight
        norm = math.sqrt(sum(v * v for v in vector))
        return [v / norm for v in vector] if norm else vector


class FastEmbedder:
    # Calibrated on paraphrase pairs (EN/EN and EN/AR duplicates score 0.81-0.98; different faults
    # in the same category and place score up to ~0.75).
    duplicate_threshold = 0.78

    def __init__(self, model_name: str, cache_dir: str | None = None) -> None:
        self.model_name = model_name
        self._cache_dir = cache_dir
        self._model: Any = None
        self._lock = threading.Lock()

    @property
    def ready(self) -> bool:
        return self._model is not None

    def _load(self) -> None:
        with self._lock:
            if self._model is not None:
                return
            os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
            from fastembed import TextEmbedding

            if self._cache_dir:
                Path(self._cache_dir).mkdir(parents=True, exist_ok=True)
            log.info("embedding_model_loading", model=self.model_name)
            self._model = TextEmbedding(model_name=self.model_name, cache_dir=self._cache_dir)
            log.info("embedding_model_ready", model=self.model_name)

    async def warm_up(self) -> None:
        await asyncio.to_thread(self._load)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if self._model is None:
            await self.warm_up()

        def _run() -> list[list[float]]:
            return [[float(x) for x in vector] for vector in self._model.embed(texts)]

        return await asyncio.to_thread(_run)


def build_embedder(provider: str, model_name: str, cache_dir: str | None = None) -> Embedder:
    if provider == "fastembed":
        return FastEmbedder(model_name, cache_dir)
    return HashEmbedder()


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0
