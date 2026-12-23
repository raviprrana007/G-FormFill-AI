"""Playwright-based Google Form schema scraper (read-only; never clicks Submit)."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from playwright.sync_api import Locator, Page, sync_playwright

from .form_runner import DEFAULT_TIMEOUT_MS, MAX_FORM_PAGES, _exact_button_pattern, _normalize_text
from .models import FormSchema

_MIN_SELECT_RE = re.compile(r"(?:select|choose|pick)\s+(?:min(?:imum)?|at\s+least)\s*(\d+)", re.IGNORECASE)
_MAX_SELECT_RE = re.compile(r"(?:select|choose|pick)\s+(?:up\s+to|max(?:imum)?|at\s+most)\s*(\d+)", re.IGNORECASE)
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify(text: str, max_len: int = 28) -> str:
    slug = _SLUG_RE.sub("_", text.lower()).strip("_")
    return (slug[:max_len].strip("_") or "question")


def _is_other_write_in(control: Locator) -> bool:
    """Detect Google Forms 'Other:' write-in radio/checkbox options."""
    data_other = (control.get_attribute("data-value") or control.get_attribute("data-answer-value") or "").strip()
    if data_other == "__other_option__":
        return True
    aria = _normalize_text(control.get_attribute("aria-label") or "").lower()
    if aria in {"other:", "other option"}:
        return True
    return False


def _extract_choice_label(control: Locator, attr_name: str) -> str:
    """Extract the exact visible label text for a radio or checkbox option."""
    val = control.get_attribute(attr_name)
    if val and val.strip() and val.strip() != "__other_option__":
        return val.strip()
    aria = control.get_attribute("aria-label")
    if aria and aria.strip():
        return _normalize_text(aria)
    return _normalize_text(control.inner_text())


def _parse_grid_aria(control: Locator, attr_name: str) -> tuple[str, str]:
    """Return `(row_label, column_label)` parsed from a Google Forms grid cell."""
    aria = _normalize_text(control.get_attribute("aria-label") or "")
    col = (control.get_attribute(attr_name) or "").strip()
    row = ""
    marker = ", response for "
    if marker in aria.lower():
        idx = aria.lower().index(marker)
        if not col:
            col = aria[:idx].strip()
        row = aria[idx + len(marker) :].strip()
    return row, col


def _detect_select_bounds(label: str) -> tuple[int | None, int | None]:
    """Parse optional min/max selection hints from checkbox question titles."""
    min_match = _MIN_SELECT_RE.search(label)
    max_match = _MAX_SELECT_RE.search(label)
    min_sel = int(min_match.group(1)) if min_match else None
    max_sel = int(max_match.group(1)) if max_match else None
    if min_sel is not None and max_sel is not None and min_sel > max_sel:
        return None, None
    return min_sel, max_sel


def _is_exclusive_option(option: str) -> bool:
    low = option.lower()
    return (
        "none of the above" in low
        or "none of these" in low
        or "do not combine" in low
        or "no noticeable additional" in low
    )


def _page_signature(page: Page) -> str:
    headings = page.locator('[role="listitem"] [role="heading"]')
    parts: list[str] = []
    for idx in range(min(headings.count(), 15)):
        el = headings.nth(idx)
        if el.is_visible():
            parts.append(_normalize_text(el.inner_text()))
    return "|".join(parts)


def _fill_temp_value_to_advance(
    page: Page,
    container: Locator,
    extracted_items: list[dict[str, Any]],
) -> None:
    """Fill minimal temporary valid answers ONLY to advance Next during schema scraping.

    Never called on the Submit page; Submit is never clicked.
    """
    if not extracted_items:
        return

    first_type = extracted_items[0]["type"]
    try:
        if first_type == "date":
            inp = container.locator('input[type="date"]').first
            if inp.count() > 0:
                inp.fill("1995-05-15")
        elif first_type == "short_text":
            inp = container.locator(
                'input[type="text"], input[type="email"], input[type="url"], input[type="number"], input.whsOnd'
            ).first
            if inp.count() > 0:
                label_low = extracted_items[0]["label"].lower()
                if "email" in label_low or "emai" in label_low:
                    inp.fill("preview@example.com")
                elif "url" in label_low or "website" in label_low:
                    inp.fill("https://example.com")
                else:
                    inp.fill("Sample 110001")
        elif first_type == "paragraph":
            ta = container.locator("textarea").first
            if ta.count() > 0:
                ta.fill("Sample preview text")
        elif first_type in {"radio", "scale"}:
            radio = container.locator('[role="radio"]').first
            if radio.count() > 0:
                radio.click()
        elif first_type == "checkbox":
            item = extracted_items[0]
            needed = max(1, item.get("min_select") or 1)
            options = [opt for opt in (item.get("options") or []) if not _is_exclusive_option(opt)]
            chosen = options[:needed] if options else (item.get("options") or [])[:needed]
            checkboxes = container.locator('[role="checkbox"]')
            clicked = 0
            for idx in range(checkboxes.count()):
                if clicked >= len(chosen):
                    break
                cb = checkboxes.nth(idx)
                if _is_other_write_in(cb):
                    continue
                label = _extract_choice_label(cb, "data-answer-value")
                if label in chosen:
                    if cb.get_attribute("aria-checked") != "true":
                        cb.click()
                    clicked += 1
        elif first_type == "dropdown":
            opts = extracted_items[0].get("options") or []
            if opts:
                listbox = container.locator('[role="listbox"]').first
                if listbox.count() > 0:
                    listbox.click()
                    page.locator('[role="option"]:visible').first.wait_for(state="visible", timeout=5_000)
                    target = opts[0].lower()
                    candidates = page.locator('[role="option"]:visible')
                    for idx in range(candidates.count()):
                        cand = candidates.nth(idx)
                        text = _normalize_text(cand.inner_text()).lower()
                        dval = _normalize_text(cand.get_attribute("data-value") or "").lower()
                        if text == target or dval == target:
                            cand.click()
                            page.wait_for_timeout(150)
                            break
        elif first_type == "grid_radio":
            groups = container.locator('[role="radiogroup"]')
            for idx in range(groups.count()):
                radios = groups.nth(idx).locator('[role="radio"]:visible')
                if radios.count() > 0:
                    radios.first.click()
        elif first_type == "grid_checkbox":
            groups = container.locator('[role="group"]')
            for idx in range(groups.count()):
                cbs = groups.nth(idx).locator('[role="checkbox"]:visible')
                if cbs.count() > 0 and cbs.first.get_attribute("aria-checked") != "true":
                    cbs.first.click()
    except Exception:
        # Best-effort navigation fill; if Next is actually blocked, scraper reports clearly.
        pass


def _extract_question_items(
    page: Page,
    container: Locator,
    counter: int,
    warnings: list[str],
) -> list[dict[str, Any]]:
    """Inspect a single `role="listitem"` container and emit 0+ schema question entries."""
    heading = container.locator('[role="heading"]')
    if heading.count() == 0:
        return []

    raw_heading = heading.first.inner_text()
    required = ("*" in raw_heading) or (
        container.locator('[aria-label*="Required question" i], [aria-label="Required"]').count() > 0
    )
    label = _normalize_text(raw_heading)
    if not label:
        return []

    # Check if container has any actual interactive control (skip section headers/notes).
    has_controls = container.locator(
        'input, textarea, [role="radio"], [role="checkbox"], [role="listbox"]'
    ).count()
    if has_controls == 0:
        return []

    base_id = f"q{counter}_{_slugify(label)}"

    # 1. Grid detection (multiple-choice grid or checkbox grid)
    if (
        container.locator('[role="radiogroup"]').count() > 1
        or container.locator('[role="radio"][aria-label*=", response for " i]').count() > 0
    ):
        rows_map: dict[str, list[str]] = {}
        radios = container.locator('[role="radio"]')
        for idx in range(radios.count()):
            ctl = radios.nth(idx)
            if not ctl.is_visible():
                continue
            row_label, col_label = _parse_grid_aria(ctl, "data-value")
            if not row_label or not col_label:
                continue
            cols = rows_map.setdefault(row_label, [])
            if col_label not in cols:
                cols.append(col_label)
        if rows_map:
            return [
                {
                    "id": f"{base_id}_r{r_idx}_{_slugify(row_label, 18)}",
                    "label": label,
                    "row_label": row_label,
                    "type": "grid_radio",
                    "required": required,
                    "options": cols,
                }
                for r_idx, (row_label, cols) in enumerate(rows_map.items(), start=1)
            ]

    if (
        container.locator('[role="group"]').count() > 1
        or container.locator('[role="checkbox"][aria-label*=", response for " i]').count() > 0
    ):
        rows_map = {}
        cbs = container.locator('[role="checkbox"]')
        for idx in range(cbs.count()):
            ctl = cbs.nth(idx)
            if not ctl.is_visible():
                continue
            row_label, col_label = _parse_grid_aria(ctl, "data-answer-value")
            if not row_label or not col_label:
                continue
            cols = rows_map.setdefault(row_label, [])
            if col_label not in cols:
                cols.append(col_label)
        if rows_map:
            return [
                {
                    "id": f"{base_id}_r{r_idx}_{_slugify(row_label, 18)}",
                    "label": label,
                    "row_label": row_label,
                    "type": "grid_checkbox",
                    "required": required,
                    "min_select": 1 if required else 0,
                    "max_select": 1,
                    "options": cols,
                    "description": "Pick exactly 1 option matching the persona's stance.",
                }
                for r_idx, (row_label, cols) in enumerate(rows_map.items(), start=1)
            ]

    # 2. Linear scale (all radio values are integers)
    radios = container.locator('[role="radio"]')
    if radios.count() > 0:
        raw_vals: list[str] = []
        has_other = False
        for idx in range(radios.count()):
            ctl = radios.nth(idx)
            if _is_other_write_in(ctl):
                has_other = True
                continue
            val = _extract_choice_label(ctl, "data-value")
            if val:
                raw_vals.append(val)

        int_vals: list[int] = []
        all_ints = bool(raw_vals)
        for v in raw_vals:
            try:
                int_vals.append(int(v))
            except ValueError:
                all_ints = False
                break

        if all_ints and len(int_vals) >= 2 and not has_other:
            return [
                {
                    "id": base_id,
                    "label": label,
                    "type": "scale",
                    "required": required,
                    "scale_min": min(int_vals),
                    "scale_max": max(int_vals),
                    "description": f"Integer rating from {min(int_vals)} to {max(int_vals)}.",
                }
            ]

        unique_opts = list(dict.fromkeys(raw_vals))
        if unique_opts:
            item: dict[str, Any] = {
                "id": base_id,
                "label": label,
                "type": "radio",
                "required": required,
                "options": unique_opts,
            }
            if has_other:
                item["description"] = "Pick one of the listed options (do not use Other write-in)."
                warnings.append(f"Skipped 'Other:' write-in option for '{label}'.")
            return [item]

    # 3. Checkbox
    checkboxes = container.locator('[role="checkbox"]')
    if checkboxes.count() > 0:
        opts: list[str] = []
        has_other = False
        for idx in range(checkboxes.count()):
            ctl = checkboxes.nth(idx)
            if _is_other_write_in(ctl):
                has_other = True
                continue
            val = _extract_choice_label(ctl, "data-answer-value")
            if val and val not in opts:
                opts.append(val)

        if opts:
            min_sel, max_sel = _detect_select_bounds(label)
            if required and (min_sel is None or min_sel < 1):
                min_sel = 1
            item = {
                "id": base_id,
                "label": label,
                "type": "checkbox",
                "required": required,
                "options": opts,
            }
            if min_sel is not None:
                item["min_select"] = min_sel
            if max_sel is not None:
                item["max_select"] = max_sel

            notes: list[str] = []
            if min_sel and max_sel:
                notes.append(f"Select {min_sel} to {max_sel} options.")
            elif min_sel and min_sel > 1:
                notes.append(f"Select at least {min_sel} options.")
            elif max_sel:
                notes.append(f"Select up to {max_sel} options.")
            if any(_is_exclusive_option(o) for o in opts):
                notes.append("Never combine 'None'/'No noticeable' exclusive options with other options.")
            if has_other:
                notes.append("Do not use Other write-in.")
                warnings.append(f"Skipped 'Other:' write-in option for '{label}'.")
            if notes:
                item["description"] = " ".join(notes)
            return [item]

    # 4. Dropdown
    listbox = container.locator('[role="listbox"]').first
    if listbox.count() > 0:
        listbox.scroll_into_view_if_needed()
        listbox.click()
        opts = []
        try:
            page.locator('[role="option"]:visible').first.wait_for(state="visible", timeout=5_000)
            candidates = page.locator('[role="option"]:visible')
            for idx in range(candidates.count()):
                cand = candidates.nth(idx)
                text = _normalize_text(cand.get_attribute("data-value") or cand.inner_text())
                if text and text.lower() != "choose" and text not in opts:
                    opts.append(text)
        finally:
            page.keyboard.press("Escape")
            page.wait_for_timeout(150)

        if opts:
            return [
                {
                    "id": base_id,
                    "label": label,
                    "type": "dropdown",
                    "required": required,
                    "options": opts,
                }
            ]
        warnings.append(f"Could not extract dropdown options for '{label}'.")
        return []

    # 5. Date
    if container.locator('input[type="date"]').count() > 0:
        return [
            {
                "id": base_id,
                "label": label,
                "type": "date",
                "required": required,
                "description": "Synthetic date in YYYY-MM-DD format consistent with the persona.",
            }
        ]

    # 6. Paragraph
    if container.locator("textarea").count() > 0:
        return [
            {
                "id": base_id,
                "label": label,
                "type": "paragraph",
                "required": required,
                "description": "1-3 natural sentences reflecting the persona's background and tone.",
            }
        ]

    # 7. Short text
    if container.locator(
        'input[type="text"], input[type="email"], input[type="url"], input[type="number"], input.whsOnd'
    ).count() > 0:
        item = {
            "id": base_id,
            "label": label,
            "type": "short_text",
            "required": required,
        }
        low = label.lower()
        if "email" in low:
            item["description"] = "Realistic synthetic email address using @example.com."
        elif "postal" in low or "zip" in low or "pin code" in low or "pincode" in low:
            item["description"] = "City/location with a realistic postal code consistent with the persona."
        return [item]

    warnings.append(f"Skipped unsupported control layout for '{label}'.")
    return []


def scrape_google_form_schema(
    form_url: str,
    output_path: Path,
    *,
    headless: bool = True,
) -> tuple[FormSchema, int, list[str]]:
    """Inspect all pages of a Google Form and write a validated FormSchema JSON file.

    Never clicks Submit. Returns `(schema, page_count, warnings)`.
    """
    questions: list[dict[str, Any]] = []
    warnings: list[str] = []
    form_title = "Google Form"
    page_count = 0
    counter = 0

    next_pattern = _exact_button_pattern("Next")
    submit_pattern = _exact_button_pattern("Submit")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
        try:
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            context.set_default_timeout(DEFAULT_TIMEOUT_MS)
            page = context.new_page()

            response = page.goto(form_url, wait_until="domcontentloaded")
            if response is not None and response.status >= 400:
                raise RuntimeError(f"Form URL returned HTTP {response.status}: {form_url}")

            page.wait_for_selector('[role="listitem"]', timeout=DEFAULT_TIMEOUT_MS)

            title_el = page.locator('[role="heading"][aria-level="1"]').first
            if title_el.count() > 0:
                extracted_title = _normalize_text(title_el.inner_text())
                if extracted_title:
                    form_title = extracted_title
            else:
                doc_title = page.title().replace(" - Google Forms", "").strip()
                if doc_title:
                    form_title = doc_title

            for page_num in range(1, MAX_FORM_PAGES + 1):
                page_count = page_num
                page.wait_for_selector('[role="listitem"]', timeout=DEFAULT_TIMEOUT_MS)
                sig_before = _page_signature(page)

                containers = page.locator('[role="listitem"]')
                page_items_for_nav: list[tuple[Locator, list[dict[str, Any]]]] = []

                for idx in range(containers.count()):
                    container = containers.nth(idx)
                    if not container.is_visible():
                        continue
                    counter += 1
                    extracted = _extract_question_items(page, container, counter, warnings)
                    if extracted:
                        questions.extend(extracted)
                        page_items_for_nav.append((container, extracted))
                    else:
                        counter -= 1

                next_btn = page.get_by_role("button", name=next_pattern)
                submit_btn = page.get_by_role("button", name=submit_pattern)

                if submit_btn.count() > 0 and submit_btn.first.is_visible() and not (
                    next_btn.count() > 0 and next_btn.first.is_visible()
                ):
                    break

                if next_btn.count() > 0 and next_btn.first.is_visible():
                    for container, extracted in page_items_for_nav:
                        _fill_temp_value_to_advance(page, container, extracted)

                    next_btn.first.scroll_into_view_if_needed()
                    next_btn.first.click()

                    advanced = False
                    elapsed = 0
                    while elapsed < DEFAULT_TIMEOUT_MS:
                        page.wait_for_timeout(250)
                        elapsed += 250
                        if _page_signature(page) != sig_before:
                            advanced = True
                            break
                    if not advanced:
                        warnings.append(
                            f"Stopped at page {page_num}: could not auto-advance past Next "
                            "(likely custom validation on a required field). "
                            "You can review or edit the generated JSON schema before running."
                        )
                        break
                else:
                    break
        finally:
            browser.close()

    if not questions:
        raise ValueError(
            "No supported questions were detected on this Google Form URL. "
            "Check that the URL is a public /viewform link (not /edit)."
        )

    schema_dict: dict[str, Any] = {
        "form_title": form_title,
        "confirmation_text": "Your response has been recorded",
        "next_button_text": "Next",
        "submit_button_text": "Submit",
        "questions": questions,
    }
    schema = FormSchema.model_validate(schema_dict)
    write_json_atomic(output_path, schema.model_dump(exclude_none=True))
    return schema, page_count, warnings


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    """Write formatted JSON atomically so partial writes never corrupt config files."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.stem}_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
