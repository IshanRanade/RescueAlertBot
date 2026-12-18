from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError, Error as PlaywrightError
import re
import requests
import signal
import socket
import time
import os
import sys
import json
from datetime import datetime, timezone, timedelta

from zoneinfo import ZoneInfo

import urllib3.util.connection

from blocklist import is_hospital_blocked

sys.stdout.reconfigure(line_buffering=True)


# Force IPv4 for all `requests`/urllib3 traffic (e.g. Telegram). Chromium is
# pinned to IPv4 separately via the --disable-ipv6 launch flag. All bot traffic
# exits through the WireGuard VPN, whose IPv6 path is unreliable, so we make
# urllib3's resolver hand back only IPv4 addresses.
def _allowed_gai_family_ipv4_only():
    return socket.AF_INET


urllib3.util.connection.allowed_gai_family = _allowed_gai_family_ipv4_only


LOCAL_TZ = ZoneInfo("America/Los_Angeles")


def log(msg):
    """Print with timestamp."""
    timestamp = datetime.now(LOCAL_TZ).strftime("%Y/%m/%d %H:%M:%S %Z")
    print(f"[{timestamp}] {msg}", flush=True)

# Global flag for graceful shutdown
SHUTDOWN_REQUESTED = False

# FAILSAFE: Hard max runtime (timer duration + 5 min buffer)
TIMER_DURATION = int(os.environ.get("TIMER_DURATION", 60 * 60))  # Default 1 hour
MAX_RUNTIME_SECONDS = TIMER_DURATION + 5 * 60  # Timer + 5 min buffer
BOT_START_TIME = time.time()


def check_hard_timeout():
    """Failsafe: Gracefully stop bot if it's been running too long (backup for timer)."""
    global SHUTDOWN_REQUESTED
    elapsed = time.time() - BOT_START_TIME
    if elapsed > MAX_RUNTIME_SECONDS:
        log(f"⛔ FAILSAFE: Bot exceeded max runtime ({MAX_RUNTIME_SECONDS}s). Shutting down gracefully.")
        SHUTDOWN_REQUESTED = True


def handle_shutdown(signum, frame):
    """Handle SIGTERM/SIGINT for graceful shutdown."""
    global SHUTDOWN_REQUESTED
    log(f"🛑 Received signal {signum}, shutting down gracefully...")
    SHUTDOWN_REQUESTED = True


def handle_timer_reset(signum, frame):
    """Handle SIGUSR1 to reset failsafe timer."""
    global BOT_START_TIME
    BOT_START_TIME = time.time()
    log("🔄 Failsafe timer reset.")


signal.signal(signal.SIGTERM, handle_shutdown)
signal.signal(signal.SIGINT, handle_shutdown)
signal.signal(signal.SIGUSR1, handle_timer_reset)

CASE_ACCEPTED_FILE = "case_accepted.json"
CASE_ACKNOWLEDGED_FILE = "case_acknowledged"
LOGIN_URL = "https://login.mysevaro.com"
HOME_URL = "https://login.mysevaro.com/app/UserHome"
# Synapse was redesigned ~Dec 10 2026 (new "sev-*" design system). The old
# top-bar link li.rescue-dashboard-container is gone; Rescue is now a toggle
# button in the top bar, and the sidebar items are aria-labelled buttons.
RESCUE_SELECTOR = 'button[role="tab"][data-sev-toggle-id="rescue"]'
WAITING_ROOM_SELECTOR = 'button.sev-main-navigation__item-btn[aria-label="Waiting room"]'
SYNAPSE_SELECTOR = '[data-se="app-card-title"][title="Synapse 2.0"]'

# New Rescue dashboard (app-rescue-dashboard): a sevaro-table with one row per
# case. Columns are keyed by data-sev-column-key. A case row always has a
# hospital cell, which also excludes any "no data" placeholder row.
RESCUE_DASHBOARD_INDICATOR = "app-rescue-dashboard"
ACTIVE_RESCUES_TAB = 'app-rescue-dashboard button[role="tab"][data-sev-tab-id="activeRescues"]'
# While the table loads it shows 10 placeholder rows (app-skeleton-cell) and
# the table wrapper has aria-busy="true". Those rows are NOT cases.
CASE_ROW_SELECTOR = (
    'app-rescue-dashboard tbody tr:has(td[data-sev-column-key="hospital"])'
    ':not(:has(app-skeleton-cell))'
)
TABLE_LOADING_SELECTOR = (
    'app-rescue-dashboard .rescue-dashboard__table[aria-busy="true"], '
    'app-rescue-dashboard app-skeleton-cell'
)
TABLE_LOAD_TIMEOUT_SECONDS = 20
MAX_CONSECUTIVE_LOAD_FAILURES = 5
ROW_HOSPITAL = '.rescue-dashboard__hospital-name'
ROW_HOSPITAL_AVATAR = '[data-dd-action-name="rescue-dashboard-hospital"] .sev-avatar'
ROW_PATIENT_AVATAR = '[data-dd-action-name="rescue-dashboard-patient-name"] .sev-avatar'
ROW_PATIENT_NAME = '[data-dd-action-name="rescue-dashboard-patient-name"] .sev-avatar__title'
ROW_PATIENT_MRN = '[data-dd-action-name="rescue-dashboard-patient-name"] .sev-avatar__subtitle'
ROW_ACTIONS = 'td[data-sev-column-key="actions"]'
ROW_NOT_CREDENTIALED = '.rescue-dashboard__blocked'  # "You're not credentialed for this hospital."
# Once a case has been accepted (triager assigned, e.g. "Waiting for Final Rec")
# it stays on Active Rescues with a "View case" button instead of Accept.
ROW_VIEW_CASE = '[data-dd-action-name="rescue-dashboard-view-case"]'
ACCEPT_TEXT = re.compile(r"^\s*Accept\b", re.I)

