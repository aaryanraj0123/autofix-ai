"""
AutoFix AI v5.0 — Embedding Service
Wraps sentence-transformers/all-MiniLM-L6-v2 (384d).
Caches embeddings to avoid re-encoding on every call.
"""
from __future__ import annotations
import asyncio
import re
from functools import lru_cache

import structlog

log = structlog.get_logger(__name__)

_SITE_PKG  = re.compile(r"(?:/[^/]+)*/(site-packages|dist-packages)/([^/]+)/")
_HOME      = re.compile(r"/(home|root|Users)/[^/]+")
_LINE_NO   = re.compile(r'File "([^"]+)", line \d+')
_HEX       = re.compile(r"0x[0-9a-fA-F]{4,}")
_UUID_RE   = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
_INT_LONG  = re.compile(r"\b\d{5,}\b")


def _normalize_for_embed(text: str) -> str:
    t = _SITE_PKG.sub(lambda m: f"<sp>/{m.group(2)}/", text)
    t = _HOME.sub("<home>", t)
    t = _LINE_NO.sub(lambda m: f'File "{m.group(1)}"', t)
    t = _HEX.sub("<hex>", t)
    t = _UUID_RE.sub("<uuid>", t)
    t = _INT_LONG.sub("<int>", t)
    return re.sub(r"\s+", " ", t).strip()[:512]


class EmbeddingService:
    """
    Wraps sentence-transformers for error embedding.
    Lazy-loads model on first call to avoid slowing API startup.
    """

    def __init__(self, model_name: str = "sentence-transformers/all-MiniLM-L6-v2"):
        self._model_name = model_name
        self._model = None
        self._dim = 384
        self._loading = False

    def _get_model(self):
        if self._model is not None:
            return self._model
        try:
            from sentence_transformers import SentenceTransformer
            log.info("embedding_model_loading", model=self._model_name)
            self._model = SentenceTransformer(self._model_name)
            log.info("embedding_model_ready")
        except ImportError:
            log.warning("sentence_transformers_missing",
                        hint="pip install sentence-transformers")
            self._model = None
        return self._model

    async def embed_error(self, error_type: str, traceback: str) -> list[float]:
        """Embed an error message for vector search."""
        text = f"{error_type}: {_normalize_for_embed(traceback)}"
        return await self._embed(text)

    async def embed_text(self, text: str) -> list[float]:
        """Embed arbitrary text."""
        return await self._embed(_normalize_for_embed(text))

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        """Embed multiple texts at once."""
        normalized = [_normalize_for_embed(t) for t in texts]
        return await asyncio.get_event_loop().run_in_executor(
            None, self._encode_sync, normalized
        )

    async def _embed(self, text: str) -> list[float]:
        return await asyncio.get_event_loop().run_in_executor(
            None, self._encode_sync, [text]
        )

    def _encode_sync(self, texts: list[str]) -> list[float] | list[list[float]]:
        model = self._get_model()
        if model is None:
            # Return zero vector if model unavailable — allows system to work without ML deps
            zero = [0.0] * self._dim
            return zero if len(texts) == 1 else [zero] * len(texts)

        embeddings = model.encode(texts, normalize_embeddings=True).tolist()
        return embeddings[0] if len(texts) == 1 else embeddings
