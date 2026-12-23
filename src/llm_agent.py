"""Gemini API client for generating varied, schema-valid synthetic personas."""

from __future__ import annotations

import json
import os
import random
import re
import time

from google import genai
from google.genai import types

from .models import (
    AnswerItem,
    FormSchema,
    SubmissionPayload,
    validate_submission_against_schema,
)

TONE_HINTS: tuple[str, ...] = (
    "concise and mildly skeptical",
    "casual and upbeat",
    "neutral and analytical",
    "hurried and direct",
    "thoughtful with balanced caveats",
    "pragmatic and detail-oriented",
    "candid and slightly critical",
    "warm and constructive",
)

SYSTEM_INSTRUCTION = (
    "You generate realistic, internally consistent synthetic survey responses for QA and pipeline testing. "
    "Each persona must feel like a distinct real person with coherent age, background, occupation, habits, and attitudes. "
    "Vary occupations, viewpoints, regions, and answer patterns across runs. "
    "Keep multi-item Likert/grid sections internally consistent around the persona's underlying attitude "
    "(with natural slight variation across related items — never robotic straight-lining and never contradictory). "
    "Avoid clichés, marketing speak, and repetition of recent personas. "
    "Follow the provided JSON schema strictly and match option strings character-for-character."
)

_API_KEY_PATTERN = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")
_TRANSIENT_MARKERS = ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "500", "INTERNAL", "DEADLINE_EXCEEDED")


def _is_transient_api_error(exc: Exception) -> bool:
    """Return True for temporary Gemini API capacity/rate errors worth retrying."""
    text = str(exc).upper()
    return any(marker in text for marker in _TRANSIENT_MARKERS)


def get_gemini_api_key() -> str:
    """Read GEMINI_API_KEY (or fallback GOOGLE_API_KEY) from environment."""
    api_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not api_key or api_key == "your_gemini_api_key_here":
        raise RuntimeError(
            "Missing Gemini API key. Set GEMINI_API_KEY (or GOOGLE_API_KEY) in your "
            "environment or .env file before running."
        )
    return api_key


def select_tone_hint(run_index: int) -> str:
    """Deterministically rotate through TONE_HINTS based on the 1-based run index."""
    if run_index < 1:
        raise ValueError("run_index must be >= 1.")
    return TONE_HINTS[(run_index - 1) % len(TONE_HINTS)]


def sanitize_error_message(message: str, max_length: int = 500) -> str:
    """Collapse whitespace, redact secret-like tokens, and truncate error text for CSV logs."""
    cleaned = re.sub(r"\s+", " ", message).strip()
    cleaned = _API_KEY_PATTERN.sub("[REDACTED_KEY]", cleaned)

    for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        secret = (os.getenv(env_name) or "").strip()
        if secret and len(secret) >= 8:
            cleaned = cleaned.replace(secret, "[REDACTED_KEY]")

    if len(cleaned) > max_length:
        return cleaned[: max_length - 3] + "..."
    return cleaned


