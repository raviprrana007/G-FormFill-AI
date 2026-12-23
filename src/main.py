"""CLI entrypoint for running resumable synthetic Google Form QA submissions."""

from __future__ import annotations

import argparse
import csv
import json
import random
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional if user exports env vars directly
    load_dotenv = None

from .form_runner import GoogleFormRunner
from .llm_agent import PersonaGenerator, sanitize_error_message
from .memory import PersonaMemoryStore
from .models import AnswerItem, FormSchema, SubmissionPayload

CSV_HEADER: tuple[str, ...] = (
    "run_index",
    "timestamp",
    "persona_id",
    "archetype",
    "tone_hint",
    "sentiment_bias",
    "status",
    "error_message",
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse and validate command-line arguments."""
    parser = argparse.ArgumentParser(
        prog="form_persona_runner",
        description=(
            "Submit varied, realistic synthetic persona responses to a Google Form "
            "for QA testing using Gemini structured output and Playwright."
        ),
    )
    parser.add_argument(
        "--form-url",
        required=True,
        help="Target Google Form viewform URL.",
    )
    parser.add_argument(
        "--start-index",
        type=int,
        default=1,
        help="1-based starting run index for resumable batches (default: 1).",
    )
    parser.add_argument(
        "--total-runs",
        type=int,
        default=10,
        help="Number of submissions to attempt in this invocation (default: 10).",
    )
    parser.add_argument(
        "--min-delay",
        type=float,
        default=4.0,
        help="Minimum random delay in seconds between runs (default: 4).",
    )
    parser.add_argument(
        "--max-delay",
        type=float,
        default=12.0,
        help="Maximum random delay in seconds between runs (default: 12).",
    )
    parser.add_argument(
        "--schema-path",
        type=Path,
        default=Path("config/form_schema.example.json"),
        help="Path to the form schema JSON file (default: config/form_schema.example.json).",
    )
    parser.add_argument(
        "--memory-path",
        type=Path,
        default=Path("data/persona_memory.json"),
        help="Path to bounded persona memory JSON (default: data/persona_memory.json).",
    )
    parser.add_argument(
        "--log-path",
        type=Path,
        default=Path("data/run_log.csv"),
        help="Path to CSV audit log (default: data/run_log.csv).",
    )
    parser.add_argument(
        "--browser-reset-every",
        type=int,
        default=50,
        help="Recreate the Playwright browser instance every N runs (default: 50).",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        default=False,
        help="Run Chromium in headless mode (default: false).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Generate and validate persona JSON + print planned actions without clicking Submit.",
    )
    parser.add_argument(
        "--model",
        default="gemini-3.5-flash-lite",
        help="Gemini model identifier (default: gemini-3.5-flash-lite).",
    )
    parser.add_argument(
        "--temperature",
        type=float,
        default=0.9,
        help="Sampling temperature for persona generation (default: 0.9).",
    )

    args = parser.parse_args(argv)
    _validate_args(args, parser)
    return args


def _validate_args(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """Reject invalid CLI flag combinations before starting any external calls."""
    parsed_url = urlparse(args.form_url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
        parser.error("--form-url must be a valid http:// or https:// URL.")
    if args.start_index < 1:
        parser.error("--start-index must be >= 1.")
    if args.total_runs < 1:
        parser.error("--total-runs must be >= 1.")
    if args.min_delay < 0:
        parser.error("--min-delay must be >= 0.")
    if args.max_delay < args.min_delay:
        parser.error("--max-delay must be >= --min-delay.")
    if args.browser_reset_every < 1:
        parser.error("--browser-reset-every must be >= 1.")
    if args.temperature < 0.0 or args.temperature > 2.0:
        parser.error("--temperature must be between 0.0 and 2.0.")


def initialize_run_log(log_path: Path) -> None:
    """Create the CSV audit log with header row if missing or empty."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if not log_path.exists() or log_path.stat().st_size == 0:
        with log_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(CSV_HEADER)


def append_run_log(
    log_path: Path,
    *,
    run_index: int,
    status: str,
    payload: SubmissionPayload | None = None,
    tone_hint: str = "",
    error_message: str = "",
) -> None:
    """Append a single audit row to the CSV log and flush immediately."""
    initialize_run_log(log_path)
    timestamp = datetime.now(timezone.utc).isoformat()
    persona = payload.persona if payload is not None else None
    row = (
        run_index,
        timestamp,
        persona.id if persona else "",
        persona.archetype if persona else "",
        (persona.tone_hint if persona and persona.tone_hint else tone_hint),
        persona.sentiment_bias if persona else "",
        status,
        sanitize_error_message(error_message) if error_message else "",
    )
    with log_path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(row)
        handle.flush()


def print_dry_run_plan(
    run_index: int,
    form_url: str,
    schema: FormSchema,
    payload: SubmissionPayload,
    answers_by_id: dict[str, AnswerItem],
) -> None:
    """Display the validated persona JSON and planned browser actions for a dry run."""
    print(f"\n=== [DRY RUN] Run #{run_index} ===")
    print("Validated Submission JSON:")
    print(json.dumps(payload.model_dump(exclude_none=True), indent=2, ensure_ascii=False))

    print("\nPlanned Browser Actions (Submit will NOT be clicked):")
    print(f"  1. Open isolated Chromium context and navigate to: {form_url}")
    step = 2
    for question in schema.questions:
        answer = answers_by_id.get(question.id)
        if answer is None:
            continue
        value = answer.resolved_value
        print(f"  {step}. Fill [{question.type}] {question.label!r} -> {value!r}")
        step += 1
    print(f"  {step}. (Skipped in dry-run) Click {schema.submit_button_text!r} and verify {schema.confirmation_text!r}")


def main(argv: list[str] | None = None) -> None:
    """Run the streaming batch submission loop with strict stop-on-error semantics."""
    if load_dotenv is not None:
        load_dotenv()

    args = parse_args(argv)
    errors_dir = args.log_path.parent / "errors"
    errors_dir.mkdir(parents=True, exist_ok=True)

    # Load schema and initialize persistence stores up front.
    try:
        schema = FormSchema.from_json_file(args.schema_path)
        memory_store = PersonaMemoryStore(args.memory_path)
        memory_store.initialize()
        initialize_run_log(args.log_path)
        generator = PersonaGenerator(model=args.model, temperature=args.temperature)
    except Exception as exc:
        print(f"[FATAL] Initialization failed: {sanitize_error_message(str(exc))}", file=sys.stderr)
        sys.exit(1)

    runner: GoogleFormRunner | None = None
    if not args.dry_run:
        runner = GoogleFormRunner(headless=args.headless)

    end_index = args.start_index + args.total_runs - 1
    print(
        f"Starting form_persona_runner: runs {args.start_index}..{end_index} "
        f"(mode={'dry-run' if args.dry_run else 'live'}, headless={args.headless}, "
        f"model={args.model}, reset_every={args.browser_reset_every})"
    )

    try:
        completed_in_session = 0
        for run_index in range(args.start_index, end_index + 1):
            payload: SubmissionPayload | None = None
            tone_hint = ""

            try:
                recent_personas = memory_store.get_recent_personas()
                payload, answers_by_id, tone_hint = generator.generate_submission(
                    run_index=run_index,
                    schema=schema,
                    recent_personas=recent_personas,
                )

                if args.dry_run:
                    print_dry_run_plan(run_index, args.form_url, schema, payload, answers_by_id)
                    append_run_log(
                        args.log_path,
                        run_index=run_index,
                        status="DryRun",
                        payload=payload,
                        tone_hint=tone_hint,
                    )
                else:
                    assert runner is not None
                    if completed_in_session > 0 and completed_in_session % args.browser_reset_every == 0:
                        print(f"[INFO] Resetting Chromium browser instance after {completed_in_session} runs.")
                        runner.reset_browser()

                    runner.submit_form(args.form_url, schema, answers_by_id)

                    # Log success and commit memory ONLY after confirmed submission.
                    append_run_log(
                        args.log_path,
                        run_index=run_index,
                        status="Success",
                        payload=payload,
                        tone_hint=tone_hint,
                    )
                    memory_state = memory_store.commit_persona(payload.persona)
                    print(
                        f"[OK] Run #{run_index} submitted "
                        f"(persona={payload.persona.id}, archetype={payload.persona.archetype!r}, "
                        f"total_completed={memory_state['total_completed']})"
                    )

                completed_in_session += 1

            except Exception as exc:
                sanitized_error = sanitize_error_message(f"{type(exc).__name__}: {exc}")
                screenshot_note = ""

                if runner is not None and runner.active_page is not None:
                    screenshot_path = errors_dir / f"run_{run_index}.png"
                    try:
                        saved = runner.capture_error_screenshot(screenshot_path)
                        if saved:
                            screenshot_note = f" | screenshot={screenshot_path}"
                    except Exception as shot_exc:
                        screenshot_note = (
                            f" | screenshot_failed={sanitize_error_message(str(shot_exc), max_length=120)}"
                        )
                    finally:
                        runner.close_active_context()

                append_run_log(
                    args.log_path,
                    run_index=run_index,
                    status="Failed",
                    payload=payload,
                    tone_hint=tone_hint,
                    error_message=sanitized_error,
                )
                print(
                    f"[ERROR] Run #{run_index} failed: {sanitized_error}{screenshot_note}\n"
                    f"Memory was NOT updated for run #{run_index}. "
                    f"Inspect the error and resume with: --start-index {run_index}",
                    file=sys.stderr,
                )
                sys.exit(1)

            # Random human-like pacing between runs (skip delay after final run).
            if run_index < end_index and args.max_delay > 0:
                delay = random.uniform(args.min_delay, args.max_delay)
                print(f"[INFO] Sleeping {delay:.1f}s before run #{run_index + 1}...")
                time.sleep(delay)

    finally:
        if runner is not None:
            runner.close()

    print(f"Batch complete: {args.total_runs} run(s) processed ({args.start_index}..{end_index}).")


if __name__ == "__main__":
    main()
