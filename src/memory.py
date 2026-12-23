"""Bounded rolling persona memory store persisted to JSON."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .models import PersonaProfile

MAX_RECENT_PERSONAS = 15


class PersonaMemoryStore:
    """Persists completed submission count and the last N persona summaries."""

    def __init__(self, path: Path, max_recent: int = MAX_RECENT_PERSONAS) -> None:
        if max_recent < 1:
            raise ValueError("max_recent must be at least 1.")
        self.path = path
        self.max_recent = max_recent

    def initialize(self) -> None:
        """Create the memory file with an empty initial state if it does not exist."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self._atomic_write({"total_completed": 0, "recent_personas": []})

    def load(self) -> dict[str, Any]:
        """Load and validate the current memory state from disk."""
        self.initialize()
        raw_text = self.path.read_text(encoding="utf-8")
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Corrupted persona memory JSON at '{self.path}': {exc}") from exc

        if not isinstance(data, dict):
            raise ValueError(f"Persona memory at '{self.path}' must be a JSON object.")

        total_completed = data.get("total_completed", 0)
        recent_personas = data.get("recent_personas", [])

        if not isinstance(total_completed, int) or total_completed < 0:
            raise ValueError(f"Invalid 'total_completed' value in '{self.path}': {total_completed!r}")
        if not isinstance(recent_personas, list):
            raise ValueError(f"Invalid 'recent_personas' value in '{self.path}': expected a list.")

        return {
            "total_completed": total_completed,
            "recent_personas": recent_personas[-self.max_recent :],
        }

    def get_recent_personas(self) -> list[dict[str, str]]:
        """Return the bounded list of most recent persona summaries."""
        state = self.load()
        return list(state["recent_personas"])

    def commit_persona(self, persona: PersonaProfile) -> dict[str, Any]:
        """Record a successfully submitted persona and enforce the rolling cap.

        Call this method ONLY after a confirmed form submission.
        """
        state = self.load()
        entry: dict[str, str] = {
            "id": persona.id.strip(),
            "archetype": persona.archetype.strip(),
            "sentiment_bias": persona.sentiment_bias.strip(),
            "sample_phrase": persona.sample_phrase.strip(),
        }
        updated_recent = [*state["recent_personas"], entry][-self.max_recent :]
        updated_state: dict[str, Any] = {
            "total_completed": state["total_completed"] + 1,
            "recent_personas": updated_recent,
        }
        self._atomic_write(updated_state)
        return updated_state

    def _atomic_write(self, payload: dict[str, Any]) -> None:
        """Write JSON atomically via a sibling temp file to prevent corruption."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        fd, temp_name = tempfile.mkstemp(
            dir=str(self.path.parent),
            prefix=f".{self.path.stem}_",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
            os.replace(temp_name, self.path)
        except Exception:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
            raise
