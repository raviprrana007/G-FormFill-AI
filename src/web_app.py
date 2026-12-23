"""Local FastAPI web dashboard for form_persona_runner."""

from __future__ import annotations

import asyncio
import atexit
import csv
import json
import os
import random
import re
import threading
import time
from collections import Counter, deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .form_runner import GoogleFormRunner
from .form_scraper import scrape_google_form_schema, write_json_atomic
from .llm_agent import PersonaGenerator, get_gemini_api_key, sanitize_error_message
from .main import append_run_log, initialize_run_log
from .memory import PersonaMemoryStore
from .models import FormSchema, SubmissionPayload

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"
DATA_DIR = PROJECT_ROOT / "data"
ERRORS_DIR = DATA_DIR / "errors"
ENV_PATH = PROJECT_ROOT / ".env"
DEFAULT_SCANNED_SCHEMA = CONFIG_DIR / "current_form.json"
MEMORY_PATH = DATA_DIR / "persona_memory.json"
LOG_PATH = DATA_DIR / "run_log.csv"
APP_STATE_PATH = DATA_DIR / "app_state.json"
STATIC_DIR = Path(__file__).resolve().parent / "static"

_ERROR_IMAGE_RE = re.compile(r"^run_\d+\.png$")


def _load_env_file() -> None:
    if load_dotenv is not None and ENV_PATH.exists():
        load_dotenv(ENV_PATH, override=True)


def _mask_secret(secret: str) -> str:
    clean = secret.strip()
    if len(clean) <= 8:
        return "••••••••"
    return f"{clean[:4]}••••{clean[-4:]}"


def _read_api_key_status() -> tuple[bool, str]:
    _load_env_file()
    raw = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not raw or raw == "your_gemini_api_key_here":
        return False, ""
    return True, _mask_secret(raw)


def _update_env_api_key(api_key: str) -> None:
    """Safely insert or update GEMINI_API_KEY in `.env` while preserving other lines."""
    clean_key = api_key.strip()
    if not clean_key or "\n" in clean_key or "\r" in clean_key:
        raise ValueError("API key must be a single non-empty line.")

    ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    if ENV_PATH.exists():
        lines = ENV_PATH.read_text(encoding="utf-8").splitlines()

    updated = False
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("GEMINI_API_KEY=") or stripped.startswith("export GEMINI_API_KEY="):
            if not updated:
                new_lines.append(f"GEMINI_API_KEY={clean_key}")
                updated = True
        else:
            new_lines.append(line)

    if not updated:
        new_lines.append(f"GEMINI_API_KEY={clean_key}")

    ENV_PATH.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    os.environ["GEMINI_API_KEY"] = clean_key


def _load_app_state() -> dict[str, Any]:
    if not APP_STATE_PATH.exists():
        return {"active_form_url": "", "active_schema_path": ""}
    try:
        data = json.loads(APP_STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"active_form_url": "", "active_schema_path": ""}
    except Exception:
        return {"active_form_url": "", "active_schema_path": ""}


