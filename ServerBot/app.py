from flask import Flask, render_template, request, redirect, jsonify
import subprocess
import signal
import socket
import requests
import os
import sys
import time
import json
import logging
from datetime import datetime, timezone, timedelta
from threading import Thread, Event, Lock

import urllib3.util.connection

from blocklist import (
    add_blocked_hospital,
    ensure_blocklist_file,
    load_blocked_hospitals,
    remove_blocked_hospital,
)

# Create the blocklist file up front (if missing) so it's always present on the
# host mount for backups/inspection, before the bot subprocess starts. Missing
# file is harmless anyway — reads fail open — so this never blocks startup.
ensure_blocklist_file()


# Force IPv4 for all `requests`/urllib3 traffic (e.g. Telegram). This process
# shares the WireGuard container's network namespace (network_mode:
# service:wireguard), and that tunnel routes IPv4 only (AllowedIPs 0.0.0.0/0,
# no ::/0). An IPv6 connection attempt has no route and hangs/fails, which for
# send_telegram_or_die would needlessly kill the bot. Pin urllib3's resolver to
# IPv4 so no AAAA address is ever tried. sevaro_bot.py does the same.
def _allowed_gai_family_ipv4_only():
    return socket.AF_INET


urllib3.util.connection.allowed_gai_family = _allowed_gai_family_ipv4_only


PST = timezone(timedelta(hours=-8), name="PST")


def log(msg):
    """Print with timestamp."""
    timestamp = datetime.now(PST).strftime("%Y/%m/%d %H:%M:%S %Z")
    print(f"[{timestamp}] {msg}", flush=True)

app = Flask(__name__)

# Suppress /status request logs (too noisy)
from werkzeug.serving import WSGIRequestHandler

_original_log_request = WSGIRequestHandler.log_request

def _filtered_log_request(self, *args, **kwargs):
    if "GET /status" not in self.requestline and "GET / " not in self.requestline:
        _original_log_request(self, *args, **kwargs)

WSGIRequestHandler.log_request = _filtered_log_request


def handle_container_shutdown(signum, frame):
    """Handle container shutdown (SIGTERM from Docker)."""
    log("🛑 Container shutting down...")
    send_telegram("🔴 Bot has stopped.")
    sys.exit(0)


signal.signal(signal.SIGTERM, handle_container_shutdown)

BOT_PROCESS = None
BOT_LOCK = Lock()
CASE_ACCEPTED_FILE = "case_accepted.json"
CASE_ACKNOWLEDGED_FILE = "case_acknowledged"
TIMER_THREAD = None
TIMER_THREAD_LOCK = Lock()  # Separate lock for timer thread creation
TIMER_STOP_EVENT = Event()
TIME_LEFT = 0
TIME_LOCK = Lock()
TIMER_DURATION = 60 * 60  # 1 hour
WARNING_TIME = 5 * 60  # 5 minutes before expiry
WARNING_SENT = False


