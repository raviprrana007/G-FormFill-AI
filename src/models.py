"""Pydantic models for form schemas, synthetic personas, and submission validation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

QuestionType = Literal[
    "short_text",
    "paragraph",
    "date",
    "radio",
    "checkbox",
    "dropdown",
    "scale",
    "grid_radio",
    "grid_checkbox",
]

OPTION_BASED_TYPES: frozenset[str] = frozenset(
    {"radio", "checkbox", "dropdown", "grid_radio", "grid_checkbox"}
)
GRID_TYPES: frozenset[str] = frozenset({"grid_radio", "grid_checkbox"})
LIST_VALUE_TYPES: frozenset[str] = frozenset({"checkbox", "grid_checkbox"})


class SchemaValidationError(ValueError):
    """Raised when a generated submission does not satisfy the target form schema."""


class FormQuestion(BaseModel):
    """Definition of a single Google Form question."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1, description="Stable internal identifier for the question.")
    label: str = Field(..., min_length=1, description="Visible question text shown on the Google Form.")
    type: QuestionType = Field(..., description="Supported Google Form input type.")
    required: bool = Field(default=True, description="Whether the question must be answered.")
    options: Optional[list[str]] = Field(
        default=None,
        description="Exact visible option/column strings for radio, checkbox, dropdown, or grid questions.",
    )
    row_label: Optional[str] = Field(
        default=None,
        description="Exact visible row text for grid_radio or grid_checkbox questions.",
    )
    min_select: Optional[int] = Field(
        default=None,
        ge=0,
        description="Minimum number of options to select for checkbox / grid_checkbox questions.",
    )
    max_select: Optional[int] = Field(
        default=None,
        ge=1,
        description="Maximum number of options to select for checkbox / grid_checkbox questions.",
    )
    scale_min: Optional[int] = Field(default=None, description="Minimum integer value for scale questions.")
    scale_max: Optional[int] = Field(default=None, description="Maximum integer value for scale questions.")
    description: Optional[str] = Field(
        default=None,
        description="Optional guidance passed to the LLM when answering this question.",
    )

    @model_validator(mode="after")
    def validate_question_definition(self) -> FormQuestion:
        """Ensure question metadata matches its declared input type."""
        if not self.id.strip():
            raise ValueError("Question 'id' cannot be blank.")
        if not self.label.strip():
            raise ValueError(f"Question '{self.id}' has a blank 'label'.")

        if self.type in GRID_TYPES and (not self.row_label or not self.row_label.strip()):
            raise ValueError(f"Question '{self.id}' of type '{self.type}' requires non-empty 'row_label'.")

        if self.type in OPTION_BASED_TYPES:
            if not self.options:
                raise ValueError(f"Question '{self.id}' of type '{self.type}' requires non-empty 'options'.")
            cleaned: list[str] = []
            seen: set[str] = set()
            for opt in self.options:
                if not opt or not opt.strip():
                    raise ValueError(f"Question '{self.id}' contains a blank option.")
                if opt in seen:
                    raise ValueError(f"Question '{self.id}' contains duplicate option '{opt}'.")
                seen.add(opt)
                cleaned.append(opt)
            self.options = cleaned

        if self.min_select is not None and self.max_select is not None and self.min_select > self.max_select:
            raise ValueError(
                f"Question '{self.id}' has invalid selection bounds: "
                f"min_select ({self.min_select}) must be <= max_select ({self.max_select})."
            )

        if self.type == "scale":
            if self.scale_min is not None and self.scale_max is not None and self.scale_min >= self.scale_max:
                raise ValueError(
                    f"Question '{self.id}' has invalid scale bounds: "
                    f"scale_min ({self.scale_min}) must be < scale_max ({self.scale_max})."
                )

        return self