EMAIL = os.environ.get("EMAIL")
PASSWORD = os.environ.get("PASSWORD")
OTP = os.environ.get("OTP", "")
MS_EMAIL = os.environ.get("MS_EMAIL") or EMAIL
MS_PASSWORD = os.environ.get("MS_PASSWORD") or PASSWORD
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")


TELEGRAM_MAX_ATTEMPTS = int(os.environ.get("TELEGRAM_MAX_ATTEMPTS", 5))


def send_notification(msg):
    """Send Telegram notification, retrying transient failures with backoff.

    All bot traffic exits through the WireGuard VPN, where Telegram is reachable
    but ~3x slower and occasionally spikes past a tight timeout. A single blip
    should not kill the bot, so retry a few times before giving up.
    Returns True on success, False after all attempts fail."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log("Telegram disabled (missing token/chat id)")
        return False

    log(f"📤 Sending Telegram: {msg}")
    for attempt in range(1, TELEGRAM_MAX_ATTEMPTS + 1):
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                data={"chat_id": TELEGRAM_CHAT_ID, "text": msg},
                timeout=20,
            )
            if r.ok:
                log(f"📱 Telegram sent:\n{msg}")
                return True
            log(f"Telegram failed ({r.status_code}, attempt {attempt}/{TELEGRAM_MAX_ATTEMPTS}): {r.text}")
        except Exception as e:
            # requests puts the URL (which contains the bot token) in the error.
            err = str(e).replace(TELEGRAM_BOT_TOKEN, "<token>")
            log(f"Telegram error (attempt {attempt}/{TELEGRAM_MAX_ATTEMPTS}): {err}")

        if attempt < TELEGRAM_MAX_ATTEMPTS:
            backoff = min(2 ** attempt, 30)  # 2s, 4s, 8s, 16s, capped at 30s
            interruptible_sleep(backoff)

    log(f"❌ Telegram failed after {TELEGRAM_MAX_ATTEMPTS} attempts")
    return False


# Okta has shipped sign-in widget versions that use <input type="submit"> and
# versions that use <button type="submit">, so match either.
SUBMIT_SELECTOR = 'input[type="submit"]:visible, button[type="submit"]:visible'


def _submit_okta_step(page, field_selector):
    """Submit the current Okta step. Click a visible submit button, or press
    Enter in the field if there isn't one (Enter submits the form either way)."""
    button = page.locator(SUBMIT_SELECTOR).first
    try:
        button.click(timeout=5000)
    except PlaywrightTimeoutError:
        log("⚠️ No submit button found, pressing Enter instead")
        page.press(field_selector, "Enter")


def dump_login_failure(page, label="login_failed"):
    """Save HTML, a screenshot, and the URL so we can see which screen login got stuck on."""
    try:
        log(f"🌐 Login page URL ({label}): {page.url}")
    except Exception:
        pass
    dump_page_html(page, label)
    try:
        ts = datetime.now(LOCAL_TZ).strftime("%Y%m%d_%H%M%S")
        path = f"data/{ts}_{label}.png"
        page.screenshot(path=path, full_page=True)
        log(f"📸 Screenshot saved to {path}")
    except Exception as e:
        log(f"⚠️ Could not save screenshot: {e}")


