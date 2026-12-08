"""Abstract base class for music search providers."""

from __future__ import annotations

from abc import ABC, abstractmethod

from src.models import Track


class MusicProvider(ABC):
    name: str

    @abstractmethod
    async def search(self, query: str, limit: int = 24) -> list[Track]:
        """Search for tracks matching a free-form query."""
