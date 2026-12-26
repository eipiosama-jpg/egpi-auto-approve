"""Automate approving all pending Team Planned Visits on EGPI CRM.

Reads credentials from environment variables (EGPI_USERNAME, EGPI_PASSWORD),
with optional local .env support via python-dotenv.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from dotenv import load_dotenv
from playwright.sync_api import Dialog, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

# ---------------------------------------------------------------------------
# Configuration & Verified Selectors (EGPI CRM)
# ---------------------------------------------------------------------------
TEAM_APPROVALS_URL = (
    "https://wh-egpi.com/planned-visits"
    "?view=team&search=&approval_status=pending&completion_status=pending"
)

# Login page (https://wh-egpi.com/)
LOGIN_FORM_SELECTOR = "form#loginForm"
USERNAME_INPUT_SELECTOR = 'form#loginForm input#email[name="email"]'
PASSWORD_INPUT_SELECTOR = 'form#loginForm input#password[name="password"]'
LOGIN_SUBMIT_SELECTOR = 'form#loginForm button[type="submit"]'

# Team Approvals page
APPROVAL_STATUS_SELECT = "select#approval_status"
COMPLETION_STATUS_SELECT = "select#completion_status"
DATE_FROM_INPUT = "input#date_from"
DATE_TO_INPUT = "input#date_to"

SELECT_ALL_CHECKBOX = "input#select-all"
ROW_CHECKBOX_SELECTOR = "input.visit-checkbox"
CHECKED_ROW_CHECKBOX_SELECTOR = "input.visit-checkbox:checked"
BULK_ACTIONS_PANEL = "#bulk-actions-panel"
BULK_APPROVE_BUTTON = "button#bulk-approve-btn"
PLAN_LOCK_MODAL = "#planLockModal.show"
EMPTY_STATE_TEXT = "No planned visits found."

# Timing & safety caps
DEFAULT_TIMEOUT_MS = 30_000
SELECT_ALL_INIT_WAIT_MS = 1_200  # Page re-binds #select-all via setTimeout(..., 500)
DEFAULT_MAX_ITERATIONS = 50
ARTIFACTS_DIR = Path("artifacts")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("egpi-auto-approve")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Automatically approve all pending team visits on EGPI CRM."
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Run Chromium with a visible browser window for local debugging.",
    )
    parser.add_argument(
        "--max-iterations",
        type=int,
        default=DEFAULT_MAX_ITERATIONS,
        help=f"Safety cap on approval batches (default: {DEFAULT_MAX_ITERATIONS}).",
    )
    return parser.parse_args()


def load_credentials() -> tuple[str, str]:
    """Load credentials from environment / local .env without logging them."""
    load_dotenv()
    username = os.getenv("EGPI_USERNAME", "").strip()
    password = os.getenv("EGPI_PASSWORD", "")

    if not username or not password:
        raise RuntimeError(
            "Missing credentials. Set EGPI_USERNAME and EGPI_PASSWORD in the "
            "environment or a local .env file."
        )
    return username, password


def save_error_screenshot(page: Page | None, label: str = "error") -> Path | None:
    """Capture a full-page screenshot into artifacts/ only on failure."""
    if page is None:
        return None
    try:
        ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        screenshot_path = ARTIFACTS_DIR / f"{label}_{timestamp}.png"
        page.screenshot(path=str(screenshot_path), full_page=True)
        logger.info("Saved error screenshot to %s", screenshot_path)
        return screenshot_path
    except Exception as exc:
        logger.warning("Could not save error screenshot: %s", exc)
        return None


def is_login_page(page: Page) -> bool:
    return page.locator(LOGIN_FORM_SELECTOR).count() > 0


def safe_goto(page: Page, url: str, retries: int = 3) -> None:
    """Navigate to url with retries for transient redirects or network hiccups."""
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=DEFAULT_TIMEOUT_MS)
            return
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                logger.warning(
                    "Navigation attempt %d/%d failed (%s); retrying...",
                    attempt,
                    retries,
                    exc,
                )
                page.wait_for_timeout(2_000)
    raise RuntimeError(f"Navigation to {url} failed after {retries} attempts: {last_exc}")


def ensure_logged_in(page: Page, username: str, password: str) -> None:
    """Navigate to Team Approvals and log in if redirected to the login page."""
    logger.info("Navigating to EGPI CRM Team Approvals page...")
    safe_goto(page, TEAM_APPROVALS_URL)

    if not is_login_page(page):
        logger.info("Already authenticated.")
        return

    logger.info("Redirected to login page; signing in...")
    page.locator(USERNAME_INPUT_SELECTOR).wait_for(state="visible")
    page.locator(USERNAME_INPUT_SELECTOR).fill(username)
    page.locator(PASSWORD_INPUT_SELECTOR).fill(password)

    with page.expect_navigation(wait_until="domcontentloaded"):
        page.locator(LOGIN_SUBMIT_SELECTOR).click()

    if is_login_page(page):
        raise RuntimeError(
            "Login failed: still on the EGPI login page after submitting credentials."
        )

    # Allow any post-login dashboard redirect/scripts to settle before navigating.
    try:
        page.wait_for_load_state("networkidle", timeout=10_000)
    except PlaywrightTimeoutError:
        pass

    logger.info("Login succeeded. Navigating to Team Approvals URL...")
    safe_goto(page, TEAM_APPROVALS_URL)

    if is_login_page(page):
        raise RuntimeError(
            "Session was not preserved: redirected back to login page."
        )


def verify_filters(page: Page) -> None:
    """Ensure Team Approvals view and pending filters are active with empty dates."""
    parsed = urlparse(page.url)
    params = parse_qs(parsed.query)

    url_ok = (
        parsed.path.rstrip("/") == "/planned-visits"
        and params.get("view") == ["team"]
        and params.get("approval_status") == ["pending"]
        and params.get("completion_status") == ["pending"]
        and not params.get("date_from", [""])[0]
        and not params.get("date_to", [""])[0]
    )

    if not url_ok:
        logger.info("URL parameters drifted (%s); re-navigating to target URL.", page.url)
        safe_goto(page, TEAM_APPROVALS_URL)

    page.locator(APPROVAL_STATUS_SELECT).wait_for(state="attached")

    approval_val = page.locator(APPROVAL_STATUS_SELECT).input_value()
    completion_val = page.locator(COMPLETION_STATUS_SELECT).input_value()
    date_from_val = page.locator(DATE_FROM_INPUT).input_value()
    date_to_val = page.locator(DATE_TO_INPUT).input_value()

    if (
        approval_val != "pending"
        or completion_val != "pending"
        or date_from_val != ""
        or date_to_val != ""
    ):
        raise RuntimeError(
            "Filter verification failed: "
            f"approval_status={approval_val!r}, "
            f"completion_status={completion_val!r}, "
            f"date_from={date_from_val!r}, "
            f"date_to={date_to_val!r}"
        )


def select_all_rows(page: Page) -> int:
    """Click #select-all after the page's 500ms handler re-bind and verify selection."""
    # EGPI runs setTimeout(initializeSelectAllFunctionality, 500) on DOMContentLoaded,
    # which clones and replaces #select-all. Wait for it to settle before interacting.
    page.wait_for_timeout(SELECT_ALL_INIT_WAIT_MS)

    select_all = page.locator(SELECT_ALL_CHECKBOX)
    select_all.wait_for(state="visible")
    select_all.check()

    checked_count = page.locator(CHECKED_ROW_CHECKBOX_SELECTOR).count()
    if checked_count == 0:
        # Retry once in case DOMContentLoaded initialization took slightly longer.
        logger.info("Retrying select-all checkbox after brief pause...")
        page.wait_for_timeout(800)
        select_all.click()
        checked_count = page.locator(CHECKED_ROW_CHECKBOX_SELECTOR).count()

    if checked_count == 0:
        raise RuntimeError(
            "Select-all checkbox did not select any '.visit-checkbox' rows."
        )

    page.locator(BULK_ACTIONS_PANEL).wait_for(state="visible")
    return checked_count