def send_photo_notification(page, caption):
    """Send a screenshot of the current page to Telegram. Used as a fallback when
    the bot can't read the Authenticator number off the page, so the user can
    still read it themselves. Returns True on success."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    try:
        png = page.screenshot()
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto",
            data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption},
            files={"photo": ("screen.png", png, "image/png")},
            timeout=30,
        )
        if r.ok:
            log(f"📱 Telegram photo sent: {caption}")
            return True
        log(f"Telegram photo failed ({r.status_code}): {r.text}")
    except Exception as e:
        log(f"Telegram photo error: {e}")
    return False


class LoginError(Exception):
    """Login failed for a reason we can explain to the user."""


def login(page):
    log("🔐 Login required")
    try:
        _login_steps(page)
    except Exception as e:
        dump_login_failure(page)
        reason = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
        send_notification(f"❌ Login failed: {reason}")
        raise
    log("✅ Login successful")
    dump_page_html(page, "after_login")


# Login is a sequence of Okta and Microsoft screens whose order Sevaro can change
# (e.g. Okta now hands sign-in to Microsoft after the email step). Rather than
# hard-coding the order, poll for whichever screen is showing and handle it.
LOGIN_TIMEOUT_SECONDS = 300  # includes time for the user to approve on their phone
LOGIN_STUCK_DUMP_SECONDS = 30
MAX_ATTEMPTS_PER_SCREEN = 3

MS_HOST = "login.microsoftonline.com"
MS_SUBMIT = "#idSIButton9"  # Microsoft's Next / Sign in / Yes button
# Microsoft keeps inactive inputs in the DOM, parked off-screen with the
# moveOffScreen class (e.g. the password box exists on the email screen).
# Playwright counts those as visible, so they must be excluded explicitly.
MS_EMAIL_INPUT = 'input[name="loginfmt"]:not(.moveOffScreen)'
MS_PASSWORD_INPUT = 'input[name="passwd"]:not(.moveOffScreen)'
MS_NUMBER_SELECTORS = ["#idRichContext_DisplaySign", ".displaySign", '[data-testid="displaySign"]']
MS_APPROVE_TITLE = "#idDiv_SAOTCAS_Title"  # "Approve sign in request"
MS_APP_NOTIFICATION_OPTION = '[data-value="PhoneAppNotification"]'  # MFA method picker
MS_KMSI = "#KmsiCheckboxField, #KmsiDescription"  # "Stay signed in?"
# "Let's keep your account secure — We'll help you set up another way to verify
# it's you." (MFA registration nudge after approving.) Skip it with "Not now".
MS_SKIP_MFA_REGISTRATION = '#skipMfaRegistrationLink:visible, a:text-is("Not now"):visible'
MS_ERRORS = {
    "#usernameError": "Microsoft rejected the email",
    "#passwordError": "Microsoft rejected the password",
    "#idDiv_SAASDS_Title": "Microsoft Authenticator request was denied",
    "#idDiv_SAASTO_Title": "Microsoft Authenticator request timed out (not approved in time)",
}

OKTA_IDENTIFIER_INPUT = 'input[name="identifier"]'
OKTA_PASSWORD_INPUT = 'input[type="password"]'
# Okta's password box is also named credentials.passcode, so exclude type=password.
OKTA_TOTP_INPUT = 'input[name="otp"], input[name="credentials.passcode"]:not([type="password"]), input[id*="totp"]'


def _visible(page, selector):
    try:
        return page.locator(selector).first.is_visible()
    except PlaywrightError:
        return False


def _wait_hidden(page, selector, timeout=10000):
    """After submitting a screen, give the page time to move on so the next poll
    doesn't see the same screen again and re-submit it."""
    try:
        page.locator(selector).first.wait_for(state="hidden", timeout=timeout)
    except PlaywrightError:
        pass


def _read_authenticator_number(page):
    """Return the number-matching code shown on Microsoft's MFA screen, or None."""
    for sel in MS_NUMBER_SELECTORS:
        if _visible(page, sel):
            text = (page.locator(sel).first.text_content() or "").strip()
            if text.isdigit():
                return text
    # Fallback: a line that is only a 2-3 digit number, on a page that mentions
    # the Authenticator app.
    try:
        body = page.locator("body").inner_text()
    except PlaywrightError:
        return None
    if "authenticator" in body.lower() or "enter the number" in body.lower():
        m = re.search(r"^\s*(\d{2,3})\s*$", body, re.M)
        if m:
            return m.group(1)
    return None


