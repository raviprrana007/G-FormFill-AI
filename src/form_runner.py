"""Playwright automation engine for filling and submitting Google Forms."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

from playwright.sync_api import Browser, BrowserContext, Locator, Page, Playwright, expect, sync_playwright

from .models import AnswerItem, FormQuestion, FormSchema

MAX_FORM_PAGES = 20
DEFAULT_TIMEOUT_MS = 15_000
CONFIRMATION_TIMEOUT_MS = 20_000


class FormRunnerError(RuntimeError):
    """Raised when Playwright cannot locate, fill, advance, or confirm a Google Form."""


def _normalize_text(text: str) -> str:
    """Normalize whitespace and strip trailing required asterisks from form labels."""
    collapsed = re.sub(r"\s+", " ", text).strip()
    collapsed = re.sub(r"\s*\*+$", "", collapsed).strip()
    return collapsed


def _exact_button_pattern(label: str) -> re.Pattern[str]:
    """Build a case-insensitive exact-match regex for Google Forms navigation buttons."""
    return re.compile(rf"^\s*{re.escape(label.strip())}\s*$", re.IGNORECASE)


class GoogleFormRunner:
    """Manages isolated Playwright browser contexts to submit Google Forms responses."""

    def __init__(
        self,
        headless: bool = False,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        confirmation_timeout_ms: int = CONFIRMATION_TIMEOUT_MS,
    ) -> None:
        self.headless = headless
        self.timeout_ms = timeout_ms
        self.confirmation_timeout_ms = confirmation_timeout_ms

        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._active_context: BrowserContext | None = None
        self._active_page: Page | None = None

    @property
    def active_page(self) -> Page | None:
        """Return the currently open Playwright page, if any."""
        return self._active_page

    def start(self) -> None:
        """Launch Playwright and a fresh Chromium browser instance."""
        if self._playwright is None:
            self._playwright = sync_playwright().start()
        if self._browser is None:
            self._browser = self._playwright.chromium.launch(headless=self.headless)

    def reset_browser(self) -> None:
        """Close the active context and relaunch Chromium to prevent memory bloat."""
        self.close_active_context()
        if self._browser is not None:
            try:
                self._browser.close()
            finally:
                self._browser = None
        self.start()

    def close_active_context(self) -> None:
        """Close the current isolated browser context and page, if open."""
        self._active_page = None
        if self._active_context is not None:
            try:
                self._active_context.close()
            finally:
                self._active_context = None

    def close(self) -> None:
        """Tear down active context, browser instance, and Playwright runtime."""
        self.close_active_context()
        if self._browser is not None:
            try:
                self._browser.close()
            finally:
                self._browser = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            finally:
                self._playwright = None

    def capture_error_screenshot(self, destination: Path) -> bool:
        """Capture a full-page screenshot of the active page if available."""
        page = self._active_page
        if page is None or page.is_closed():
            return False
        destination.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(destination), full_page=True)
        return True

    def open_isolated_page(self, form_url: str) -> Page:
        """Create a fresh incognito-like context and navigate to the form URL."""
        self.start()
        assert self._browser is not None
        self.close_active_context()

        context = self._browser.new_context(viewport={"width": 1280, "height": 900})
        context.set_default_timeout(self.timeout_ms)
        page = context.new_page()

        self._active_context = context
        self._active_page = page

        response = page.goto(form_url, wait_until="domcontentloaded")
        if response is not None and response.status >= 400:
            raise FormRunnerError(f"Form URL returned HTTP {response.status}: {form_url}")

        page.wait_for_selector('[role="listitem"]', timeout=self.timeout_ms)
        return page

    def submit_form(
        self,
        form_url: str,
        schema: FormSchema,
        answers_by_id: dict[str, AnswerItem],
    ) -> None:
        """Open a fresh context, fill all pages of a Google Form, submit, and confirm.

        On exception, leaves `self._active_page` open so the caller can capture a
        failure screenshot before calling `close_active_context()`.
        """
        page = self.open_isolated_page(form_url)
        questions_by_id: dict[str, FormQuestion] = {q.id: q for q in schema.questions}
        filled_ids: set[str] = set()

        next_pattern = _exact_button_pattern(schema.next_button_text)
        submit_pattern = _exact_button_pattern(schema.submit_button_text)

        for _page_num in range(1, MAX_FORM_PAGES + 1):
            page.wait_for_selector('[role="listitem"]', timeout=self.timeout_ms)
            page_signature_before = self._get_page_signature(page)

            # Fill every question visible on this page that has not been filled yet.
            visible_containers = self._map_visible_question_containers(page)
            for question in schema.questions:
                if question.id in filled_ids:
                    continue
                if question.id not in answers_by_id:
                    continue
                container = self._find_container_for_label(visible_containers, question.label)
                if container is None:
                    continue

                self._fill_question(page, container, question, answers_by_id[question.id])
                filled_ids.add(question.id)

            next_button = page.get_by_role("button", name=next_pattern)
            if next_button.count() > 0 and next_button.first.is_visible():
                next_button.first.scroll_into_view_if_needed()
                next_button.first.click()
                self._wait_for_page_advance(page, page_signature_before)
                continue

            submit_button = page.get_by_role("button", name=submit_pattern)
            if submit_button.count() > 0 and submit_button.first.is_visible():
                missing_required = [
                    q.label
                    for q in schema.questions
                    if q.required and q.id not in filled_ids
                ]
                if missing_required:
                    raise FormRunnerError(
                        "Reached Submit button with unfilled required questions: "
                        + ", ".join(repr(label) for label in missing_required)
                    )

                missing_optional = [
                    q.label
                    for q in schema.questions
                    if (not q.required) and q.id in answers_by_id and q.id not in filled_ids
                    and answers_by_id[q.id].resolved_value not in (None, "", [])
                ]
                if missing_optional:
                    raise FormRunnerError(
                        "Reached Submit button with unfilled answered questions: "
                        + ", ".join(repr(label) for label in missing_optional)
                    )

                submit_button.first.scroll_into_view_if_needed()
                submit_button.first.click()
                self._verify_confirmation(page, schema.confirmation_text)
                self.close_active_context()
                return

            unmatched = [
                questions_by_id[q_id].label
                for q_id in questions_by_id
                if q_id not in filled_ids
            ]
            raise FormRunnerError(
                f"Neither '{schema.next_button_text}' nor '{schema.submit_button_text}' button "
                f"was visible. Remaining unfilled questions: {unmatched}"
            )

        raise FormRunnerError(
            f"Exceeded maximum form page limit ({MAX_FORM_PAGES}) without reaching Submit."
        )

    def _map_visible_question_containers(self, page: Page) -> list[tuple[str, Locator]]:
        """Collect visible `role="listitem"` containers paired with their normalized label."""
        items = page.locator('[role="listitem"]')
        count = items.count()
        mapped: list[tuple[str, Locator]] = []

        for idx in range(count):
            container = items.nth(idx)
            if not container.is_visible():
                continue

            heading = container.locator('[role="heading"]')
            raw_label = ""
            if heading.count() > 0:
                raw_label = heading.first.inner_text()
            else:
                text = container.inner_text().strip()
                raw_label = text.splitlines()[0] if text else ""

            normalized = _normalize_text(raw_label)
            if normalized:
                mapped.append((normalized, container))

        return mapped

    @staticmethod
    def _find_container_for_label(
        visible_containers: list[tuple[str, Locator]],
        target_label: str,
    ) -> Locator | None:
        """Anchor a question container by its visible label text."""
        normalized_target = _normalize_text(target_label).lower()

        exact_matches = [
            container
            for label, container in visible_containers
            if label.lower() == normalized_target
        ]
        if len(exact_matches) == 1:
            return exact_matches[0]
        if len(exact_matches) > 1:
            raise FormRunnerError(
                f"Ambiguous form question label '{target_label}': matched {len(exact_matches)} containers."
            )

        partial_matches = [
            container
            for label, container in visible_containers
            if normalized_target in label.lower()
        ]
        if len(partial_matches) == 1:
            return partial_matches[0]
        if len(partial_matches) > 1:
            raise FormRunnerError(
                f"Ambiguous partial match for question label '{target_label}': "
                f"matched {len(partial_matches)} containers."
            )

        return None

    def _fill_question(
        self,
        page: Page,
        container: Locator,
        question: FormQuestion,
        answer: AnswerItem,
    ) -> None:
        """Dispatch filling logic based on the question input type."""
        container.scroll_into_view_if_needed()

        if question.type == "short_text":
            if answer.text_value is None or not answer.text_value.strip():
                if question.required:
                    raise FormRunnerError(f"Empty short_text answer for '{question.label}'.")
                return
            self._fill_short_text(container, question.label, answer.text_value)

        elif question.type == "paragraph":
            if answer.text_value is None or not answer.text_value.strip():
                if question.required:
                    raise FormRunnerError(f"Empty paragraph answer for '{question.label}'.")
                return
            self._fill_paragraph(container, question.label, answer.text_value)

        elif question.type == "date":
            if answer.text_value is None or not answer.text_value.strip():
                if question.required:
                    raise FormRunnerError(f"Empty date answer for '{question.label}'.")
                return
            self._fill_date(container, question.label, answer.text_value.strip())

        elif question.type == "radio":
            if answer.text_value is None or not answer.text_value.strip():
                if question.required:
                    raise FormRunnerError(f"Empty radio answer for '{question.label}'.")
                return
            self._fill_radio(container, question.label, answer.text_value)

        elif question.type == "checkbox":
            values = answer.list_value or []
            if not values:
                if question.required:
                    raise FormRunnerError(f"Empty checkbox answer for '{question.label}'.")
                return
            self._fill_checkbox(container, question.label, values)

        elif question.type == "dropdown":
            if answer.text_value is None or not answer.text_value.strip():
                if question.required:
                    raise FormRunnerError(f"Empty dropdown answer for '{question.label}'.")
                return
            self._fill_dropdown(page, container, question.label, answer.text_value)

        elif question.type == "scale":
            if answer.text_value is None or not answer.text_value.strip():
                if question.required:
                    raise FormRunnerError(f"Empty scale answer for '{question.label}'.")
                return
            self._fill_scale(container, question.label, answer.text_value.strip())

        elif question.type == "grid_radio":
            if answer.text_value is None or not answer.text_value.strip():
                if question.required:
                    raise FormRunnerError(f"Empty grid_radio answer for '{question.label}' row '{question.row_label}'.")
                return
            assert question.row_label is not None
            self._fill_grid_choice(
                container,
                question.label,
                question.row_label,
                role="radio",
                options=[answer.text_value],
            )

        elif question.type == "grid_checkbox":
            values = answer.list_value or []
            if not values:
                if question.required:
                    raise FormRunnerError(
                        f"Empty grid_checkbox answer for '{question.label}' row '{question.row_label}'."
                    )
                return
            assert question.row_label is not None
            self._fill_grid_choice(
                container,
                question.label,
                question.row_label,
                role="checkbox",
                options=values,
            )

        else:
            raise FormRunnerError(f"Unsupported question type '{question.type}' for '{question.label}'.")

    def _fill_date(self, container: Locator, label: str, iso_date: str) -> None:
        field = container.locator('input[type="date"]').first
        if field.count() > 0:
            field.fill(iso_date)
            return
        fallback = container.locator('input[type="text"], input.whsOnd').first
        if fallback.count() == 0:
            raise FormRunnerError(f"Could not find date input for '{label}'.")
        fallback.fill(iso_date)

    def _fill_grid_choice(
        self,
        container: Locator,
        label: str,
        row_label: str,
        *,
        role: Literal["radio", "checkbox"],
        options: list[str],
    ) -> None:
        """Select one or more columns for a specific row inside a Google Forms grid."""
        row_norm = _normalize_text(row_label).lower()
        group_role = "radiogroup" if role == "radio" else "group"
        attr_name = "data-value" if role == "radio" else "data-answer-value"

        row_container: Locator | None = None
        groups = container.locator(f'[role="{group_role}"]')
        for idx in range(groups.count()):
            grp = groups.nth(idx)
            grp_label = _normalize_text(grp.get_attribute("aria-label") or "").lower()
            if grp_label == row_norm or (row_norm and row_norm in grp_label):
                row_container = grp
                break

        for option in options:
            opt_norm = _normalize_text(option).lower()
            target: Locator | None = None

            if row_container is not None:
                target = self._locate_choice_control(row_container, role=role, option=option)
                if target is None:
                    # Google Forms grid cells often use "<column>, response for <row>".
                    controls = row_container.locator(f'[role="{role}"]')
                    for idx in range(controls.count()):
                        ctl = controls.nth(idx)
                        aria = _normalize_text(ctl.get_attribute("aria-label") or "").lower()
                        val_attr = _normalize_text(ctl.get_attribute(attr_name) or "").lower()
                        if val_attr == opt_norm or aria.startswith(f"{opt_norm},") or aria == opt_norm:
                            target = ctl
                            break

            if target is None:
                # Fallback across entire grid container matching both column and row in aria-label.
                controls = container.locator(f'[role="{role}"]')
                for idx in range(controls.count()):
                    ctl = controls.nth(idx)
                    aria = _normalize_text(ctl.get_attribute("aria-label") or "").lower()
                    val_attr = _normalize_text(ctl.get_attribute(attr_name) or "").lower()
                    if row_norm in aria and (
                        val_attr == opt_norm
                        or aria.startswith(f"{opt_norm},")
                        or aria.startswith(f"{opt_norm} ")
                    ):
                        target = ctl
                        break

            if target is None:
                raise FormRunnerError(
                    f"Could not find grid {role} option '{option}' for row '{row_label}' in '{label}'."
                )

            target.scroll_into_view_if_needed()
            if role == "radio" or target.get_attribute("aria-checked") != "true":
                target.click()
            try:
                expect(target).to_have_attribute("aria-checked", "true", timeout=3_000)
            except AssertionError as exc:
                checked = target.get_attribute("aria-checked")
                raise FormRunnerError(
                    f"Grid {role} option '{option}' for row '{row_label}' in '{label}' "
                    f"did not register as selected (aria-checked={checked!r})."
                ) from exc

    def _fill_short_text(self, container: Locator, label: str, value: str) -> None:
        field = container.locator(
            'input[type="text"], input[type="email"], input[type="url"], input[type="number"], input.whsOnd'
        ).first
        if field.count() == 0:
            raise FormRunnerError(f"Could not find short_text input for '{label}'.")
        field.fill(value)

    def _fill_paragraph(self, container: Locator, label: str, value: str) -> None:
        field = container.locator("textarea").first
        if field.count() == 0:
            raise FormRunnerError(f"Could not find paragraph textarea for '{label}'.")
        field.fill(value)

    def _fill_radio(self, container: Locator, label: str, option: str) -> None:
        radio = self._locate_choice_control(container, role="radio", option=option)
        if radio is None:
            raise FormRunnerError(f"Could not find radio option '{option}' for '{label}'.")
        radio.scroll_into_view_if_needed()
        radio.click()
        try:
            expect(radio).to_have_attribute("aria-checked", "true", timeout=3_000)
        except AssertionError as exc:
            checked = radio.get_attribute("aria-checked")
            raise FormRunnerError(
                f"Radio option '{option}' for '{label}' did not register as selected (aria-checked={checked!r})."
            ) from exc

    def _fill_checkbox(self, container: Locator, label: str, options: list[str]) -> None:
        for option in options:
            checkbox = self._locate_choice_control(container, role="checkbox", option=option)
            if checkbox is None:
                raise FormRunnerError(f"Could not find checkbox option '{option}' for '{label}'.")
            checkbox.scroll_into_view_if_needed()
            if checkbox.get_attribute("aria-checked") != "true":
                checkbox.click()
            try:
                expect(checkbox).to_have_attribute("aria-checked", "true", timeout=3_000)
            except AssertionError as exc:
                checked = checkbox.get_attribute("aria-checked")
                raise FormRunnerError(
                    f"Checkbox option '{option}' for '{label}' did not register as checked "
                    f"(aria-checked={checked!r})."
                ) from exc

    def _fill_scale(self, container: Locator, label: str, value: str) -> None:
        radio = self._locate_choice_control(container, role="radio", option=value)
        if radio is None:
            raise FormRunnerError(f"Could not find scale value '{value}' for '{label}'.")
        radio.scroll_into_view_if_needed()
        radio.click()
        try:
            expect(radio).to_have_attribute("aria-checked", "true", timeout=3_000)
        except AssertionError as exc:
            checked = radio.get_attribute("aria-checked")
            raise FormRunnerError(
                f"Scale value '{value}' for '{label}' did not register as selected (aria-checked={checked!r})."
            ) from exc

    def _fill_dropdown(self, page: Page, container: Locator, label: str, option: str) -> None:
        listbox = container.locator('[role="listbox"]').first
        if listbox.count() == 0:
            raise FormRunnerError(f"Could not find dropdown listbox for '{label}'.")

        listbox.scroll_into_view_if_needed()
        listbox.click()

        option_locator = self._find_open_dropdown_option(page, container, option)
        if option_locator is None:
            raise FormRunnerError(f"Could not find dropdown option '{option}' for '{label}'.")

        option_locator.scroll_into_view_if_needed()
        option_locator.click()

        # Confirm the dropdown closed and reflects the chosen option.
        page.wait_for_timeout(200)
        selected_text = _normalize_text(listbox.inner_text())
        if _normalize_text(option).lower() not in selected_text.lower():
            raise FormRunnerError(
                f"Dropdown '{label}' did not update to '{option}' (current text: {selected_text!r})."
            )

    @staticmethod
    def _locate_choice_control(
        container: Locator,
        role: Literal["radio", "checkbox"],
        option: str,
    ) -> Locator | None:
        """Locate a radio or checkbox inside a question container without brittle IDs."""
        by_role = container.get_by_role(role, name=option, exact=True)
        if by_role.count() > 0:
            return by_role.first

        escaped_value = json.dumps(option)
        attr_name = "data-value" if role == "radio" else "data-answer-value"
        by_attr = container.locator(f'[role="{role}"][{attr_name}={escaped_value}]')
        if by_attr.count() > 0:
            return by_attr.first

        # Fallback: match the sibling/ancestor label text paired with the control.
        target_norm = _normalize_text(option).lower()
        controls = container.locator(f'[role="{role}"]')
        for idx in range(controls.count()):
            control = controls.nth(idx)
            aria_label = _normalize_text(control.get_attribute("aria-label") or "").lower()
            if aria_label == target_norm:
                return control
            data_val = _normalize_text(control.get_attribute(attr_name) or "").lower()
            if data_val == target_norm:
                return control

        return None

    def _find_open_dropdown_option(
        self,
        page: Page,
        container: Locator,
        option: str,
    ) -> Locator | None:
        """Find a visible matching dropdown option in either the container or floating popup."""
        target_norm = _normalize_text(option).lower()
        # Wait briefly for Google Forms' animated popup menu to render visible options.
        page.locator('[role="option"]:visible').first.wait_for(state="visible", timeout=self.timeout_ms)

        for scope in (container, page):
            options = scope.locator('[role="option"]:visible')
            count = options.count()
            for idx in range(count):
                candidate = options.nth(idx)
                data_val = _normalize_text(candidate.get_attribute("data-value") or "")
                text_val = _normalize_text(candidate.inner_text())
                if data_val.lower() == target_norm or text_val.lower() == target_norm:
                    return candidate

        return None

    @staticmethod
    def _get_page_signature(page: Page) -> str:
        """Build a lightweight snapshot of visible question headings to detect page advances."""
        headings = page.locator('[role="listitem"] [role="heading"]')
        parts: list[str] = []
        for idx in range(min(headings.count(), 15)):
            el = headings.nth(idx)
            if el.is_visible():
                parts.append(_normalize_text(el.inner_text()))
        return "|".join(parts)

    def _wait_for_page_advance(self, page: Page, previous_signature: str) -> None:
        """Wait until a multi-page Google Form advances past the previous page."""
        deadline_ms = self.timeout_ms
        step_ms = 250
        elapsed = 0

        while elapsed < deadline_ms:
            page.wait_for_timeout(step_ms)
            elapsed += step_ms
            current_signature = self._get_page_signature(page)
            if current_signature and current_signature != previous_signature:
                return

        raise FormRunnerError(
            "Timed out waiting for multi-page form to advance after clicking Next. "
            "Check for inline Google Forms validation errors in the failure screenshot."
        )

    def _verify_confirmation(self, page: Page, confirmation_text: str) -> None:
        """Verify that the Google Form confirmation message appears after clicking Submit."""
        pattern = re.compile(re.escape(confirmation_text.strip()), re.IGNORECASE)
        confirmation_locator = page.get_by_text(pattern)
        try:
            confirmation_locator.first.wait_for(
                state="visible",
                timeout=self.confirmation_timeout_ms,
            )
        except Exception as exc:
            raise FormRunnerError(
                f"Form submission was NOT confirmed: expected text {confirmation_text!r} "
                f"did not appear within {self.confirmation_timeout_ms}ms."
            ) from exc