def send_telegram(msg):
    """Send a Telegram notification. Returns True on success, False on failure."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")

    if not token or not chat_id:
        log(f"Telegram disabled: {msg}")
        return False

    log(f"📤 Sending Telegram: {msg}")
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": msg},
            timeout=10,
        )
        if r.ok:
            log(f"📱 Telegram sent:\n{msg}")
            return True
        log(f"Telegram failed ({r.status_code}): {r.text}")
        return False
    except Exception as e:
        # requests puts the URL (which contains the bot token) in the error.
        log(f"Telegram error: {str(e).replace(token, '<token>')}")
        return False


# ---------------- HELPERS ---------------- #

def is_bot_running():
    """Check if bot process is currently running (must hold BOT_LOCK)."""
    return BOT_PROCESS is not None and BOT_PROCESS.poll() is None


def get_status_data():
    """Get current status, time remaining, and acknowledge state."""
    with TIME_LOCK:
        t = TIME_LEFT
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)

    with BOT_LOCK:
        status = "RUNNING" if is_bot_running() else "STOPPED"

    needs_acknowledge = os.path.exists(CASE_ACCEPTED_FILE)

    return {
        "status": status,
        "hours": h,
        "minutes": m,
        "seconds": s,
        "needs_acknowledge": needs_acknowledge,
        "blocked_hospitals": load_blocked_hospitals(),
    }


def reset_timer():
    """Reset timer to full duration."""
    global TIME_LEFT, WARNING_SENT
    with TIME_LOCK:
        TIME_LEFT = TIMER_DURATION
    WARNING_SENT = False
    TIMER_STOP_EVENT.clear()
    
    # Also reset bot's internal failsafe timer
    if is_bot_running():
        try:
            os.kill(BOT_PROCESS.pid, signal.SIGUSR1)
        except (ProcessLookupError, OSError):
            pass


def kill_bot_process():
    """Gracefully stop bot process. Must hold BOT_LOCK."""
    if not is_bot_running():
        return

    try:
        # Signal only the Python process so it can cleanly close the browser
        os.kill(BOT_PROCESS.pid, signal.SIGTERM)
        BOT_PROCESS.wait(timeout=10)
    except subprocess.TimeoutExpired:
        # Process didn't exit gracefully; kill the entire process group
        try:
            os.killpg(BOT_PROCESS.pid, signal.SIGKILL)
            BOT_PROCESS.wait(timeout=5)
        except (subprocess.TimeoutExpired, ProcessLookupError, OSError):
            pass
    except (ProcessLookupError, OSError):
        pass


def send_telegram_or_die(msg):
    """Send Telegram notification. Kill bot if it fails."""
    global BOT_PROCESS, TIME_LEFT
    if not send_telegram(msg):
        log("❌ Telegram failed. Killing bot.")
        with BOT_LOCK:
            kill_bot_process()
            BOT_PROCESS = None
        with TIME_LOCK:
            TIME_LEFT = 0
        TIMER_STOP_EVENT.set()
        return False
    return True


# ---------------- BOT ---------------- #

def start_bot_process(env):
    global BOT_PROCESS, TIME_LEFT, WARNING_SENT
    with BOT_LOCK:
        if is_bot_running():
            log("Bot already running.")
            return
        reset_timer()
        BOT_PROCESS = subprocess.Popen(
            ["python", "-u", "sevaro_bot.py"],
            env=env,
            stdout=sys.stdout,
            stderr=sys.stderr,
            start_new_session=True,  # Create process group for clean kills
        )

    if not send_telegram_or_die("🟢 Bot started."):
        return

    BOT_PROCESS.wait()
    with BOT_LOCK:
        BOT_PROCESS = None
    log("Bot stopped.")

    send_telegram("🔴 Bot has stopped.")

    with TIME_LOCK:
        TIME_LEFT = 0


# ---------------- TIMER ---------------- #

def timer_loop():
    global TIME_LEFT, WARNING_SENT

    with TIME_LOCK:
        if TIME_LEFT <= 0:
            TIME_LEFT = TIMER_DURATION

    while True:
        time.sleep(1)

        if TIMER_STOP_EVENT.is_set():
            break

        with BOT_LOCK:
            proc = BOT_PROCESS

        if proc is None or proc.poll() is not None:
            with TIME_LOCK:
                TIME_LEFT = 0
            break

        with TIME_LOCK:
            if TIME_LEFT <= 0:
                break
            TIME_LEFT -= 1
            current_time = TIME_LEFT

        # Send 5-minute warning
        if current_time == WARNING_TIME and not WARNING_SENT:
            WARNING_SENT = True
            if not send_telegram_or_die("⚠️ Bot timer expires in 5 minutes! Refresh to extend."):
                break

    with BOT_LOCK:
        if is_bot_running():
            log(f"Auto-stopping bot after {TIMER_DURATION} seconds.")
            send_telegram("⏰ Bot timer expired. Stopping bot.")  # Don't kill on failure, already stopping
            kill_bot_process()

    with TIME_LOCK:
        TIME_LEFT = 0


# ---------------- ROUTES ---------------- #

@app.route("/")
def index():
    data = get_status_data()
    return render_template("index.html", **data)


@app.route("/start", methods=["POST"])
def start():
    log("Starting bot...")

    env = os.environ.copy()
    env["EMAIL"] = request.form["email"]
    env["PASSWORD"] = request.form["password"]
    env["MS_EMAIL"] = request.form["ms_email"]
    env["MS_PASSWORD"] = request.form["ms_password"]
    env["OTP"] = request.form.get("otp", "")
    env["TELEGRAM_BOT_TOKEN"] = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    env["TELEGRAM_CHAT_ID"] = os.environ.get("TELEGRAM_CHAT_ID", "")
    env["TIMER_DURATION"] = str(TIMER_DURATION)

    Thread(target=start_bot_process, args=(env,), daemon=True).start()

    # Protected timer thread creation to prevent duplicates
    with TIMER_THREAD_LOCK:
        global TIMER_THREAD
        if TIMER_THREAD is None or not TIMER_THREAD.is_alive():
            TIMER_THREAD = Thread(target=timer_loop, daemon=True)
            TIMER_THREAD.start()

    return redirect("/")


@app.route("/stop", methods=["POST"])
def stop():
    global TIME_LEFT
    TIMER_STOP_EVENT.set()

    with BOT_LOCK:
        kill_bot_process()

    with TIME_LOCK:
        TIME_LEFT = 0

    return redirect("/")


@app.route("/refresh_timer", methods=["POST"])
def refresh_timer():
    with BOT_LOCK:
        if not is_bot_running():
            return redirect("/")
        reset_timer()
    send_telegram_or_die("🔄 Timer refreshed to 1 hour.")
    return redirect("/")


@app.route("/acknowledge", methods=["POST"])
def acknowledge():
    if os.path.exists(CASE_ACCEPTED_FILE):
        with open(CASE_ACKNOWLEDGED_FILE, "w") as f:
            f.write("ack")
        log("👤 User acknowledged accepted case.")
    return redirect("/")


@app.route("/add_hospital", methods=["POST"])
def add_hospital():
    """Add a hospital name to the blocklist. Cases from a blocked hospital are
    never accepted. The list persists in blocked_hospitals.json (bind-mount it
    for it to survive container recreation — see README)."""
    name = request.form.get("hospital", "").strip()
    if name:
        add_blocked_hospital(name)
        log(f"➕ Added blocked hospital: {name}")
    return jsonify({"blocked_hospitals": load_blocked_hospitals()})


@app.route("/remove_hospital", methods=["POST"])
def remove_hospital():
    """Remove a hospital name from the blocklist."""
    name = request.form.get("hospital", "").strip()
    if name:
        remove_blocked_hospital(name)
        log(f"➖ Removed blocked hospital: {name}")
    return jsonify({"blocked_hospitals": load_blocked_hospitals()})


@app.route("/status")
def status():
    return jsonify(get_status_data())


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 3267)))