def _login_steps(page):
    page.goto(LOGIN_URL)

    attempts = {}  # screen name -> times we've submitted it
    sent_number = None
    sent_approve_screenshot = False
    deadline = time.time() + LOGIN_TIMEOUT_SECONDS
    last_recognized = time.time()
    dumped_stuck = False

    def act(screen):
        attempts[screen] = attempts.get(screen, 0) + 1
        if attempts[screen] > MAX_ATTEMPTS_PER_SCREEN:
            raise LoginError(f"Stuck on the {screen} screen")
        log(f"🔐 Login screen: {screen}")

    while time.time() < deadline:
        if SHUTDOWN_REQUESTED:
            raise LoginError("Shutdown requested during login")

        try:
            recognized = True

            if MS_HOST in page.url:
                for sel, reason in MS_ERRORS.items():
                    if _visible(page, sel):
                        detail = (page.locator(sel).first.text_content() or "").strip()
                        raise LoginError(f"{reason}: {detail}" if detail else reason)

                number = _read_authenticator_number(page)
                if _visible(page, MS_SKIP_MFA_REGISTRATION):
                    act("Microsoft 'add another verification method' (Not now)")
                    page.locator(MS_SKIP_MFA_REGISTRATION).first.click()
                    _wait_hidden(page, MS_SKIP_MFA_REGISTRATION)
                elif number:
                    if number != sent_number:
                        log(f"🔢 Microsoft Authenticator number: {number}")
                        if not send_notification(
                            f"🔢 Microsoft sign-in: enter {number} in your Microsoft Authenticator app."
                        ):
                            raise LoginError("Could not send the Authenticator number over Telegram")
                        sent_number = number
                elif _visible(page, MS_APPROVE_TITLE):
                    # Approval screen without a readable number: send a screenshot
                    # so the user can read it (or just approve if there's none).
                    if not sent_approve_screenshot:
                        log("📲 Microsoft approval screen, number not found; sending screenshot")
                        if not send_photo_notification(
                            page, "📲 Microsoft sign-in: approve this request in your Microsoft Authenticator app."
                        ) and not send_notification(
                            "📲 Microsoft sign-in: approve the request in your Microsoft Authenticator app."
                        ):
                            raise LoginError("Could not send the Authenticator prompt over Telegram")
                        sent_approve_screenshot = True
                elif _visible(page, MS_PASSWORD_INPUT):
                    act("Microsoft password")
                    page.fill(MS_PASSWORD_INPUT, MS_PASSWORD)
                    page.click(MS_SUBMIT)
                    _wait_hidden(page, MS_PASSWORD_INPUT)
                elif _visible(page, MS_EMAIL_INPUT):
                    act("Microsoft email")
                    page.fill(MS_EMAIL_INPUT, MS_EMAIL)
                    page.click(MS_SUBMIT)
                    _wait_hidden(page, MS_EMAIL_INPUT)
                elif _visible(page, MS_APP_NOTIFICATION_OPTION):
                    act("Microsoft MFA method picker")
                    page.click(MS_APP_NOTIFICATION_OPTION)
                    _wait_hidden(page, MS_APP_NOTIFICATION_OPTION)
                elif _visible(page, MS_KMSI):
                    act("Microsoft 'Stay signed in?'")
                    page.click(MS_SUBMIT)
                    _wait_hidden(page, MS_KMSI)
                else:
                    recognized = False
            else:
                if _visible(page, SYNAPSE_SELECTOR):
                    return
                if _visible(page, OKTA_TOTP_INPUT):
                    if not OTP:
                        raise LoginError("Okta asked for a Google Authenticator code but none was entered")
                    act("Okta authenticator code")
                    page.click(OKTA_TOTP_INPUT)
                    page.type(OKTA_TOTP_INPUT, OTP, delay=50)
                    _submit_okta_step(page, OKTA_TOTP_INPUT)
                    _wait_hidden(page, OKTA_TOTP_INPUT)
                elif _visible(page, OKTA_PASSWORD_INPUT):
                    act("Okta password")
                    page.fill(OKTA_PASSWORD_INPUT, PASSWORD)
                    _submit_okta_step(page, OKTA_PASSWORD_INPUT)
                    _wait_hidden(page, OKTA_PASSWORD_INPUT)
                elif _visible(page, OKTA_IDENTIFIER_INPUT):
                    act("Okta email")
                    page.fill(OKTA_IDENTIFIER_INPUT, EMAIL)
                    _submit_okta_step(page, OKTA_IDENTIFIER_INPUT)
                    _wait_hidden(page, OKTA_IDENTIFIER_INPUT)
                else:
                    recognized = False
        except LoginError:
            raise
        except PlaywrightError as e:
            # Usually the page navigated mid-check ("execution context was
            # destroyed"); just look again on the next poll.
            log(f"⚠️ Login poll interrupted, retrying: {str(e).splitlines()[0]}")
            recognized = False

        if recognized:
            last_recognized = time.time()
            dumped_stuck = False
        elif not dumped_stuck and time.time() - last_recognized > LOGIN_STUCK_DUMP_SECONDS:
            log(f"⚠️ Unrecognized login screen for {LOGIN_STUCK_DUMP_SECONDS}s at {page.url}")
            dump_login_failure(page, "login_unrecognized_screen")
            dumped_stuck = True

        time.sleep(1)

    raise LoginError(f"Timed out after {LOGIN_TIMEOUT_SECONDS}s (last page: {page.url})")


def launch_synapse_tab(context, page):
    """Open a new Synapse tab from the Okta home page. Returns the new page."""
    page.get_by_role("button", name="Settings for Synapse 2.0").click()

    launch_btn = page.locator('[data-se="app-settings-launch-app-button"]')
    launch_btn.wait_for(state="visible", timeout=15000)

    with context.expect_page() as new_page_info:
        launch_btn.click()

    synapse_page = new_page_info.value
    log("🚀 Synapse opened")

    synapse_page.wait_for_load_state("load", timeout=30000)
    dump_page_html(synapse_page, "after_synapse_opened")
    return synapse_page


SYNAPSE_RENDER_TIMEOUT_MS = 15000
SYNAPSE_MAX_RETRIES = 1


def _synapse_app_is_healthy(synapse_page):
    """Check if the Synapse SPA rendered with a sidebar (not an empty shell)."""
    try:
        synapse_page.wait_for_selector(
            RESCUE_SELECTOR, state="visible", timeout=SYNAPSE_RENDER_TIMEOUT_MS
        )
        return True
    except Exception:
        return False


