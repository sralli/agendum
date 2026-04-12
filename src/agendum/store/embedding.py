"""Lazy singleton FastEmbed wrapper. Never loaded on import or server start."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    pass  # keep TYPE_CHECKING block for future use


class EmbeddingModel:
    """Lazy singleton FastEmbed wrapper. Never loaded on import or server start."""

    _instance: EmbeddingModel | None = None

    def __init__(self, model) -> None:
        self._model = model

    @classmethod
    def get(cls) -> EmbeddingModel | None:
        """Returns None if fastembed not installed. Lazy-loads on first call."""
        if cls._instance is None:
            try:
                from fastembed import TextEmbedding

                cls._instance = cls(TextEmbedding("BAAI/bge-small-en-v1.5"))
            except ImportError:
                return None
        return cls._instance

    def encode(self, text: str) -> list[float]:
        embeddings = self._model.embed([text])
        return next(embeddings).tolist()

    @classmethod
    def reset(cls) -> None:
        """For testing: reset singleton so next get() re-probes import."""
        cls._instance = None