class FormSchema(BaseModel):
    """Top-level schema describing a Google Form to populate and submit."""

    model_config = ConfigDict(extra="forbid")

    form_title: str = Field(default="Google Form", min_length=1)
    confirmation_text: str = Field(
        default="Your response has been recorded",
        min_length=1,
        description="Text expected on the confirmation page after submitting.",
    )
    next_button_text: str = Field(default="Next", min_length=1)
    submit_button_text: str = Field(default="Submit", min_length=1)
    questions: list[FormQuestion] = Field(..., min_length=1)

    @model_validator(mode="after")
    def validate_unique_questions(self) -> FormSchema:
        """Ensure question IDs are unique across the form schema."""
        seen_ids: set[str] = set()
        for question in self.questions:
            if question.id in seen_ids:
                raise ValueError(f"Duplicate question id '{question.id}' in form schema.")
            seen_ids.add(question.id)
        return self

    @classmethod
    def from_json_file(cls, path: Path) -> FormSchema:
        """Load and validate a form schema from a JSON file."""
        if not path.exists():
            raise FileNotFoundError(f"Form schema file not found: {path}")
        raw_text = path.read_text(encoding="utf-8")
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in form schema '{path}': {exc}") from exc
        return cls.model_validate(data)


class PersonaProfile(BaseModel):
    """Metadata describing a synthetic QA persona."""

    id: str = Field(..., description="Unique persona identifier for this run, e.g. persona_0001.")
    archetype: str = Field(..., description="Short persona archetype label (3-7 words).")
    sentiment_bias: str = Field(..., description="Overall attitude, e.g. mildly skeptical, satisfied, pragmatic.")
    tone_hint: str = Field(..., description="Assigned writing tone used for this response.")
    sample_phrase: str = Field(
        ...,
        description="One distinctive short phrase from the response used to avoid future repetition.",
    )


class AnswerItem(BaseModel):
    """Single answer generated by the LLM for one form question.

    Uses explicit `text_value` and `list_value` fields rather than a mixed union
    for maximum compatibility with Gemini structured JSON output schemas.
    """

    question_id: str = Field(..., description="Exact question id from the form schema.")
    question_label: str = Field(..., description="Exact visible question label from the form schema.")
    question_type: QuestionType = Field(..., description="Exact question type from the form schema.")
    text_value: Optional[str] = Field(
        default=None,
        description=(
            "Answer text for short_text, paragraph, date (YYYY-MM-DD), radio, dropdown, "
            "grid_radio, or scale (integer string such as '4'). Leave null for checkbox/grid_checkbox."
        ),
    )
    list_value: Optional[list[str]] = Field(
        default=None,
        description="List of exact selected option strings for checkbox or grid_checkbox questions only. Leave null otherwise.",
    )

    @property
    def resolved_value(self) -> str | list[str] | None:
        """Return the active value corresponding to `question_type`."""
        if self.question_type in LIST_VALUE_TYPES:
            return self.list_value
        return self.text_value


class SubmissionPayload(BaseModel):
    """Structured payload returned by Gemini for a single form submission."""

    persona: PersonaProfile
    answers: list[AnswerItem]