def _click(locator):
    """Click, falling back to a DOM click if an overlay (e.g. the notifications
    dropdown) intercepts the pointer."""
    try:
        locator.click(timeout=5000)
    except PlaywrightTimeoutError:
        log("⚠️ Click intercepted, dispatching DOM click instead")
        locator.dispatch_event("click")


def _rescue_dashboard_present(page, timeout_ms=0):
    try:
        if timeout_ms <= 0:
            return page.locator(RESCUE_DASHBOARD_INDICATOR).count() > 0
        page.locator(RESCUE_DASHBOARD_INDICATOR).first.wait_for(
            state="attached", timeout=timeout_ms
        )
        return True
    except Exception:
        return False


def _open_rescue_dashboard(page):
    """Show the Rescue dashboard (Active tab). The Rescue toggle reports
    aria-selected="true" even while another view is showing, so presence of
    app-rescue-dashboard is the only reliable signal. Returns True on success."""
    for _ in range(2):
        if not _rescue_dashboard_present(page):
            _click(page.locator(RESCUE_SELECTOR).first)
        if _rescue_dashboard_present(page, timeout_ms=8000):
            break
    else:
        return False

    active_tab = page.locator(ACTIVE_RESCUES_TAB).first
    try:
        if active_tab.count() and active_tab.get_attribute("aria-selected") != "true":
            _click(active_tab)
            time.sleep(1)
    except Exception as e:
        log(f"⚠️ Could not select Active rescues tab: {e}")
    return True


def start_synapse(context, page):
    for attempt in range(1, SYNAPSE_MAX_RETRIES + 1):
        synapse_page = None
        try:
            synapse_page = launch_synapse_tab(context, page)

            if _synapse_app_is_healthy(synapse_page):
                if _open_rescue_dashboard(synapse_page):
                    log("🎯 Rescue Dashboard opened")
                    dump_page_html(synapse_page, "after_rescue_dashboard")
                    return synapse_page
                log(f"⚠️ Rescue dashboard did not open (attempt {attempt}/{SYNAPSE_MAX_RETRIES})")
                dump_page_html(synapse_page, f"rescue_dashboard_missing_attempt{attempt}", screenshot=True)
            else:
                log(f"⚠️ Synapse loaded without sidebar (attempt {attempt}/{SYNAPSE_MAX_RETRIES})")
                dump_page_html(synapse_page, f"synapse_no_sidebar_attempt{attempt}")

        except Exception as e:
            log(f"⚠️ Synapse failed to load (attempt {attempt}/{SYNAPSE_MAX_RETRIES}): {e}")
            if synapse_page is not None:
                dump_page_html(synapse_page, f"synapse_error_attempt{attempt}")

        if synapse_page is not None:
            try:
                synapse_page.close()
            except Exception:
                pass

        if attempt < SYNAPSE_MAX_RETRIES:
            log("🔄 Closing Synapse tab, relaunching from Okta...")
            page.bring_to_front()
            page.goto(HOME_URL)
            page.wait_for_load_state("load", timeout=30000)
            time.sleep(3)

    send_notification("❌ Synapse failed to load. Please start the bot again.")
    raise RuntimeError("Synapse failed to load after all attempts")


def get_text(locator):
    """Get text content from locator, or None if not found."""
    if locator.count() == 0:
        return None
    text = (locator.text_content() or "").strip()
    return text or None


def extract_case_info(row):
    """Extract hospital name, patient name, and patient ID (MRN) from a case
    row. Falls back to the avatars' aria-labels ("St. Bernard's" /
    "Norma Johnson, MRN SM02681575") if the visible text spans are missing."""
    try:
        hospital = get_text(row.locator(ROW_HOSPITAL).first)
        if not hospital:
            avatar = row.locator(ROW_HOSPITAL_AVATAR).first
            hospital = (avatar.get_attribute("aria-label") or "").strip() or None if avatar.count() else None

        patient = get_text(row.locator(ROW_PATIENT_NAME).first)
        patient_id = get_text(row.locator(ROW_PATIENT_MRN).first)
        if not patient or not patient_id:
            avatar = row.locator(ROW_PATIENT_AVATAR).first
            label = (avatar.get_attribute("aria-label") or "") if avatar.count() else ""
            m = re.match(r"\s*(.*?),\s*MRN\s+(\S+)\s*$", label)
            if m:
                patient = patient or m.group(1)
                patient_id = patient_id or m.group(2)
        return hospital, patient, patient_id
    except Exception as e:
        log(f"⚠️ Error extracting case info: {e}")
        return None, None, None


def write_case_accepted(hospital, patient, patient_id):
    """Write accepted case info to file so the Flask app can detect it."""
    data = {
        "hospital": hospital,
        "patient": patient,
        "patient_id": patient_id,
        "accepted_at": datetime.now().astimezone().isoformat(),
    }
    with open(CASE_ACCEPTED_FILE, "w") as f:
        json.dump(data, f)