class PersonaGenerator:
    """Generates and validates structured form submissions using Gemini."""

    def __init__(
        self,
        model: str = "gemini-3.5-flash-lite",
        temperature: float = 0.9,
        api_key: str | None = None,
    ) -> None:
        resolved_key = (api_key or get_gemini_api_key()).strip()
        if not resolved_key:
            raise RuntimeError("Missing Gemini API key.")
        self.model = model
        self.temperature = temperature
        self.client = genai.Client(api_key=resolved_key)

    def generate_submission(
        self,
        run_index: int,
        schema: FormSchema,
        recent_personas: list[dict[str, str]],
    ) -> tuple[SubmissionPayload, dict[str, AnswerItem], str]:
        """Generate a synthetic submission and validate it against `schema`.

        Returns `(payload, validated_answers_by_id, tone_hint)`.
        """
        tone_hint = select_tone_hint(run_index)
        prompt = self._build_prompt(
            run_index=run_index,
            schema=schema,
            recent_personas=recent_personas,
            tone_hint=tone_hint,
        )

        response = self._call_gemini_with_retry(prompt)

        payload = self._parse_response(response)
        if not payload.persona.id.strip():
            payload.persona.id = f"persona_{run_index:04d}"
        if not payload.persona.tone_hint.strip():
            payload.persona.tone_hint = tone_hint

        self._canonicalize_prefixed_options(payload, schema)
        answers_by_id = validate_submission_against_schema(payload, schema)
        return payload, answers_by_id, tone_hint

    @staticmethod
    def _canonicalize_prefixed_options(payload: SubmissionPayload, schema: FormSchema) -> None:
        """Restore literal leading '- ' prefixes if Gemini strips them from form option strings."""
        options_by_id = {q.id: q.options for q in schema.questions if q.options}
        for item in payload.answers:
            allowed = options_by_id.get(item.question_id)
            if not allowed:
                continue
            allowed_set = set(allowed)

            if item.question_type in {"radio", "dropdown", "grid_radio"} and isinstance(item.text_value, str):
                if item.text_value not in allowed_set and f"- {item.text_value}" in allowed_set:
                    item.text_value = f"- {item.text_value}"
            elif item.question_type in {"checkbox", "grid_checkbox"} and isinstance(item.list_value, list):
                fixed: list[str] = []
                seen: set[str] = set()
                for opt in item.list_value:
                    candidate = opt
                    if opt not in allowed_set and f"- {opt}" in allowed_set:
                        candidate = f"- {opt}"
                    if candidate not in seen:
                        fixed.append(candidate)
                        seen.add(candidate)
                item.list_value = fixed

    def _call_gemini_with_retry(
        self,
        prompt: str,
        max_attempts: int = 4,
        base_delay_seconds: float = 2.0,
    ) -> object:
        """Call Gemini with short exponential backoff for transient 429/500/503 errors."""
        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                return self.client.models.generate_content(
                    model=self.model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_INSTRUCTION,
                        temperature=self.temperature,
                        response_mime_type="application/json",
                        response_schema=SubmissionPayload,
                    ),
                )
            except Exception as exc:
                last_exc = exc
                if attempt >= max_attempts or not _is_transient_api_error(exc):
                    raise
                delay = base_delay_seconds * (2 ** (attempt - 1))
                print(
                    f"[WARN] Transient Gemini API error on attempt {attempt}/{max_attempts}: "
                    f"{sanitize_error_message(str(exc), max_length=160)}. Retrying in {delay:.0f}s..."
                )
                time.sleep(delay)

        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _pick_target_occupation(schema: FormSchema, recent_personas: list[dict[str, str]]) -> str | None:
        """Randomly select an occupation/role option from the schema while reducing repetition."""
        occupation_q = next(
            (
                q
                for q in schema.questions
                if q.type == "radio"
                and q.options
                and any(k in q.id.lower() or k in q.label.lower() for k in ("occupation", "job", "profession"))
            ),
            None,
        )
        if occupation_q is None or not occupation_q.options:
            return None

        recent_text = " ".join(
            f"{p.get('archetype', '')} {p.get('sample_phrase', '')}".lower()
            for p in recent_personas[-6:]
        )
        fresh = [opt for opt in occupation_q.options if opt.lower().split("/")[0].strip() not in recent_text]
        return random.choice(fresh if fresh else occupation_q.options)

    @staticmethod
    def _build_prompt(
        run_index: int,
        schema: FormSchema,
        recent_personas: list[dict[str, str]],
        tone_hint: str,
    ) -> str:
        """Assemble the structured generation prompt with anti-repetition context."""
        persona_id = f"persona_{run_index:04d}"
        target_occupation = PersonaGenerator._pick_target_occupation(schema, recent_personas)
        questions_json = json.dumps(
            [q.model_dump(exclude_none=True) for q in schema.questions],
            indent=2,
            ensure_ascii=False,
        )
        recent_json = json.dumps(recent_personas, indent=2, ensure_ascii=False)

        occupation_block = ""
        if target_occupation:
            occupation_block = (
                f"Assigned Occupation/Role Profile: {target_occupation}\n"
                "Align age, habits, spending, exposure, and familiarity realistically with this role. "
                f"Include '{target_occupation}' inside persona.archetype so future runs rotate away from it.\n\n"
            )

        return (
            f"Create one unique synthetic QA persona and complete the Google Form below.\n\n"
            f"Run Index: {run_index}\n"
            f"Required persona.id: {persona_id}\n"
            f"Assigned tone_hint: {tone_hint}\n"
            f"Form Title: {schema.form_title}\n\n"
            f"{occupation_block}"
            f"Recent Personas (DO NOT repeat their archetypes, viewpoints, openings, or sample phrases):\n"
            f"{recent_json}\n\n"
            f"Form Schema Questions:\n"
            f"{questions_json}\n\n"
            f"Answer Rules:\n"
            f"1. Include an AnswerItem for every question in the schema with exact question_id, "
            f"question_label (use the question's `label`), and question_type.\n"
            f"2. For short_text, paragraph, date, radio, dropdown, grid_radio, and scale: populate text_value and leave list_value null.\n"
            f"3. For date: format text_value strictly as YYYY-MM-DD (e.g., '1997-08-14').\n"
            f"4. For checkbox and grid_checkbox: populate list_value with exact option strings (no duplicates) "
            f"respecting min_select and max_select when provided, and leave text_value null.\n"
            f"5. For radio, dropdown, and grid_radio: text_value MUST exactly match one string from options.\n"
            f"6. For scale: text_value MUST be an integer string within [scale_min, scale_max].\n"
            f"7. Ensure strong persona realism and construct-level internal consistency:\n"
            f"   - Demographic fields (age, location, role, experience) and behavioral answers must match each other realistically.\n"
            f"   - For multi-item Likert/grid sections, keep items within each section coherent with the persona's underlying stance, "
            f"allowing natural slight variation across related items (avoid contradictory extremes and avoid identical straight-lining).\n"
            f"   - Cross-section attitudes, familiarity, and ratings must stay logically aligned.\n"
            f"8. Make persona.sample_phrase a short distinctive phrase (3-7 words) capturing this persona's viewpoint.\n"
        )

    @staticmethod
    def _parse_response(response: object) -> SubmissionPayload:
        """Extract and validate a `SubmissionPayload` from a Gemini API response."""
        parsed = getattr(response, "parsed", None)
        if isinstance(parsed, SubmissionPayload):
            return parsed
        if isinstance(parsed, dict):
            return SubmissionPayload.model_validate(parsed)

        raw_text = getattr(response, "text", None)
        if not raw_text or not isinstance(raw_text, str):
            raise ValueError("Gemini API returned an empty response with no JSON text.")

        try:
            return SubmissionPayload.model_validate_json(raw_text)
        except Exception as exc:
            raise ValueError(f"Failed to parse Gemini JSON as SubmissionPayload: {exc}") from exc