def validate_submission_against_schema(
    payload: SubmissionPayload,
    schema: FormSchema,
) -> dict[str, AnswerItem]:
    """Validate a generated submission payload against the form schema.

    Returns a mapping of `question_id -> AnswerItem` on success.
    Raises `SchemaValidationError` with all detected issues if validation fails.
    """
    errors: list[str] = []

    # Validate persona metadata
    if not payload.persona.id.strip():
        errors.append("persona.id must be non-empty.")
    if not payload.persona.archetype.strip():
        errors.append("persona.archetype must be non-empty.")
    if not payload.persona.sentiment_bias.strip():
        errors.append("persona.sentiment_bias must be non-empty.")
    if not payload.persona.sample_phrase.strip():
        errors.append("persona.sample_phrase must be non-empty.")

    schema_by_id: dict[str, FormQuestion] = {q.id: q for q in schema.questions}
    answers_by_id: dict[str, AnswerItem] = {}

    for item in payload.answers:
        if item.question_id not in schema_by_id:
            errors.append(f"Unknown question_id '{item.question_id}' in generated answers.")
            continue
        if item.question_id in answers_by_id:
            errors.append(f"Duplicate answer for question_id '{item.question_id}'.")
            continue

        question = schema_by_id[item.question_id]
        answers_by_id[item.question_id] = item

        if item.question_type != question.type:
            errors.append(
                f"Question '{question.id}': expected type '{question.type}', got '{item.question_type}'."
            )
            continue

        if question.type in {"radio", "dropdown", "grid_radio"}:
            val = item.text_value
            if val is None or not isinstance(val, str) or not val.strip():
                if question.required:
                    errors.append(f"Question '{question.id}' ({question.type}): value must be a non-empty string.")
            elif val not in (question.options or []):
                errors.append(
                    f"Question '{question.id}' ({question.type}): value '{val}' is not in allowed options {question.options}."
                )

        elif question.type in LIST_VALUE_TYPES:
            vals = item.list_value
            if vals is None or not isinstance(vals, list):
                if question.required:
                    errors.append(f"Question '{question.id}' ({question.type}): list_value must be a non-empty list.")
            elif len(vals) == 0:
                if question.required:
                    errors.append(f"Question '{question.id}' ({question.type}): at least one option must be selected.")
            else:
                seen_opts: set[str] = set()
                for opt in vals:
                    if not isinstance(opt, str) or not opt.strip():
                        errors.append(f"Question '{question.id}' ({question.type}): contains an empty option string.")
                    elif opt not in (question.options or []):
                        errors.append(
                            f"Question '{question.id}' ({question.type}): option '{opt}' is not in allowed options {question.options}."
                        )
                    elif opt in seen_opts:
                        errors.append(f"Question '{question.id}' ({question.type}): duplicate option '{opt}'.")
                    else:
                        seen_opts.add(opt)
                if question.min_select is not None and len(seen_opts) < question.min_select:
                    errors.append(
                        f"Question '{question.id}' ({question.type}): selected {len(seen_opts)} option(s), "
                        f"minimum required is {question.min_select}."
                    )
                if question.max_select is not None and len(seen_opts) > question.max_select:
                    errors.append(
                        f"Question '{question.id}' ({question.type}): selected {len(seen_opts)} option(s), "
                        f"maximum allowed is {question.max_select}."
                    )

        elif question.type == "date":
            val = item.text_value
            if val is None or not isinstance(val, str) or not val.strip():
                if question.required:
                    errors.append(f"Question '{question.id}' (date): value must be a YYYY-MM-DD date string.")
            else:
                from datetime import date as _date

                try:
                    _date.fromisoformat(val.strip())
                except ValueError:
                    errors.append(
                        f"Question '{question.id}' (date): value '{val}' is not a valid YYYY-MM-DD date."
                    )

        elif question.type in {"short_text", "paragraph"}:
            val = item.text_value
            if val is None or not isinstance(val, str) or not val.strip():
                if question.required:
                    errors.append(f"Question '{question.id}' ({question.type}): value must be a non-empty string.")

        elif question.type == "scale":
            val = item.text_value
            if val is None or not isinstance(val, str) or not val.strip():
                if question.required:
                    errors.append(f"Question '{question.id}' (scale): value must be a non-empty integer string.")
            else:
                stripped = val.strip()
                try:
                    numeric = int(stripped)
                except ValueError:
                    errors.append(f"Question '{question.id}' (scale): value '{val}' is not a valid integer.")
                else:
                    if question.scale_min is not None and numeric < question.scale_min:
                        errors.append(
                            f"Question '{question.id}' (scale): value {numeric} is below minimum {question.scale_min}."
                        )
                    if question.scale_max is not None and numeric > question.scale_max:
                        errors.append(
                            f"Question '{question.id}' (scale): value {numeric} exceeds maximum {question.scale_max}."
                        )

    for question in schema.questions:
        if question.required and question.id not in answers_by_id:
            errors.append(f"Missing answer for required question '{question.id}' ('{question.label}').")

    if errors:
        raise SchemaValidationError("Submission failed schema validation: " + "; ".join(errors))

    return answers_by_id