def clear_case_files():
    """Remove case accepted/acknowledged files."""
    for path in (CASE_ACCEPTED_FILE, CASE_ACKNOWLEDGED_FILE):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def wait_for_acknowledge(hospital, patient, patient_id):
    """Send Telegram every 30 seconds until user acknowledges via the UI.
    Blocks the bot from accepting new cases while waiting."""
    msg = f"🚨 Rescue case accepted!\n\n🏥 Hospital: {hospital}\n👤 Patient: {patient}\n🆔 Patient ID: {patient_id}"
    log("⏳ Waiting for user to acknowledge the accepted case...")

    while not SHUTDOWN_REQUESTED:
        check_hard_timeout()

        if os.path.exists(CASE_ACKNOWLEDGED_FILE):
            log("✅ Case acknowledged by user.")
            clear_case_files()
            return

        if not send_notification(msg):
            log("❌ Telegram failed. Exiting bot.")
            clear_case_files()
            sys.exit(1)

        for _ in range(300):
            if SHUTDOWN_REQUESTED or os.path.exists(CASE_ACKNOWLEDGED_FILE):
                break
            time.sleep(0.1)

    if os.path.exists(CASE_ACKNOWLEDGED_FILE):
        log("✅ Case acknowledged by user.")
    clear_case_files()


MAX_HTML_DUMPS = int(os.environ.get("MAX_HTML_DUMPS", 200))


def _prune_html_dumps():
    """Keep only the newest MAX_HTML_DUMPS HTML/PNG dumps in data/ so the disk
    doesn't fill up over time (an ENOSPC will crash Chromium)."""
    try:
        dumps = [
            os.path.join("data", f)
            for f in os.listdir("data")
            if f.endswith((".html", ".png"))
        ]
        if len(dumps) <= MAX_HTML_DUMPS:
            return
        dumps.sort(key=os.path.getmtime)
        for old in dumps[:-MAX_HTML_DUMPS]:
            try:
                os.remove(old)
            except OSError:
                pass
    except Exception as e:
        log(f"⚠️ Could not prune HTML dumps: {e}")


def dump_page_html(page, label="debug", screenshot=False):
    """Dump page HTML (and optionally a full-page screenshot) for debugging."""
    try:
        ts = datetime.now(LOCAL_TZ).strftime("%Y%m%d_%H%M%S")
        path = f"data/{ts}_{label}.html"
        html = page.content()
        with open(path, "w", encoding="utf-8") as f:
            f.write(html)
        log(f"📄 Page HTML dumped to {path}")
        if screenshot:
            try:
                png = f"data/{ts}_{label}.png"
                page.screenshot(path=png, full_page=True, timeout=15000)
                log(f"📸 Screenshot saved to {png}")
            except Exception as e:
                log(f"⚠️ Could not save screenshot: {e}")
        _prune_html_dumps()
    except Exception as e:
        log(f"⚠️ Could not dump page HTML: {e}")


# Remembers the last case we ignored so we log it once, not every poll.
LAST_IGNORED_KEY = None
# Patient IDs of cases seen with a blocked hospital name, so the same case is
# still ignored if it later shows up under a different/shortened hospital name.
BLOCKED_PATIENT_IDS = set()
# Case keys already logged as "not credentialed" (log once per case).
NOT_CREDENTIALED_LOGGED = set()
ALREADY_TAKEN_LOGGED = set()


def case_is_blocked(hospital, patient, patient_id):
    """Return True if this case's hospital is on the user's blocklist. When it
    is, the bot must NOT accept the case. Logs once per distinct blocked case to
    avoid spamming the log while the case lingers on the dashboard."""
    global LAST_IGNORED_KEY
    pid = (patient_id or "").strip()
    blocked, matched = is_hospital_blocked(hospital)
    if blocked:
        if pid:
            BLOCKED_PATIENT_IDS.add(pid)
    elif pid and pid in BLOCKED_PATIENT_IDS:
        blocked, matched = True, f"patient ID {pid} seen earlier as a blocked case"
    if not blocked:
        return False
    key = f"{hospital}|{patient_id}"
    if key != LAST_IGNORED_KEY:
        LAST_IGNORED_KEY = key
        log(
            f"🚫 Ignoring case from blocked hospital '{hospital}' "
            f"(matched '{matched}'). Patient: {patient}, ID: {patient_id}"
        )
    return True


def _row_accept_button(row):
    """The enabled Accept button inside this row's Actions cell, or None.
    Scoped to the row so we can never click a button belonging to another
    case or to a notification."""
    actions = row.locator(ROW_ACTIONS).first
    if actions.count() == 0:
        return None
    btn = actions.locator("button:not([disabled]):not([aria-disabled='true'])").filter(
        has_text=ACCEPT_TEXT
    )
    if btn.count() == 0:
        btn = actions.locator(
            "button[aria-label^='Accept' i]:not([disabled]):not([aria-disabled='true'])"
        )
    return btn.first if btn.count() > 0 else None


def _row_not_credentialed(row):
    return row.locator(f"{ROW_ACTIONS} {ROW_NOT_CREDENTIALED}").count() > 0