def approve_all_pending_visits(
    page: Page, max_iterations: int
) -> tuple[int, int]:
    """Approve pending team visits batch by batch until none remain."""
    def handle_dialog(dialog: Dialog) -> None:
        logger.info("Auto-accepting browser %s dialog: %s", dialog.type, dialog.message)
        dialog.accept()

    # Attach dialog handler before any approve click so both the native confirm()
    # and the post-approval alert() are accepted automatically.
    page.on("dialog", handle_dialog)

    batches_approved = 0
    total_visits_approved = 0

    for iteration in range(1, max_iterations + 1):
        verify_filters(page)

        empty_state = page.get_by_text(EMPTY_STATE_TEXT, exact=True)
        row_checkboxes = page.locator(ROW_CHECKBOX_SELECTOR)

        if empty_state.is_visible() or row_checkboxes.count() == 0:
            logger.info("No pending visits remaining ('%s').", EMPTY_STATE_TEXT)
            return batches_approved, total_visits_approved

        available_rows = row_checkboxes.count()
        logger.info(
            "Batch %d: found %d pending visit(s) on current page.",
            iteration,
            available_rows,
        )

        selected_count = select_all_rows(page)
        approve_btn = page.locator(BULK_APPROVE_BUTTON)
        approve_btn.wait_for(state="visible")

        logger.info(
            "Batch %d: clicking 'Approve Selected' for %d visit(s)...",
            iteration,
            selected_count,
        )

        # Clicking #bulk-approve-btn triggers:
        #   1. window.confirm(...) -> auto-accepted
        #   2. POST /planned-visits/bulk-action
        #   3. window.alert(...) -> auto-accepted
        #   4. window.location.reload()
        with page.expect_response(
            lambda resp: "/planned-visits/bulk-action" in resp.url
            and resp.request.method == "POST",
            timeout=DEFAULT_TIMEOUT_MS,
        ) as response_info:
            approve_btn.click()

        response = response_info.value
        if response.status == 422:
            raise RuntimeError(
                "Bulk approve returned HTTP 422 (possible plan-lock restriction)."
            )
        if not response.ok:
            raise RuntimeError(
                f"Bulk approve request failed with HTTP {response.status}."
            )

        if page.locator(PLAN_LOCK_MODAL).is_visible():
            raise RuntimeError(
                "Plan lock modal appeared during approval; manual reason required."
            )

        # Wait for the post-approval alert() to be accepted and window.location.reload() to complete.
        page.wait_for_timeout(1_500)
        try:
            page.wait_for_load_state("networkidle", timeout=DEFAULT_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            page.wait_for_load_state("domcontentloaded", timeout=DEFAULT_TIMEOUT_MS)

        batches_approved += 1
        total_visits_approved += selected_count
        logger.info(
            "Batch %d complete. Running total: %d visit(s) across %d batch(es).",
            iteration,
            total_visits_approved,
            batches_approved,
        )

    raise RuntimeError(
        f"Reached safety cap of {max_iterations} iterations with pending visits still remaining."
    )


def main() -> int:
    args = parse_args()
    try:
        username, password = load_credentials()
    except Exception as exc:
        logger.error("%s", exc)
        return 1

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=not args.headed)
        context = browser.new_context(viewport={"width": 1366, "height": 900})
        page = context.new_page()
        page.set_default_timeout(DEFAULT_TIMEOUT_MS)
        try:
            ensure_logged_in(page, username, password)
            batches, total_visits = approve_all_pending_visits(
                page, max_iterations=args.max_iterations
            )

            if total_visits == 0:
                logger.info("Summary: 0 pending team visits found. Nothing to approve.")
            else:
                logger.info(
                    "Summary: approved %d pending team visit(s) across %d batch(es).",
                    total_visits,
                    batches,
                )
            return 0
        except Exception as exc:
            logger.error("Automation failed: %s", exc)
            save_error_screenshot(page, label="egpi_error")
            return 1
        finally:
            context.close()
            browser.close()


if __name__ == "__main__":
    sys.exit(main())