def _save_app_state(form_url: str, schema_rel_path: str) -> None:
    write_json_atomic(
        APP_STATE_PATH,
        {
            "active_form_url": form_url,
            "active_schema_path": schema_rel_path,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
    )


def _list_available_schemas() -> list[str]:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    return sorted(f"config/{p.name}" for p in CONFIG_DIR.glob("*.json"))


def _resolve_schema_path(rel_path: str) -> Path:
    candidate = (PROJECT_ROOT / rel_path).resolve()
    config_root = CONFIG_DIR.resolve()
    if config_root not in candidate.parents:
        raise ValueError("Schema path must reside inside the config/ directory.")
    return candidate


def _summarize_schema(schema: FormSchema, rel_path: str) -> dict[str, Any]:
    counts = Counter(q.type for q in schema.questions)
    distinct_labels = len({q.label for q in schema.questions})
    return {
        "schema_path": rel_path,
        "form_title": schema.form_title,
        "entry_count": len(schema.questions),
        "question_count": distinct_labels,
        "type_counts": dict(counts),
        "confirmation_text": schema.confirmation_text,
    }


def _read_history(limit: int = 40) -> list[dict[str, str]]:
    if not LOG_PATH.exists() or LOG_PATH.stat().st_size == 0:
        return []
    with LOG_PATH.open("r", newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
    return list(reversed(rows[-limit:]))


def _suggest_start_index() -> int:
    if not LOG_PATH.exists() or LOG_PATH.stat().st_size == 0:
        return 1
    max_success = 0
    last_failed: int | None = None
    with LOG_PATH.open("r", newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            try:
                idx = int(row.get("run_index", "0"))
            except ValueError:
                continue
            status = (row.get("status") or "").strip().lower()
            if status == "success" and idx > max_success:
                max_success = idx
            elif status == "failed":
                last_failed = idx
    if last_failed is not None and last_failed > max_success:
        return last_failed
    return max_success + 1


class SetupRequest(BaseModel):
    form_url: str = Field(..., min_length=8)
    api_key: str = Field(default="")
    mode: Literal["scan", "existing"] = "scan"
    existing_schema_path: str = ""


class SchemaUpdateRequest(BaseModel):
    schema_data: dict[str, Any]


class RunStartRequest(BaseModel):
    total_runs: int = Field(..., ge=1, le=500)
    start_index: int = Field(default=1, ge=1)
    min_delay: float = Field(default=4.0, ge=0.0, le=300.0)
    max_delay: float = Field(default=12.0, ge=0.0, le=300.0)
    headless: bool = True
    dry_run: bool = False
    model: str = Field(default="gemini-3.5-flash-lite", min_length=1)
    temperature: float = Field(default=0.9, ge=0.0, le=2.0)
    browser_reset_every: int = Field(default=50, ge=1, le=500)


class RunManager:
    """Thread-safe controller for executing one background generation batch at a time."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._next_log_id = 1
        self._logs: deque[dict[str, Any]] = deque(maxlen=500)
        self._state: dict[str, Any] = {
            "status": "idle",  # idle | running | completed | failed | stopped
            "mode": "live",
            "total_runs": 0,
            "completed_runs": 0,
            "start_index": 1,
            "current_run_index": None,
            "current_phase": "",
            "last_persona": None,
            "error_message": "",
            "error_screenshot": None,
            "resume_index": None,
            "started_at": None,
            "finished_at": None,
        }

    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def snapshot(self, since_log_id: int = 0) -> dict[str, Any]:
        with self._lock:
            logs = [entry for entry in self._logs if entry["id"] > since_log_id]
            return {
                "state": dict(self._state),
                "logs": logs,
                "latest_log_id": self._next_log_id - 1,
            }

    def request_stop(self) -> bool:
        with self._lock:
            if not (self._thread is not None and self._thread.is_alive()):
                return False
            self._stop_event.set()
            self._state["current_phase"] = "Stopping after current step..."
        self._add_log("warn", "Stop requested — finishing current step safely before exiting.")
        return True

    def wait_until_stopped(self, timeout: float = 3.0) -> None:
        with self._lock:
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def start(self, form_url: str, schema_path: Path, req: RunStartRequest) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("A batch run is already in progress.")
            self._stop_event.clear()
            self._logs.clear()
            self._next_log_id = 1
            self._state = {
                "status": "running",
                "mode": "dry-run" if req.dry_run else "live",
                "total_runs": req.total_runs,
                "completed_runs": 0,
                "start_index": req.start_index,
                "current_run_index": req.start_index,
                "current_phase": "Initializing...",
                "last_persona": None,
                "error_message": "",
                "error_screenshot": None,
                "resume_index": None,
                "started_at": datetime.now(timezone.utc).isoformat(),
                "finished_at": None,
            }
            thread = threading.Thread(
                target=self._run_worker,
                args=(form_url, schema_path, req),
                daemon=True,
                name="form-persona-worker",
            )
            self._thread = thread
            thread.start()

    def _add_log(self, level: str, message: str) -> None:
        entry = {
            "id": 0,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": level,
            "message": message,
        }
        with self._lock:
            entry["id"] = self._next_log_id
            self._next_log_id += 1
            self._logs.append(entry)

    def _update_state(self, **kwargs: Any) -> None:
        with self._lock:
            self._state.update(kwargs)

    def _run_worker(self, form_url: str, schema_path: Path, req: RunStartRequest) -> None:
        ERRORS_DIR.mkdir(parents=True, exist_ok=True)
        runner: GoogleFormRunner | None = None

        try:
            _load_env_file()
            schema = FormSchema.from_json_file(schema_path)
            memory_store = PersonaMemoryStore(MEMORY_PATH)
            memory_store.initialize()
            initialize_run_log(LOG_PATH)
            generator = PersonaGenerator(model=req.model, temperature=req.temperature)
            if not req.dry_run:
                runner = GoogleFormRunner(headless=req.headless)
        except Exception as exc:
            msg = sanitize_error_message(f"Initialization failed: {exc}")
            self._add_log("error", msg)
            self._update_state(
                status="failed",
                current_phase="Initialization failed",
                error_message=msg,
                resume_index=req.start_index,
                finished_at=datetime.now(timezone.utc).isoformat(),
            )
            return

        end_index = req.start_index + req.total_runs - 1
        self._add_log(
            "info",
            f"Starting {req.total_runs} {'dry-run' if req.dry_run else 'live'} response(s) "
            f"(indices {req.start_index}..{end_index}, model={req.model}, headless={req.headless}).",
        )

        try:
            completed = 0
            for run_index in range(req.start_index, end_index + 1):
                if self._stop_event.is_set():
                    self._update_state(
                        status="stopped",
                        current_phase="Stopped by user",
                        resume_index=run_index,
                        finished_at=datetime.now(timezone.utc).isoformat(),
                    )
                    self._add_log("warn", f"Batch stopped cleanly before run #{run_index}.")
                    return

                payload: SubmissionPayload | None = None
                tone_hint = ""
                self._update_state(
                    current_run_index=run_index,
                    current_phase=f"Generating persona #{run_index} with Gemini...",
                )

                try:
                    recent_personas = memory_store.get_recent_personas()
                    payload, answers_by_id, tone_hint = generator.generate_submission(
                        run_index=run_index,
                        schema=schema,
                        recent_personas=recent_personas,
                    )
                    self._update_state(last_persona=payload.persona.model_dump())

                    if req.dry_run:
                        append_run_log(
                            LOG_PATH,
                            run_index=run_index,
                            status="DryRun",
                            payload=payload,
                            tone_hint=tone_hint,
                        )
                        completed += 1
                        self._add_log(
                            "success",
                            f"[DRY RUN] #{run_index} validated — {payload.persona.archetype} "
                            f"({payload.persona.sentiment_bias})",
                        )
                    else:
                        assert runner is not None
                        if completed > 0 and completed % req.browser_reset_every == 0:
                            self._add_log("info", f"Resetting Chromium after {completed} runs.")
                            runner.reset_browser()

                        self._update_state(
                            current_phase=f"Filling & submitting Google Form for run #{run_index}..."
                        )
                        runner.submit_form(form_url, schema, answers_by_id)

                        append_run_log(
                            LOG_PATH,
                            run_index=run_index,
                            status="Success",
                            payload=payload,
                            tone_hint=tone_hint,
                        )
                        memory_state = memory_store.commit_persona(payload.persona)
                        completed += 1
                        self._add_log(
                            "success",
                            f"Run #{run_index} submitted — {payload.persona.archetype} "
                            f"(total completed: {memory_state['total_completed']})",
                        )

                    self._update_state(completed_runs=completed)

                except Exception as exc:
                    sanitized = sanitize_error_message(f"{type(exc).__name__}: {exc}")
                    screenshot_url: str | None = None

                    if runner is not None and runner.active_page is not None:
                        shot_name = f"run_{run_index}.png"
                        shot_path = ERRORS_DIR / shot_name
                        try:
                            if runner.capture_error_screenshot(shot_path):
                                screenshot_url = f"/api/errors/{shot_name}"
                        except Exception:
                            pass
                        finally:
                            runner.close_active_context()

                    append_run_log(
                        LOG_PATH,
                        run_index=run_index,
                        status="Failed",
                        payload=payload,
                        tone_hint=tone_hint,
                        error_message=sanitized,
                    )
                    self._add_log(
                        "error",
                        f"Run #{run_index} failed: {sanitized} (memory unchanged; resume from #{run_index})",
                    )
                    self._update_state(
                        status="failed",
                        current_phase=f"Stopped on error at run #{run_index}",
                        error_message=sanitized,
                        error_screenshot=screenshot_url,
                        resume_index=run_index,
                        finished_at=datetime.now(timezone.utc).isoformat(),
                    )
                    return

                if run_index < end_index and req.max_delay > 0:
                    delay = random.uniform(req.min_delay, req.max_delay)
                    self._update_state(
                        current_phase=f"Waiting {delay:.1f}s before run #{run_index + 1}..."
                    )
                    self._add_log("info", f"Pacing delay: {delay:.1f}s before run #{run_index + 1}.")
                    if self._stop_event.wait(timeout=delay):
                        self._update_state(
                            status="stopped",
                            current_phase="Stopped by user",
                            resume_index=run_index + 1,
                            finished_at=datetime.now(timezone.utc).isoformat(),
                        )
                        self._add_log("warn", f"Batch stopped cleanly before run #{run_index + 1}.")
                        return

            self._update_state(
                status="completed",
                current_phase=f"Completed {completed} / {req.total_runs} response(s)",
                current_run_index=None,
                finished_at=datetime.now(timezone.utc).isoformat(),
            )
            self._add_log("success", f"Batch complete: {completed} response(s) processed.")
        finally:
            if runner is not None:
                runner.close()


def cleanup_session_data() -> list[str]:
    """Wipe session `.env`, generated schema JSON, runtime logs, memory, and screenshots."""
    if run_manager.is_running():
        run_manager.request_stop()
        run_manager.wait_until_stopped(timeout=3.0)

    for env_key in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        os.environ.pop(env_key, None)

    removed: list[str] = []
    targets = (
        ENV_PATH,
        DEFAULT_SCANNED_SCHEMA,
        MEMORY_PATH,
        LOG_PATH,
        APP_STATE_PATH,
    )
    for target in targets:
        try:
            if target.exists():
                target.unlink()
                removed.append(str(target.relative_to(PROJECT_ROOT)))
        except OSError:
            pass

    if ERRORS_DIR.exists():
        for artifact in ERRORS_DIR.glob("*"):
            try:
                if artifact.is_file():
                    artifact.unlink()
                    removed.append(str(artifact.relative_to(PROJECT_ROOT)))
            except OSError:
                pass

    return removed


@asynccontextmanager
async def _app_lifespan(_app: FastAPI):
    """Run clean startup and automatically wipe session data on server shutdown."""
    try:
        yield
    finally:
        removed = cleanup_session_data()
        if removed:
            print(f"[CLEANUP] Server stopped — cleared: {', '.join(removed)}")
        else:
            print("[CLEANUP] Server stopped — session data already clean.")


run_manager = RunManager()
atexit.register(cleanup_session_data)
app = FastAPI(title="G-FormFill AI", version="1.0.0", lifespan=_app_lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def serve_index() -> FileResponse:
    """Serve the single-page web UI."""
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/status")
def get_status() -> dict[str, Any]:
    """Return setup readiness, active schema summary, memory stats, and run state."""
    has_key, masked_key = _read_api_key_status()
    state = _load_app_state()
    available = _list_available_schemas()

    active_schema_path = state.get("active_schema_path") or ""
    if not active_schema_path:
        if "config/current_form.json" in available:
            active_schema_path = "config/current_form.json"
        elif "config/my_form.json" in available:
            active_schema_path = "config/my_form.json"

    schema_summary: dict[str, Any] | None = None
    if active_schema_path:
        try:
            resolved = _resolve_schema_path(active_schema_path)
            if resolved.exists():
                schema = FormSchema.from_json_file(resolved)
                schema_summary = _summarize_schema(schema, active_schema_path)
        except Exception:
            schema_summary = None

    memory_store = PersonaMemoryStore(MEMORY_PATH)
    memory_data = memory_store.load()

    return {
        "has_api_key": has_key,
        "masked_key": masked_key,
        "env_exists": ENV_PATH.exists(),
        "active_form_url": state.get("active_form_url") or "",
        "active_schema_path": active_schema_path,
        "available_schemas": available,
        "schema_summary": schema_summary,
        "memory": {
            "total_completed": memory_data["total_completed"],
            "recent_personas": list(reversed(memory_data["recent_personas"])),
        },
        "suggested_start_index": _suggest_start_index(),
        "run": run_manager.snapshot(),
    }


@app.post("/api/setup")
async def setup_form_and_env(req: SetupRequest) -> dict[str, Any]:
    """Save `.env` API key and either scrape the Google Form or validate an existing schema."""
    if run_manager.is_running():
        raise HTTPException(status_code=409, detail="Cannot reconfigure while a run is in progress.")

    form_url = req.form_url.strip()
    parsed = urlparse(form_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Enter a valid http:// or https:// Google Form URL.")
    if "/edit" in parsed.path:
        raise HTTPException(
            status_code=400,
            detail="That looks like a Google Forms /edit URL. Please paste the public responder link (forms.gle/... or .../viewform).",
        )

    # Save API key to .env (or confirm one already exists).
    if req.api_key.strip():
        try:
            _update_env_api_key(req.api_key)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        try:
            _load_env_file()
            get_gemini_api_key()
        except RuntimeError as exc:
            raise HTTPException(
                status_code=400,
                detail="Please enter your Gemini API key (no valid key was found in .env).",
            ) from exc

    warnings: list[str] = []
    page_count = 0

    if req.mode == "existing":
        if not req.existing_schema_path:
            raise HTTPException(status_code=400, detail="Choose an existing schema file from config/.")
        try:
            target_path = _resolve_schema_path(req.existing_schema_path)
            schema = FormSchema.from_json_file(target_path)
            rel_path = f"config/{target_path.name}"
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid schema file: {exc}") from exc
    else:
        try:
            schema, page_count, warnings = await asyncio.to_thread(
                scrape_google_form_schema,
                form_url,
                DEFAULT_SCANNED_SCHEMA,
                headless=True,
            )
            rel_path = f"config/{DEFAULT_SCANNED_SCHEMA.name}"
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Failed to scan Google Form: {sanitize_error_message(str(exc), max_length=350)}",
            ) from exc

    _save_app_state(form_url, rel_path)
    _, masked = _read_api_key_status()

    return {
        "env_saved": True,
        "schema_saved": True,
        "masked_key": masked,
        "schema_summary": _summarize_schema(schema, rel_path),
        "page_count": page_count,
        "warnings": warnings,
        "schema_data": schema.model_dump(exclude_none=True),
        "suggested_start_index": _suggest_start_index(),
    }


@app.get("/api/schema")
def get_active_schema() -> dict[str, Any]:
    """Return the active schema JSON for preview/editing."""
    state = _load_app_state()
    rel_path = state.get("active_schema_path") or ""
    if not rel_path:
        raise HTTPException(status_code=404, detail="No active schema configured yet.")
    try:
        resolved = _resolve_schema_path(rel_path)
        schema = FormSchema.from_json_file(resolved)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "schema_path": rel_path,
        "schema_data": schema.model_dump(exclude_none=True),
        "summary": _summarize_schema(schema, rel_path),
    }


@app.put("/api/schema")
def update_active_schema(req: SchemaUpdateRequest) -> dict[str, Any]:
    """Validate and save user edits to the active form schema JSON."""
    if run_manager.is_running():
        raise HTTPException(status_code=409, detail="Cannot edit schema while a run is in progress.")
    state = _load_app_state()
    rel_path = state.get("active_schema_path") or "config/current_form.json"
    try:
        resolved = _resolve_schema_path(rel_path)
        schema = FormSchema.model_validate(req.schema_data)
        write_json_atomic(resolved, schema.model_dump(exclude_none=True))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Schema validation failed: {exc}") from exc
    return {
        "saved": True,
        "summary": _summarize_schema(schema, rel_path),
    }


@app.post("/api/run/start")
def start_run(req: RunStartRequest) -> dict[str, Any]:
    """Start generating and submitting the requested number of responses."""
    if req.max_delay < req.min_delay:
        raise HTTPException(status_code=400, detail="Max delay must be greater than or equal to min delay.")

    state = _load_app_state()
    form_url = (state.get("active_form_url") or "").strip()
    rel_path = (state.get("active_schema_path") or "").strip()

    if not form_url or not rel_path:
        raise HTTPException(status_code=400, detail="Complete Step 1 (Form URL, API key, and schema) first.")

    try:
        _load_env_file()
        get_gemini_api_key()
        schema_path = _resolve_schema_path(rel_path)
        FormSchema.from_json_file(schema_path)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=sanitize_error_message(str(exc))) from exc

    try:
        run_manager.start(form_url, schema_path, req)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return {"started": True, "snapshot": run_manager.snapshot()}


@app.post("/api/run/stop")
def stop_run() -> dict[str, Any]:
    """Request a graceful stop of the active run batch."""
    stopped = run_manager.request_stop()
    return {"stop_requested": stopped}


@app.get("/api/run/stream")
async def stream_run_updates() -> StreamingResponse:
    """Server-Sent Events stream for real-time progress and logs."""

    async def event_generator():
        last_log_id = 0
        while True:
            snap = run_manager.snapshot(since_log_id=last_log_id)
            last_log_id = snap["latest_log_id"]
            payload = json.dumps(snap, ensure_ascii=False)
            yield f"data: {payload}\n\n"
            if snap["state"]["status"] != "running":
                await asyncio.sleep(0.5)
                break
            await asyncio.sleep(0.6)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


@app.get("/api/history")
def get_history(limit: int = 40) -> dict[str, Any]:
    """Return recent CSV audit rows and bounded persona memory."""
    safe_limit = max(1, min(limit, 200))
    memory_store = PersonaMemoryStore(MEMORY_PATH)
    memory_data = memory_store.load()
    return {
        "rows": _read_history(safe_limit),
        "memory": {
            "total_completed": memory_data["total_completed"],
            "recent_personas": list(reversed(memory_data["recent_personas"])),
        },
        "suggested_start_index": _suggest_start_index(),
    }


@app.get("/api/errors/{filename}")
def get_error_screenshot(filename: str) -> FileResponse:
    """Serve a failure screenshot captured inside data/errors/."""
    if not _ERROR_IMAGE_RE.match(filename):
        raise HTTPException(status_code=400, detail="Invalid screenshot filename.")
    target = (ERRORS_DIR / filename).resolve()
    if ERRORS_DIR.resolve() not in target.parents or not target.exists():
        raise HTTPException(status_code=404, detail="Screenshot not found.")
    return FileResponse(str(target), media_type="image/png")


def run_server(host: str = "127.0.0.1", port: int = 8000, open_browser: bool = True) -> None:
    """Launch the local FastAPI dashboard with Uvicorn."""
    import uvicorn
    import webbrowser

    url = f"http://{host}:{port}"
    print(f"G-FormFill AI — AI Form Filler running at {url} (Press Ctrl+C to stop)")
    print("Note: .env, scanned schema JSON, logs, memory, and screenshots auto-clear when the server stops.")
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        uvicorn.run(app, host=host, port=port, log_level="warning")
    finally:
        cleanup_session_data()


if __name__ == "__main__":
    run_server()