def _row_already_taken(row):
    return row.locator(f"{ROW_ACTIONS} {ROW_VIEW_CASE}").count() > 0


# Why the last handle_new_case() call returned "failed" (one entry per case).
# bot_loop notifies the user once per new entry, then keeps retrying silently.
FAILED_CASE_KEYS = set()


def handle_new_case(page):
    """Scan every case row on the Active rescue dashboard and accept the first
    acceptable one (has an Accept button, hospital not blocked).
    Returns: "accepted" if a case was accepted,
             "ignored" if the only acceptable case(s) are on the blocklist,
             "not_credentialed" if every case says we're not credentialed,
             "failed" if a case had no recognizable action (possibly
                      credentialed but we couldn't find an Accept button) or
                      its hospital/patient/ID couldn't be read. Reasons are
                      left in FAILED_CASE_KEYS."""
    global FAILED_CASE_KEYS
    FAILED_CASE_KEYS = set()
    try:
        if not _rescue_dashboard_present(page, timeout_ms=5000):
            log("⚠️ Not on rescue dashboard, dashboard is broken")
            dump_page_html(page, "dashboard_broken", screenshot=True)
            if not send_notification("❌ Dashboard is broken, please restart the bot. A case was detected that you may be credentialed for, please check the dashboard manually."):
                log("❌ Telegram failed. Exiting bot.")
            sys.exit(1)

        # A few attempts: a fresh row may still be rendering its Actions cell.
        for attempt in range(3):
            if SHUTDOWN_REQUESTED:
                return "not_credentialed"

            _wait_table_loaded(page, timeout_s=5)
            rows = page.locator(CASE_ROW_SELECTOR)
            saw_blocked = saw_unknown = False
            failing = set()

            for i in range(rows.count()):
                row = rows.nth(i)
                hospital, patient, patient_id = extract_case_info(row)
                key = f"{hospital}|{patient_id}"

                if _row_not_credentialed(row):
                    if key not in NOT_CREDENTIALED_LOGGED:
                        NOT_CREDENTIALED_LOGGED.add(key)
                        log(f"💤 Not credentialed: {hospital} / {patient} / {patient_id}")
                    continue

                btn = _row_accept_button(row)
                if btn is None and _row_already_taken(row):
                    # Already accepted (by us or someone else) — not a failure.
                    if key not in ALREADY_TAKEN_LOGGED:
                        ALREADY_TAKEN_LOGGED.add(key)
                        log(f"👀 Already accepted (View case): {hospital} / {patient} / {patient_id}")
                    continue

                if btn is None:
                    saw_unknown = True
                    failing.add(f"no Accept button: {hospital} / {patient} / {patient_id}")
                    continue

                if not hospital or not patient or not patient_id:
                    # Never accept without full case info; retried next poll.
                    saw_unknown = True
                    failing.add(f"invalid info: {hospital} / {patient} / {patient_id}")
                    continue

                if case_is_blocked(hospital, patient, patient_id):
                    saw_blocked = True
                    continue

                _click(btn)
                log(f"✅ Accepted case!\n   Hospital: {hospital}\n   Patient: {patient}\n   Patient ID: {patient_id}")
                time.sleep(2)
                dump_page_html(page, "accepted_dashboard", screenshot=True)
                # If Synapse asks for confirmation, don't guess at the dialog —
                # tell the user to finish it by hand.
                if page.locator('[role="dialog"]:visible, [role="alertdialog"]:visible').count() > 0:
                    log("⚠️ A dialog appeared after clicking Accept")
                    dump_page_html(page, "accept_dialog", screenshot=True)
                    if not send_notification(
                        "⚠️ Clicked Accept, but Synapse showed a confirmation dialog. "
                        "Please open Synapse and finish accepting the case."
                    ):
                        log("❌ Telegram failed. Exiting bot.")
                        sys.exit(1)
                write_case_accepted(hospital, patient, patient_id)
                wait_for_acknowledge(hospital, patient, patient_id)
                return "accepted"

            if not saw_unknown:
                return "ignored" if saw_blocked else "not_credentialed"
            time.sleep(1)

        FAILED_CASE_KEYS = failing
        return "failed"
    except Exception as e:
        log(f"⚠️ Error in handle_new_case: {e}")
        FAILED_CASE_KEYS = {f"error: {e}"}
        return "failed"


def _wait_table_loaded(page, timeout_s=TABLE_LOAD_TIMEOUT_SECONDS):
    """Wait until the rescue table has finished loading (no aria-busy, no
    skeleton placeholder rows). Returns False if it's still loading at timeout."""
    deadline = time.time() + timeout_s
    while not SHUTDOWN_REQUESTED:
        try:
            if page.locator(TABLE_LOADING_SELECTOR).count() == 0:
                return True
        except Exception:
            pass
        if time.time() >= deadline:
            return False
        time.sleep(0.5)
    return False


def get_case_count(page):
    """Number of case rows on the Active rescue dashboard. The new UI has no
    count badge on the Rescue toggle, so the table itself is the source."""
    try:
        return page.locator(CASE_ROW_SELECTOR).count()
    except Exception:
        return 0


def interruptible_sleep(seconds):
    """Sleep that can be interrupted by shutdown signal."""
    for _ in range(int(seconds * 10)):
        if SHUTDOWN_REQUESTED:
            return
        time.sleep(0.1)


def _refresh_dashboard(page):
    """Navigate away from the rescue dashboard and back to force Angular to
    rebuild the component, so the table always shows fresh data from the API."""
    try:
        away_link = page.locator(WAITING_ROOM_SELECTOR)
        if away_link.count() > 0 and away_link.first.is_visible():
            _click(away_link.first)
            time.sleep(2)
        if not _open_rescue_dashboard(page):
            log("⚠️ Rescue dashboard did not reopen after refresh")
    except Exception as e:
        log(f"⚠️ Dashboard refresh failed: {e}")


def bot_loop(page):
    last_state = None
    notified_failures = set()
    load_failures = 0
    log("👀 Bot running...")

    try:
        while not SHUTDOWN_REQUESTED:
            check_hard_timeout()

            _refresh_dashboard(page)

            if page.locator('input[name="identifier"]').count() > 0:
                log("⚠️ Detected login page. Session expired, exiting bot.")
                dump_page_html(page, "session_expired")
                send_notification("❌ Session expired while running. Please start the bot again.")
                return

            if not _rescue_dashboard_present(page, timeout_ms=5000):
                log("⚠️ Rescue dashboard missing — dashboard is broken")
                dump_page_html(page, "dashboard_broken", screenshot=True)
                if not send_notification("❌ Dashboard is broken, the bot has shut down. Please check the dashboard manually."):
                    log("❌ Telegram failed. Exiting bot.")
                    sys.exit(1)
                return

            # Don't count the loading placeholders as cases.
            if not _wait_table_loaded(page):
                if SHUTDOWN_REQUESTED:
                    break
                load_failures += 1
                log(f"⚠️ Rescue table still loading after {TABLE_LOAD_TIMEOUT_SECONDS}s "
                    f"({load_failures}/{MAX_CONSECUTIVE_LOAD_FAILURES})")
                if load_failures >= MAX_CONSECUTIVE_LOAD_FAILURES:
                    dump_page_html(page, "table_never_loaded", screenshot=True)
                    if not send_notification("❌ Rescue dashboard never finishes loading, the bot has shut down. Please check the dashboard manually."):
                        log("❌ Telegram failed. Exiting bot.")
                        sys.exit(1)
                    return
                continue
            load_failures = 0

            case_count = get_case_count(page)

            if case_count > 0:
                if last_state != "has_cases":
                    log(f"🔔 New case detected: {case_count}")
                    dump_page_html(page, "new_case_detected")
                result = handle_new_case(page)
                if result == "failed":
                    # Notify once per stuck case, then keep watching and
                    # retrying every poll (the case may become acceptable).
                    new = FAILED_CASE_KEYS - notified_failures
                    if new:
                        for reason in sorted(new):
                            log(f"⚠️ Unable to accept case ({reason})")
                        dump_page_html(page, "failed_accept_credentialed", screenshot=True)
                        if not send_notification("🚨 Rescue case seen but unable to accept, please check and manually accept the case."):
                            log("❌ Telegram failed. Exiting bot.")
                            sys.exit(1)
                        notified_failures |= new
                # "accepted", "ignored" (blocklist), "not_credentialed": keep watching.
                last_state = "has_cases"
            else:
                if last_state != "no_cases":
                    log("💤 No cases")
                last_state = "no_cases"

            interruptible_sleep(2)
    except Exception as e:
        log(f"⚠️ Unhandled bot error: {e}")
        dump_page_html(page, "unhandled_error", screenshot=True)


# ================= MAIN =================

def log_external_ip(playwright):
    """Log the external IP address for verification."""
    test_browser = None
    try:
        test_browser = playwright.chromium.launch(headless=True, args=["--disable-ipv6"])
        test_context = test_browser.new_context()
        test_page = test_context.new_page()
        test_page.goto("https://api.ipify.org", timeout=15000)
        ip = test_page.locator("body").text_content().strip()
        log(f"🌐 External IP: {ip}")
        test_browser.close()
    except Exception as e:
        log(f"⚠️ Could not determine external IP: {e}")
        if test_browser:
            test_browser.close()


with sync_playwright() as p:
    browser = None
    try:
        clear_case_files()
        log("🧹 Cleared stale case files from previous run.")

        log_external_ip(p)

        browser = p.chromium.launch(
            headless=True,
            args=["--disable-ipv6"]
        )

        context = browser.new_context()
        page = context.new_page()
        login(page)
        new_page = start_synapse(context, page)
        if not send_notification("🟢 Bot is now watching for rescue cases."):
            log("❌ Telegram failed. Exiting bot.")
            sys.exit(1)
        bot_loop(new_page)

    finally:
        if browser:
            log("🧹 Closing browser...")
            browser.close()
