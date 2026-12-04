import hashlib
import html
import json
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv
load_dotenv()

from fastapi import Cookie, FastAPI, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from paho.mqtt import client as mqtt
from monthly import monthly_report

# ---- Auth config ----
AUTH_PIN = os.getenv("AUTH_PIN", "1234")
AUTH_COOKIE_NAME = "evse_auth"
AUTH_COOKIE_MAX_AGE = 7 * 24 * 60 * 60  # 7 days in seconds

# Generate a secret for signing tokens (persists across restarts via file)
AUTH_SECRET_FILE = ".auth_secret"
def _get_auth_secret() -> str:
    if os.path.exists(AUTH_SECRET_FILE):
        with open(AUTH_SECRET_FILE, "r") as f:
            return f.read().strip()
    secret = secrets.token_hex(32)
    with open(AUTH_SECRET_FILE, "w") as f:
        f.write(secret)
    return secret

AUTH_SECRET = _get_auth_secret()

def _generate_auth_token() -> str:
    """Generate a signed auth token."""
    data = f"{AUTH_PIN}:{AUTH_SECRET}"
    return hashlib.sha256(data.encode()).hexdigest()

def _verify_auth_token(token: str | None) -> bool:
    """Verify the auth token from cookie."""
    if not token:
        return False
    return token == _generate_auth_token()

SERIAL = "0166341352572539"
BASE = f"evseMQTT/{SERIAL}"

# ---- Command topic + payloads ----
# evseMQTT doesn't document payloads clearly; so we make them configurable.
CMD_TOPIC = os.getenv("CMD_TOPIC", f"{BASE}/command")
STOP_PAYLOAD = '{"charge_state": 0}'
# Template: use {amps} placeholder
AMPS_PAYLOAD_TEMPLATE = '{"charge_amps": {amps}}'

MQTT_HOST = os.getenv("MQTT_HOST", "localhost")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))

# ---- Session logging config ----
SESSIONS_FILE = os.getenv("SESSIONS_FILE", "sessions.json")
MAX_SESSIONS = int(os.getenv("MAX_SESSIONS", "2000"))

# ---- Per-session sample logging (charging curve) ----
SAMPLES_DIR = os.getenv("SAMPLES_DIR", "samples")
SAMPLE_INTERVAL_SEC = int(os.getenv("SAMPLE_INTERVAL_SEC", "10"))
os.makedirs(SAMPLES_DIR, exist_ok=True)

# ---- Settings config ----
SETTINGS_FILE = os.getenv("SETTINGS_FILE", "settings.json")

# Chip colours a user can be assigned; mirrors USER_COLOR_KEYS in _user_colors.html.
USER_COLOR_KEYS = [
    "slate", "emerald", "blue", "violet", "amber",
    "rose", "cyan", "lime", "orange", "pink",
]

# ---- Neighbour payments ledger config ----
PAYMENTS_FILE = os.getenv("PAYMENTS_FILE", "payments.json")
# One-time pre-migration snapshot of sessions.json (belt-and-braces backup).
# Lives beside the sessions file so it follows SESSIONS_FILE wherever it points.
SESSIONS_PRE_MIGRATION_BACKUP = os.getenv(
    "SESSIONS_PRE_MIGRATION_BACKUP",
    os.path.join(os.path.dirname(SESSIONS_FILE) or ".", "sessions.pre-payments.json"),
)

# ---- Telegram notifications ----
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

def _telegram_enabled() -> bool:
    return app_settings.get("telegram_enabled", True)


def _send_telegram(message: str, silent: bool = False, reply_markup: dict | None = None):
    """Send a message via Telegram bot (non-blocking)."""
    if not _telegram_enabled():
        return
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return

    def _send():
        try:
            import urllib.request
            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
            data_dict = {
                "chat_id": TELEGRAM_CHAT_ID,
                "text": message,
                "parse_mode": "HTML",
            }
            if silent:
                data_dict["disable_notification"] = True
            if reply_markup:
                data_dict["reply_markup"] = reply_markup
            payload = json.dumps(data_dict).encode()
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
            if not _telegram_enabled():
                return
            urllib.request.urlopen(req, timeout=10)
        except Exception as e:
            print(f"Telegram error: {e}")

    # Send in background thread to not block
    t = threading.Thread(target=_send, daemon=True)
    t.start()

# ---- Templates directory ----
TEMPLATES_DIR = Path(__file__).parent / "templates"

# ---- Cost calculation ----
DEFAULT_CLOCK_DISCOUNT = 20  # 20% off during clock hours

def _is_minute_in_clock(minute: int, clock_start: str, clock_end: str) -> bool:
    """Check if a minute-of-day is within clock hours."""
    start_h, start_m = map(int, clock_start.split(':'))
    end_h, end_m = map(int, clock_end.split(':'))
    start_mins = start_h * 60 + start_m
    end_mins = end_h * 60 + end_m
    
    if start_mins <= end_mins:
        return minute >= start_mins and minute < end_mins
    else:
        # Overnight range
        return minute >= start_mins or minute < end_mins

def _span_period(start_dt: datetime, end_dt: datetime) -> str:
    """Return 'clock', 'regular', or 'mixed' for the time span [start_dt, end_dt].

    A span is 'clock' if every minute lies in clock-discount hours, 'regular' if every
    minute lies outside, else 'mixed'. Uses UTC+2 approximation to match cost calc.
    """
    if end_dt < start_dt:
        return "mixed"
    clock_start = app_settings.get("clock_start", "23:00")
    clock_end = app_settings.get("clock_end", "07:00")
    total_secs = max(60, int((end_dt - start_dt).total_seconds()))
    seen_clock = False
    seen_regular = False
    t = 0
    while t <= total_secs:
        sample = start_dt + timedelta(seconds=t)
        jh = (sample.hour + 2) % 24
        mod = jh * 60 + sample.minute
        if _is_minute_in_clock(mod, clock_start, clock_end):
            seen_clock = True
        else:
            seen_regular = True
        if seen_clock and seen_regular:
            return "mixed"
        t += 60
    return "clock" if seen_clock else "regular"


def _calc_session_cost(energy: float, started_at: str, ended_at: str) -> float:
    """Calculate session cost with clock discount."""
    if energy <= 0:
        return 0.0
    
    price_per_kwh = app_settings.get("price_per_kwh", 0.55)
    clock_start = app_settings.get("clock_start", "23:00")
    clock_end = app_settings.get("clock_end", "07:00")
    
    try:
        start_dt = datetime.fromisoformat(started_at.replace('Z', '+00:00'))
        end_dt = datetime.fromisoformat(ended_at.replace('Z', '+00:00'))
    except:
        return energy * price_per_kwh
    
    total_mins = max(1, int((end_dt - start_dt).total_seconds() / 60))
    
    # Sample every 5 minutes for speed
    clock_mins = 0
    step = max(1, total_mins // 100)
    samples = 0
    
    for i in range(0, total_mins, step):
        sample_time = start_dt + __import__('datetime').timedelta(minutes=i)
        # Convert to Jerusalem time
        jerusalem_hour = (sample_time.hour + 2) % 24  # Rough UTC+2 approximation
        minute_of_day = jerusalem_hour * 60 + sample_time.minute
        
        if _is_minute_in_clock(minute_of_day, clock_start, clock_end):
            clock_mins += step
        samples += 1
    
    clock_mins = min(clock_mins, total_mins)
    non_clock_mins = total_mins - clock_mins
    
    # Split energy proportionally
    clock_energy = energy * (clock_mins / total_mins) if total_mins > 0 else 0
    non_clock_energy = energy * (non_clock_mins / total_mins) if total_mins > 0 else energy
    
    # Apply discount to clock hours
    discount_percent = app_settings.get("clock_discount_percent", DEFAULT_CLOCK_DISCOUNT)
    discount_multiplier = 1 - (discount_percent / 100)
    cost = (clock_energy * price_per_kwh * discount_multiplier) + (non_clock_energy * price_per_kwh)
    return cost

def _load_settings() -> dict:
    defaults = {
        "clock_start": "07:00",
        "clock_end": "23:00",
        "users": ["User"],
        "user_colors": {},  # user name -> chip colour key (see USER_COLOR_KEYS)
        "selected_user": "User",  # Currently selected user for new sessions
        "price_per_kwh": 0.64,
        "clock_discount_percent": 20,  # 20% off during clock hours
        "battery_capacity_kwh": 64.0,  # MG4 default
        "telegram_enabled": True,
        "telegram_notify_service_up": True,
    }
    needs_save = False

    if not os.path.exists(SETTINGS_FILE):
        # No file exists, use defaults and save them
        _save_settings(defaults)
        return defaults

    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Merge with defaults for any missing keys
        for k, v in defaults.items():
            if k not in data:
                data[k] = v
                needs_save = True
        # Save back if we added missing keys
        if needs_save:
            _save_settings(data)
        return data
    except Exception:
        return defaults

def _save_settings(settings: dict):
    try:
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(settings, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SETTINGS_FILE)
    except Exception:
        pass

app_settings: dict = _load_settings()

app = FastAPI()


def _get_local_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "unknown"
    finally:
        s.close()


@app.on_event("startup")
async def _notify_telegram_service_up():
    if not _telegram_enabled() or not app_settings.get("telegram_notify_service_up", True):
        return
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    host = html.escape(socket.gethostname())
    local_ip = html.escape(_get_local_ip())
    _send_telegram(
        f"🟢 <b>System Up!</b>\n"
        f"Service started (restart or reboot).\n"
        f"Host: <code>{host}</code>\n"
        f"Local IP: <code>{local_ip}</code>"
    )


latest_charge: dict = {}
latest_config: dict = {}
# Last charge packet that included a plug state. A config/availability message
# refreshes last_mqtt_update without this, and a bad payload must not wipe it.
_CHARGE_CACHE_FILE = os.getenv("CHARGE_CACHE_FILE", "/tmp/evse-ui-charge.json")
_charge_cache: dict = {}
availability: str = "unknown"
last_mqtt_update: float = 0.0  # timestamp of last MQTT message received
_last_known_amps: int | None = None  # Track amps for change notifications

# Command verification system
_pending_command: dict | None = None  # {"type": "start"|"stop"|"amps", "expected": ..., "initial_state": ..., "sent_at": timestamp}
_command_verify_timeout = 10  # seconds to wait before checking


def _get_current_energy():
    """Get current energy value from latest charge data."""
    energy = latest_charge.get("current_energy")
    try:
        return float(energy) if energy is not None else 0
    except (TypeError, ValueError):
        return 0


def _verify_command():
    """Check if the pending command was executed successfully."""
    global _pending_command
    if _pending_command is None:
        return
    
    cmd = _pending_command
    _pending_command = None
    
    cmd_type = cmd.get("type")
    initial_state = cmd.get("initial_state", {})
    success = False
    
    energy_val = _get_current_energy()
    
    if cmd_type == "start":
        # Expect charging (energy > 0) OR state changed from not-charging to charging
        initial_energy = initial_state.get("energy", 0)
        success = energy_val > 0 or (initial_energy == 0 and energy_val > initial_energy)
    elif cmd_type == "stop":
        # Expect state changed: energy decreased or went to 0, OR output_state changed
        initial_energy = initial_state.get("energy", 0)
        # Success if: was charging and now not, OR energy decreased significantly
        if initial_energy > 0:
            success = energy_val == 0 or energy_val < initial_energy
        else:
            # Wasn't charging before - can't verify stop, assume ok
            success = True
    elif cmd_type == "amps":
        # Expect amps to match
        current_amps = latest_config.get("charge_amps")
        expected_amps = cmd.get("expected")
        initial_amps = initial_state.get("amps")
        success = current_amps == expected_amps
        
        # Send Telegram for amps change (success or failure)
        if success:
            _send_telegram(f"✅ <b>Amps Changed</b>\n🔌 {initial_amps}A → {expected_amps}A", silent=True)
        else:
            _send_telegram(f"⚠️ <b>Amps command failed</b>\n🔌 Tried to set {expected_amps}A but still at {current_amps}A\nCheck charger/BLE connection.", silent=True)
        return  # Already handled telegram for amps
    
    if not success:
        # Send Telegram alert for start/stop commands
        cmd_name = cmd_type.upper()
        _send_telegram(f"⚠️ <b>Command may have failed</b>\n🔌 {cmd_name} command sent but state didn't change as expected.\nCheck charger/BLE connection.")


def _schedule_command_verify(cmd_type: str, expected: any = None):
    """Schedule verification of a command after timeout."""
    global _pending_command
    # Capture initial state before command executes
    initial_state = {
        "energy": _get_current_energy(),
        "amps": latest_config.get("charge_amps"),
    }
    _pending_command = {
        "type": cmd_type,
        "expected": expected,
        "initial_state": initial_state,
        "sent_at": time.time()
    }
    
    def verify_later():
        time.sleep(_command_verify_timeout)
        _verify_command()
    
    t = threading.Thread(target=verify_later, daemon=True)
    t.start()


# Very small in‑memory session store, persisted to JSON.
sessions: list[dict] = []
current_session: dict | None = None
_sessions_lock = threading.Lock()

# ---- Neighbour payments ledger (account-level, decoupled from sessions) ----
# Each record: {"id", "user", "amount", "paid_at", "note"}
payments: list[dict] = []
_payments_lock = threading.Lock()
_payment_id_counter = 0


def _utc_iso() -> str:
    return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


def _load_sessions():
    global sessions, current_session
    if not os.path.exists(SESSIONS_FILE):
        sessions = []
        current_session = None
        return
    try:
        with open(SESSIONS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Backwards‑compat:
        #  - old format: plain list of sessions
        #  - new format: {"current_session": {...}, "sessions": [...]}
        #  - File stores newest first, internally we keep oldest first
        if isinstance(data, list):
            sessions = data
            current_session = None
        elif isinstance(data, dict):
            loaded_sessions = data.get("sessions") or []
            # Reverse back to oldest-first for internal use
            sessions = list(reversed(loaded_sessions))
            cs = data.get("current_session")
            current_session = cs if isinstance(cs, dict) else None
        else:
            sessions = []
            current_session = None
    except Exception:
        sessions = []
        current_session = None

    # If an active session was resumed and already has samples on disk,
    # write a null sentinel so the chart shows a gap across the downtime.
    try:
        if current_session is not None:
            sid = current_session.get("id")
            if sid and os.path.exists(_samples_path(sid)):
                _append_sample(sid, {
                    "ts": _utc_iso(),
                    "kw": None,
                    "kwh": None,
                    "amps": None,
                })
    except Exception:
        pass

    _cleanup_orphan_samples()


def _save_sessions():
    # Called from MQTT thread; keep it simple and safe.
    try:
        tmp = SESSIONS_FILE + ".tmp"
        # Newest sessions first, current_session at top of JSON
        reversed_sessions = list(reversed(sessions[-MAX_SESSIONS:]))
        payload = {
            "current_session": current_session,
            "sessions": reversed_sessions,
        }
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SESSIONS_FILE)
    except Exception:
        # If disk write fails, don't crash the bridge.
        pass


# ----------------------------------------------------------------------------
# Neighbour payments ledger
# ----------------------------------------------------------------------------
def _next_payment_id() -> str:
    """Monotonic, timestamp-prefixed id (mirrors session id style)."""
    global _payment_id_counter
    _payment_id_counter += 1
    return f"{int(time.time())}-{_payment_id_counter}"


def _save_payments():
    try:
        tmp = PAYMENTS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"payments": payments}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, PAYMENTS_FILE)
    except Exception:
        pass


def _migrate_payments_from_sessions() -> list[dict]:
    """First-run migration: turn existing per-session `neighbor_paid` flags into
    one opening payment per neighbour, so day-one balances/badges match today.
    Read-only on sessions.json; takes a safety snapshot first."""
    print("[Payments] No payments.json found — running first-time migration from sessions.", flush=True)
    # Belt-and-braces: snapshot sessions.json before we build the ledger.
    try:
        if os.path.exists(SESSIONS_FILE) and not os.path.exists(SESSIONS_PRE_MIGRATION_BACKUP):
            shutil.copy2(SESSIONS_FILE, SESSIONS_PRE_MIGRATION_BACKUP)
            print(f"[Payments] Snapshot of sessions saved to {SESSIONS_PRE_MIGRATION_BACKUP}", flush=True)
    except Exception as e:
        print(f"[Payments] WARNING: could not snapshot sessions.json: {e}", flush=True)

    paid_by_user: dict[str, float] = {}
    all_sessions = sessions + ([current_session] if current_session else [])
    for s in all_sessions:
        meta = s.get("meta") or {}
        price = meta.get("neighbor_price")
        if price is None or not meta.get("neighbor_paid"):
            continue
        user = meta.get("user", "Unknown")
        try:
            paid_by_user[user] = paid_by_user.get(user, 0.0) + float(price)
        except (TypeError, ValueError):
            continue

    out: list[dict] = []
    now = _utc_iso()
    for user, amount in paid_by_user.items():
        if amount > 0:
            out.append({
                "id": _next_payment_id(),
                "user": user,
                "amount": round(amount, 2),
                "paid_at": now,
                "note": "opening balance (migrated)",
            })
    if out:
        summary = ", ".join(f"{r['user']} ₪{r['amount']:g}" for r in out)
        print(f"[Payments] Migration complete: {len(out)} opening payment(s) — {summary}.", flush=True)
    else:
        print("[Payments] Migration complete: no paid sessions found, starting empty ledger.", flush=True)
    return out


def _load_payments():
    """Load the payments ledger. On first run (no file) migrate from sessions."""
    global payments
    if not os.path.exists(PAYMENTS_FILE):
        payments = _migrate_payments_from_sessions()
        _save_payments()
        return
    try:
        with open(PAYMENTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            payments = data.get("payments") or []
        elif isinstance(data, list):
            payments = data
        else:
            payments = []
        print(f"[Payments] Loaded {len(payments)} payment record(s) from {PAYMENTS_FILE}.", flush=True)
    except Exception:
        payments = []


def _user_charges(user: str) -> float:
    """Sum of neighbour_price across a user's priced sessions (the debits)."""
    with _sessions_lock:
        snapshot = sessions[-MAX_SESSIONS:] + ([current_session] if current_session else [])
    total = 0.0
    for s in snapshot:
        meta = s.get("meta") or {}
        price = meta.get("neighbor_price")
        if price is None or meta.get("user", "Unknown") != user:
            continue
        try:
            total += float(price)
        except (TypeError, ValueError):
            continue
    return total


def _user_payments_total(user: str) -> float:
    with _payments_lock:
        return sum(
            float(p.get("amount", 0) or 0) for p in payments if p.get("user") == user
        )


def _user_balance(user: str) -> float:
    """Positive => owes (debit). Negative => credit (prepaid)."""
    return _user_charges(user) - _user_payments_total(user)


# ---- Per-session sample helpers (NDJSON, one file per session) ----
_last_sample_ts: float | None = None  # monotonic clock; throttles sampling


def _samples_path(session_id: str) -> str:
    return os.path.join(SAMPLES_DIR, f"{session_id}.jsonl")


def _make_sample(charge: dict, ts: str) -> dict:
    def _f(v):
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    def _i(v):
        try:
            return int(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    # total_energy is the instantaneous charging rate in kW (matches dashboard).
    # current_energy is the same in W and is only used as the active/not-active flag.
    return {
        "ts": ts,
        "kw": _f(charge.get("total_energy")),
        "kwh": _f(charge.get("current_amount")),
        "amps": _i((latest_config or {}).get("charge_amps")),
    }


def _append_sample(session_id: str, sample: dict):
    try:
        with open(_samples_path(session_id), "a", encoding="utf-8") as f:
            f.write(json.dumps(sample, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _read_samples(session_id: str) -> list[dict]:
    p = _samples_path(session_id)
    if not os.path.exists(p):
        return []
    out: list[dict] = []
    try:
        with open(p, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        return []
    return out


def _delete_samples(session_id: str):
    try:
        p = _samples_path(session_id)
        if os.path.exists(p):
            os.remove(p)
    except Exception:
        pass


def _merge_sample_files(target_id: str, source_ids: list[str]):
    """Concat samples from source files (incl. target) into target, sorted by ts.
    Delete source files other than the target."""
    all_samples: list[dict] = []
    for sid in set(source_ids) | {target_id}:
        all_samples.extend(_read_samples(sid))
    all_samples.sort(key=lambda s: s.get("ts", ""))
    target_path = _samples_path(target_id)
    try:
        tmp = target_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for s in all_samples:
                f.write(json.dumps(s, ensure_ascii=False) + "\n")
        os.replace(tmp, target_path)
    except Exception:
        pass
    for sid in source_ids:
        if sid != target_id:
            _delete_samples(sid)


def _cleanup_orphan_samples():
    """Delete sample files whose session ID does not exist in sessions/current_session."""
    try:
        if not os.path.isdir(SAMPLES_DIR):
            return
        valid_ids = {s.get("id") for s in sessions if s.get("id")}
        if current_session is not None and current_session.get("id"):
            valid_ids.add(current_session.get("id"))
        for fname in os.listdir(SAMPLES_DIR):
            if not fname.endswith(".jsonl"):
                continue
            sid = fname[:-len(".jsonl")]
            if sid not in valid_ids:
                try:
                    os.remove(os.path.join(SAMPLES_DIR, fname))
                except Exception:
                    pass
    except Exception:
        pass


def _check_for_missed_session(amount_val: float | None, ts: str):
    """
    Detect if a session happened while Pi was offline.
    Compare current_amount to the last session's end_amount_kwh.
    If there's a gap, create a ghost session to account for the missing energy.
    """
    global sessions

    if amount_val is None:
        return

    # Get the last completed session's end_amount_kwh
    if not sessions:
        return

    last_session = sessions[-1]
    last_end_amount = last_session.get("end_amount_kwh")

    if last_end_amount is None:
        return

    # Check for gap (with small tolerance for floating point)
    gap = amount_val - last_end_amount
    if gap < 0.01:  # Less than 0.01 kWh difference, no gap
        return

    # There's a gap! Create a ghost session
    last_ended_at = last_session.get("ended_at") or ts
    ghost_session = {
        "id": f"ghost-{int(time.time())}-{len(sessions)+1}",
        "started_at": last_ended_at,
        "ended_at": ts,
        "start_amount_kwh": last_end_amount,
        "end_amount_kwh": amount_val,
        "session_energy_kwh": gap,
        "meta": {
            "plug_state": None,
            "output_state": None,
            "current_state": None,
            "user": "Unknown (offline)",
        },
    }
    sessions.append(ghost_session)
    _save_sessions()


def _update_sessions_from_charge(charge: dict):
    """
    Very simple heuristic:
      - Treat a session as 'active' while current_energy > 0.
      - When it goes back to 0 (or None) after being active, close the session.
    We can refine this later once we see real payloads.
    """
    global current_session, sessions, _last_sample_ts

    ts = _utc_iso()
    energy = charge.get("current_energy")
    amount = charge.get("current_amount")  # monotonically increasing counter

    # Normalize numeric values if they come in as strings
    try:
        energy_val = float(energy) if energy is not None else None
    except (TypeError, ValueError):
        energy_val = None
    try:
        amount_val = float(amount) if amount is not None else None
    except (TypeError, ValueError):
        amount_val = None

    # Keep the simple "energy > 0" heuristic for active session for now.
    is_active = energy_val is not None and energy_val > 0

    with _sessions_lock:
        # Check for missed sessions while Pi was offline
        # Only check if: no active session, not currently charging, and we have amount data
        if current_session is None and not is_active and amount_val is not None:
            _check_for_missed_session(amount_val, ts)

        if current_session is None and is_active:
            # Start of a new session
            session_id = f"{int(time.time())}-{len(sessions)+1}"
            user = app_settings.get("selected_user") or "Unknown"
            current_session = {
                "id": session_id,
                "started_at": ts,
                "ended_at": None,
                # energy accounting based solely on the monotonic amount counter
                "start_amount_kwh": amount_val,
                "end_amount_kwh": amount_val,
                "session_energy_kwh": None,
                "meta": {
                    "plug_state": charge.get("plug_state"),
                    "output_state": charge.get("output_state"),
                    "current_state": charge.get("current_state"),
                    "user": user,
                },
            }
            _save_sessions()
            # First sample at session start
            _last_sample_ts = time.monotonic()
            _append_sample(session_id, _make_sample(charge, ts))
            # Telegram notification for session start
            _send_telegram(f"🔌 <b>Charging Started</b>\n👤 User: {user}")
        elif current_session is not None and not is_active:
            # End of an existing session
            current_session["ended_at"] = ts
            current_session["end_amount_kwh"] = amount_val

            # Session energy purely from the amount counter
            start_amt = current_session.get("start_amount_kwh")
            if start_amt is not None and amount_val is not None:
                session_energy = max(0.0, amount_val - start_amt)
                current_session["session_energy_kwh"] = session_energy
            else:
                session_energy = 0.0
                current_session["session_energy_kwh"] = None

            user = current_session.get("meta", {}).get("user", "Unknown")
            started_at = current_session.get("started_at", ts)
            if start_amt is not None and amount_val == start_amt:
                _delete_samples(current_session["id"])
            else:
                sessions.append(current_session)
                _append_sample(current_session["id"], _make_sample(charge, ts))
            _last_sample_ts = None
            current_session = None
            _save_sessions()
            # Telegram notification for session end
            battery_capacity = app_settings.get("battery_capacity_kwh", 64.0)
            battery_pct = round((session_energy / battery_capacity) * 100) if battery_capacity > 0 else 0
            session_cost = _calc_session_cost(session_energy, started_at, ts)
            _send_telegram(
                f"⚡ <b>Charging Complete!</b>\n"
                f"🔋 Energy: {session_energy:.1f} kWh (+{battery_pct}%)\n"
                f"💰 Cost: ₪{session_cost:.2f}\n"
                f"👤 User: {user}"
            )
        elif current_session is not None and is_active:
            # Update rolling values while charging
            current_session["end_amount_kwh"] = amount_val
            _save_sessions()
            # Throttled charging-curve sample
            now_mono = time.monotonic()
            if _last_sample_ts is None or (now_mono - _last_sample_ts) >= SAMPLE_INTERVAL_SEC:
                _last_sample_ts = now_mono
                _append_sample(current_session["id"], _make_sample(charge, ts))


def on_connect(client, userdata, flags, rc):
    client.subscribe(f"{BASE}/availability")
    client.subscribe(f"{BASE}/state/charge")
    client.subscribe(f"{BASE}/state/config")


_last_error_notified: str | None = None

def on_message(client, userdata, msg):
    global latest_charge, latest_config, availability, last_mqtt_update, _last_error_notified
    topic = msg.topic
    payload = msg.payload.decode(errors="ignore")

    last_mqtt_update = time.time()

    if topic.endswith("/availability"):
        availability = payload.strip()
    elif topic.endswith("/state/charge"):
        try:
            parsed = json.loads(payload)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            latest_charge = parsed
            _remember_charge(latest_charge)
            _update_sessions_from_charge(latest_charge)
        
        # Check for errors and send Telegram notification
        error_details = latest_charge.get("error_details", "")
        is_error = error_details and "no error" not in error_details.lower()
        if is_error and error_details != _last_error_notified:
            _send_telegram(f"⚠️ <b>Charger Error!</b>\n{error_details}")
            _last_error_notified = error_details
        elif not is_error:
            _last_error_notified = None
    elif topic.endswith("/state/config"):
        global _last_known_amps
        try:
            new_config = json.loads(payload)
        except Exception:
            new_config = {"raw": payload}
        
        # Check for amps change during charging
        new_amps = new_config.get("charge_amps")
        if new_amps is not None and _last_known_amps is not None:
            if new_amps != _last_known_amps and _get_current_energy() > 0:
                # Amps changed while charging - notify
                direction = "⬆️" if new_amps > _last_known_amps else "⬇️"
                _send_telegram(f"{direction} <b>Amps Changed</b>\n🔌 {_last_known_amps}A → {new_amps}A", silent=True)
        
        _last_known_amps = new_amps
        latest_config = new_config


_load_sessions()
_load_payments()  # must follow _load_sessions (first-run migration reads sessions)

mqttc = mqtt.Client()
mqttc.on_connect = on_connect
mqttc.on_message = on_message
mqttc.connect(MQTT_HOST, MQTT_PORT, 60)
mqttc.loop_start()


def publish(payload: str):
    mqttc.publish(CMD_TOPIC, payload)


@app.get("/health")
def health():
    """Lightweight probe for local watchdogs (no auth)."""
    return {"ok": True}


@app.post("/api/watchdog/alert")
def api_watchdog_alert(body: dict):
    """Relay a watchdog event to Telegram. Intended for local scripts only."""
    if not _telegram_enabled():
        return {"ok": False, "error": "Telegram messages are disabled in Settings"}
    message = (body.get("message") or "").strip()
    if not message:
        return {"ok": False, "error": "message required"}
    _send_telegram(message)
    return {"ok": True}


@app.get("/api/state")
def api_state():
    if isinstance(latest_charge, dict):
        _remember_charge(latest_charge)
    return {
        "availability": availability,
        "charge": latest_charge,
        "config": latest_config,
        "cmd_topic": CMD_TOPIC,
        "last_update": last_mqtt_update,
    }


@app.get("/api/sessions")
def api_sessions(page: int = 1, page_size: int = 30, user: str = ""):
    """Return paginated sessions, newest first."""
    with _sessions_lock:
        items = sessions[-MAX_SESSIONS:]
        if current_session is not None:
            items = items + [current_session]
        # Newest first
        items = list(reversed(items))

        # Optional user filter
        if user:
            items = [s for s in items if (s.get("meta") or {}).get("user", "Unknown") == user]

        total = len(items)
        start = (page - 1) * page_size
        end = start + page_size
        page_items = items[start:end]

        return {
            "sessions": page_items,
            "total": total,
            "page": page,
            "has_more": end < total,
        }


def _get_session_energy(s: dict) -> float:
    """Get energy for a session (shared helper)."""
    e = s.get("session_energy_kwh")
    if e is not None:
        return float(e)
    start_a = s.get("start_amount_kwh")
    end_a = s.get("end_amount_kwh")
    if start_a is not None and end_a is not None:
        return max(0.0, float(end_a) - float(start_a))
    return 0.0


@app.get("/api/monthly")
def api_monthly(through: date | None = None):
    with _sessions_lock:
        items = sessions[-MAX_SESSIONS:] + ([current_session] if current_session else [])
        rows = []
        for session in reversed(items):
            meta = session.get("meta") or {}
            rows.append((session.get("id"), session.get("started_at"), session.get("ended_at"),
                         _get_session_energy(session), meta.get("user") or "Unknown", meta.get("neighbor_price")))
    return monthly_report(rows, app_settings.copy(), through)


@app.get("/api/sessions/summary")
def api_sessions_summary(user: str = ""):
    """Return pre-computed stats for all sessions without sending full session data."""
    with _sessions_lock:
        items = sessions[-MAX_SESSIONS:]
        if current_session is not None:
            items = items + [current_session]

        # Collect unique users
        all_users = set()
        for s in items:
            all_users.add((s.get("meta") or {}).get("user", "Unknown"))

        # Optional user filter
        if user:
            items = [s for s in items if (s.get("meta") or {}).get("user", "Unknown") == user]

        now = datetime.utcnow()
        current_month = f"{now.year}-{now.month:02d}"

        total_kwh = 0.0
        total_cost = 0.0
        month_kwh = 0.0
        month_cost = 0.0
        month_sessions = 0
        biggest_kwh = 0.0
        biggest_user = ""
        monthly = {}  # month_key -> {kwh, cost, count}

        for s in items:
            energy = _get_session_energy(s)
            started_at = s.get("started_at", "")
            ended_at = s.get("ended_at", "")
            cost = _calc_session_cost(energy, started_at, ended_at or _utc_iso())

            total_kwh += energy
            total_cost += cost

            if energy > biggest_kwh:
                biggest_kwh = energy
                biggest_user = (s.get("meta") or {}).get("user", "Unknown")

            # Month key from started_at
            month_key = started_at[:7] if len(started_at) >= 7 else None
            if month_key:
                if month_key not in monthly:
                    monthly[month_key] = {"kwh": 0.0, "cost": 0.0, "count": 0}
                monthly[month_key]["kwh"] += energy
                monthly[month_key]["cost"] += cost
                monthly[month_key]["count"] += 1

                if month_key == current_month:
                    month_kwh += energy
                    month_cost += cost
                    month_sessions += 1

        # Sort monthly newest first
        sorted_monthly = sorted(monthly.items(), key=lambda x: x[0], reverse=True)
        monthly_list = [{"month": k, "kwh": v["kwh"], "cost": v["cost"], "count": v["count"]} for k, v in sorted_monthly]

        return {
            "total_sessions": len(items),
            "total_kwh": round(total_kwh, 2),
            "total_cost": round(total_cost, 2),
            "month_kwh": round(month_kwh, 2),
            "month_cost": round(month_cost, 2),
            "month_sessions": month_sessions,
            "biggest_kwh": round(biggest_kwh, 2),
            "biggest_user": biggest_user,
            "monthly": monthly_list,
            "users": sorted(all_users),
            # Chart data: last 12 months oldest first
            "chart_months": [{"month": k, "kwh": v["kwh"], "cost": v["cost"], "count": v["count"]} for k, v in sorted(monthly.items())[-12:]]
        }


@app.post("/api/session/{session_id}/note")
def api_session_note(session_id: str, body: dict):
    """Add or update a note on a session."""
    note = body.get("note", "").strip()
    
    with _sessions_lock:
        # Check current session first
        if current_session is not None and current_session.get("id") == session_id:
            if "meta" not in current_session:
                current_session["meta"] = {}
            current_session["meta"]["note"] = note
            _save_sessions()
            return {"ok": True}
        
        # Check completed sessions
        for s in sessions:
            if s.get("id") == session_id:
                if "meta" not in s:
                    s["meta"] = {}
                s["meta"]["note"] = note
                _save_sessions()
                return {"ok": True}
    
    return {"ok": False, "error": "Session not found"}


@app.post("/api/session/{session_id}/user")
def api_session_user(session_id: str, body: dict):
    """Change the user assigned to a session."""
    user = body.get("user", "").strip()
    if not user:
        return {"ok": False, "error": "User is required"}

    with _sessions_lock:
        # Check current session first
        if current_session is not None and current_session.get("id") == session_id:
            if "meta" not in current_session:
                current_session["meta"] = {}
            current_session["meta"]["user"] = user
            _save_sessions()
            return {"ok": True}

        # Check completed sessions
        for s in sessions:
            if s.get("id") == session_id:
                if "meta" not in s:
                    s["meta"] = {}
                s["meta"]["user"] = user
                _save_sessions()
                return {"ok": True}

    return {"ok": False, "error": "Session not found"}


@app.post("/api/session/{session_id}/neighbor")
def api_session_neighbor(session_id: str, body: dict):
    """Set/update the neighbour *charge price* on a session.

    Payment state lives in the payments ledger now (FIFO-allocated), so this no
    longer touches `neighbor_paid` — it only records what the session costs the
    neighbour."""
    price = body.get("price")
    if price is None or price == "":
        return {"ok": False, "error": "Price is required"}
    try:
        price = float(price)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Invalid price"}
    if price < 0:
        return {"ok": False, "error": "Price cannot be negative"}

    def _apply(s):
        if "meta" not in s:
            s["meta"] = {}
        s["meta"]["neighbor_price"] = price

    with _sessions_lock:
        if current_session is not None and current_session.get("id") == session_id:
            _apply(current_session)
            _save_sessions()
            return {"ok": True}
        for s in sessions:
            if s.get("id") == session_id:
                _apply(s)
                _save_sessions()
                return {"ok": True}
    return {"ok": False, "error": "Session not found"}


@app.post("/api/payments")
def api_payments_add(body: dict):
    """Record a payment a neighbour made (any amount, against their balance)."""
    user = (body.get("user") or "").strip()
    if not user:
        return {"ok": False, "error": "user required"}
    try:
        amount = float(body.get("amount"))
    except (TypeError, ValueError):
        return {"ok": False, "error": "Invalid amount"}
    if amount <= 0:
        return {"ok": False, "error": "Amount must be positive"}
    note = (body.get("note") or "").strip()
    paid_at = (body.get("paid_at") or "").strip() or _utc_iso()

    rec = {
        "id": _next_payment_id(),
        "user": user,
        "amount": round(amount, 2),
        "paid_at": paid_at,
        "note": note,
    }
    with _payments_lock:
        payments.append(rec)
        _save_payments()
    # Balance computed after releasing the lock (helpers take _payments_lock).
    return {"ok": True, "payment": rec, "balance": round(_user_balance(user), 2)}


@app.patch("/api/payments/{payment_id}")
def api_payments_update(payment_id: str, body: dict):
    """Edit a payment (fix a typo in amount/note/date)."""
    with _payments_lock:
        rec = next((p for p in payments if p.get("id") == payment_id), None)
        if rec is None:
            return {"ok": False, "error": "Payment not found"}
        if "amount" in body:
            try:
                amount = float(body.get("amount"))
            except (TypeError, ValueError):
                return {"ok": False, "error": "Invalid amount"}
            if amount <= 0:
                return {"ok": False, "error": "Amount must be positive"}
            rec["amount"] = round(amount, 2)
        if "note" in body:
            rec["note"] = (body.get("note") or "").strip()
        if body.get("paid_at"):
            rec["paid_at"] = body["paid_at"]
        _save_payments()
    return {"ok": True, "payment": rec}


@app.delete("/api/payments/{payment_id}")
def api_payments_delete(payment_id: str):
    """Remove a payment from the ledger."""
    with _payments_lock:
        before = len(payments)
        payments[:] = [p for p in payments if p.get("id") != payment_id]
        if len(payments) == before:
            return {"ok": False, "error": "Payment not found"}
        _save_payments()
    return {"ok": True}


@app.post("/api/payments/bulk-paid")
def api_payments_bulk_paid(body: dict):
    """Convenience: record one payment per user covering the selected sessions
    (sum of their neighbour prices). Sessions then settle via FIFO."""
    session_ids = body.get("session_ids") or []
    note = (body.get("payment_note") or "").strip()
    if not isinstance(session_ids, list) or not session_ids:
        return {"ok": False, "error": "session_ids required"}

    id_set = set(session_ids)
    with _sessions_lock:
        all_sessions = sessions + ([current_session] if current_session else [])
        sums: dict[str, float] = {}
        for s in all_sessions:
            if s.get("id") not in id_set:
                continue
            meta = s.get("meta") or {}
            price = meta.get("neighbor_price")
            if price is None:
                continue
            user = meta.get("user", "Unknown")
            try:
                sums[user] = sums.get(user, 0.0) + float(price)
            except (TypeError, ValueError):
                continue

    created = 0
    now = _utc_iso()
    with _payments_lock:
        for user, amount in sums.items():
            if amount <= 0:
                continue
            payments.append({
                "id": _next_payment_id(),
                "user": user,
                "amount": round(amount, 2),
                "paid_at": now,
                "note": note,
            })
            created += 1
        if created:
            _save_payments()
    return {"ok": True, "created": created}


def _empty_payment_group(user: str) -> dict:
    return {
        "user": user,
        "charges_total": 0.0,
        "payments_total": 0.0,
        "balance": 0.0,
        "outstanding": 0.0,
        "credit": 0.0,
        "kwh_total": 0.0,
        "last_rate_per_kwh": None,
        "payments": [],
    }


@app.get("/api/payments/summary")
def api_payments_summary():
    """Per-neighbour account: charges (session prices) − payments = balance."""
    with _payments_lock:
        pays = list(payments)
    with _sessions_lock:
        all_sessions = sessions[-MAX_SESSIONS:] + ([current_session] if current_session else [])

    groups: dict[str, dict] = {}
    # Charges from sessions (oldest-to-newest so last-seen wins for rate).
    for s in all_sessions:
        meta = s.get("meta") or {}
        price = meta.get("neighbor_price")
        if price is None:
            continue
        user = meta.get("user", "Unknown")
        energy = _get_session_energy(s)
        g = groups.setdefault(user, _empty_payment_group(user))
        try:
            g["charges_total"] += float(price)
        except (TypeError, ValueError):
            continue
        g["kwh_total"] += energy
        if energy > 0:
            g["last_rate_per_kwh"] = float(price) / energy

    # Payments from the ledger (users may have payments but no charges, or vice versa).
    pay_by_user: dict[str, list] = {}
    for p in pays:
        pay_by_user.setdefault(p.get("user", "Unknown"), []).append(p)
    for user, plist in pay_by_user.items():
        g = groups.setdefault(user, _empty_payment_group(user))
        g["payments"] = sorted(plist, key=lambda x: x.get("paid_at", ""), reverse=True)
        g["payments_total"] = sum(float(x.get("amount", 0) or 0) for x in plist)

    outstanding_total = 0.0
    received_total = 0.0
    credit_total = 0.0
    charges_all_time = 0.0
    for g in groups.values():
        bal = g["charges_total"] - g["payments_total"]
        outstanding_total += max(bal, 0.0)
        credit_total += max(-bal, 0.0)
        received_total += g["payments_total"]
        charges_all_time += g["charges_total"]
        g["balance"] = round(bal, 2)
        g["outstanding"] = round(max(bal, 0.0), 2)
        g["credit"] = round(max(-bal, 0.0), 2)
        g["charges_total"] = round(g["charges_total"], 2)
        g["payments_total"] = round(g["payments_total"], 2)
        g["kwh_total"] = round(g["kwh_total"], 2)
        if g["last_rate_per_kwh"] is not None:
            g["last_rate_per_kwh"] = round(g["last_rate_per_kwh"], 4)

    groups_list = sorted(groups.values(), key=lambda g: g["balance"], reverse=True)
    return {
        "groups": groups_list,
        "totals": {
            "outstanding": round(outstanding_total, 2),
            "received": round(received_total, 2),
            "credit": round(credit_total, 2),
            "all_time": round(charges_all_time, 2),
        }
    }


@app.get("/api/session/{session_id}/neighbors")
def api_session_neighbors(session_id: str):
    """Find sessions that can be merged: same user AND combined window stays
    fully within one period (clock-hours or regular-hours, no boundary crossing)."""

    def parse_ts(ts):
        if ts is None:
            return None
        try:
            return datetime.fromisoformat(ts.replace('Z', '+00:00'))
        except Exception:
            return None

    with _sessions_lock:
        all_sessions = sessions + ([current_session] if current_session else [])
        target = None
        for s in all_sessions:
            if s.get("id") == session_id:
                target = s
                break

        if target is None:
            return {"ok": False, "error": "Session not found"}

        target_user = target.get("meta", {}).get("user", "Unknown")
        t_start = parse_ts(target.get("started_at"))
        t_end = parse_ts(target.get("ended_at"))
        if t_start is None or t_end is None:
            return {"ok": True, "session": target, "neighbors": []}

        target_period = _span_period(t_start, t_end)
        if target_period == "mixed":
            return {"ok": True, "session": target, "neighbors": []}

        neighbors = []
        for s in all_sessions:
            if s.get("id") == session_id:
                continue
            if s.get("meta", {}).get("user", "Unknown") != target_user:
                continue

            s_start = parse_ts(s.get("started_at"))
            s_end = parse_ts(s.get("ended_at"))
            if s_start is None or s_end is None:
                continue

            combined_start = min(t_start, s_start)
            combined_end = max(t_end, s_end)
            if _span_period(combined_start, combined_end) == target_period:
                neighbors.append(s)

        return {"ok": True, "session": target, "neighbors": neighbors}


@app.get("/api/session/{session_id}/samples")
def api_session_samples(session_id: str):
    """Per-sample charging telemetry (kW / kWh / amps) for one session.
    For ongoing sessions appends a synthetic 'now' sample from latest_charge."""
    with _sessions_lock:
        target = None
        ongoing = False
        if current_session is not None and current_session.get("id") == session_id:
            target = current_session
            ongoing = True
        else:
            for s in sessions:
                if s.get("id") == session_id:
                    target = s
                    break

        if target is None:
            return {"ok": False, "error": "Session not found"}

        samples = _read_samples(session_id)

        if ongoing and latest_charge:
            samples.append(_make_sample(latest_charge, _utc_iso()))

        return {
            "ok": True,
            "session": {
                "id": target.get("id"),
                "started_at": target.get("started_at"),
                "ended_at": target.get("ended_at"),
                "meta": target.get("meta", {}),
            },
            "samples": samples,
            "ongoing": ongoing,
        }


@app.delete("/api/session/{session_id}")
def api_session_delete(session_id: str):
    """Delete a completed session. Cannot delete the current (ongoing) session."""
    global sessions

    with _sessions_lock:
        if current_session is not None and current_session.get("id") == session_id:
            return {"ok": False, "error": "Cannot delete ongoing session"}

        for i, s in enumerate(sessions):
            if s.get("id") == session_id:
                sessions.pop(i)
                _save_sessions()
                _delete_samples(session_id)
                return {"ok": True}

    return {"ok": False, "error": "Session not found"}


@app.post("/api/sessions/merge")
def api_sessions_merge(body: dict):
    """Merge multiple sessions into one."""
    global sessions
    
    session_ids = body.get("session_ids", [])
    if len(session_ids) < 2:
        return {"ok": False, "error": "Need at least 2 sessions to merge"}
    
    with _sessions_lock:
        # Find all sessions to merge
        to_merge = []
        for s in sessions:
            if s.get("id") in session_ids:
                to_merge.append(s)
        
        if len(to_merge) < 2:
            return {"ok": False, "error": "Could not find enough sessions to merge"}

        # Validate: same user and combined window in single period (clock or regular)
        users = {s.get("meta", {}).get("user", "Unknown") for s in to_merge}
        if len(users) > 1:
            return {"ok": False, "error": "All sessions must have the same user"}

        def _parse(ts):
            if ts is None:
                return None
            try:
                return datetime.fromisoformat(ts.replace('Z', '+00:00'))
            except Exception:
                return None

        starts = [_parse(s.get("started_at")) for s in to_merge]
        ends = [_parse(s.get("ended_at")) for s in to_merge]
        if any(x is None for x in starts) or any(x is None for x in ends):
            return {"ok": False, "error": "Sessions missing start/end times"}
        if _span_period(min(starts), max(ends)) == "mixed":
            return {"ok": False, "error": "Sessions cross between regular and clock hours"}

        # Sort by start time
        to_merge.sort(key=lambda x: x.get("started_at", ""))
        
        # Create merged session
        first = to_merge[0]
        last = to_merge[-1]
        
        # Use the user from the most recent session (or first non-Unknown)
        user = "Unknown"
        for s in reversed(to_merge):
            u = s.get("meta", {}).get("user", "Unknown")
            if u != "Unknown" and u != "Unknown (offline)":
                user = u
                break
        
        # Calculate total energy by summing individual session energies
        total_energy = 0.0
        for s in to_merge:
            e = s.get("session_energy_kwh")
            if e is not None:
                total_energy += e
            elif s.get("start_amount_kwh") is not None and s.get("end_amount_kwh") is not None:
                total_energy += max(0.0, s.get("end_amount_kwh") - s.get("start_amount_kwh"))
        
        merged = {
            "id": first.get("id"),  # Keep first session's ID
            "started_at": first.get("started_at"),
            "ended_at": last.get("ended_at"),
            "start_amount_kwh": first.get("start_amount_kwh"),
            "end_amount_kwh": last.get("end_amount_kwh"),
            "session_energy_kwh": total_energy,
            "meta": {
                "plug_state": last.get("meta", {}).get("plug_state"),
                "output_state": last.get("meta", {}).get("output_state"),
                "current_state": last.get("meta", {}).get("current_state"),
                "user": user,
                "merged_from": session_ids,
            }
        }
        
        # Remove old sessions and add merged one
        sessions = [s for s in sessions if s.get("id") not in session_ids]
        sessions.append(merged)
        
        # Sort by start time
        sessions.sort(key=lambda x: x.get("started_at", ""))

        _save_sessions()
        _merge_sample_files(merged["id"], session_ids)

        return {"ok": True, "merged": merged}


@app.get("/api/settings")
def api_get_settings():
    return app_settings


@app.post("/api/settings")
def api_post_settings(new_settings: dict):
    global app_settings
    # Update only known keys
    if "clock_start" in new_settings:
        app_settings["clock_start"] = new_settings["clock_start"]
    if "clock_end" in new_settings:
        app_settings["clock_end"] = new_settings["clock_end"]
    if "users" in new_settings and isinstance(new_settings["users"], list):
        app_settings["users"] = new_settings["users"]
    if "user_colors" in new_settings and isinstance(new_settings["user_colors"], dict):
        app_settings["user_colors"] = {
            str(user): colour
            for user, colour in new_settings["user_colors"].items()
            if colour in USER_COLOR_KEYS
        }
    if "selected_user" in new_settings:
        app_settings["selected_user"] = new_settings["selected_user"]
    if "price_per_kwh" in new_settings:
        try:
            app_settings["price_per_kwh"] = float(new_settings["price_per_kwh"])
        except (TypeError, ValueError):
            pass
    if "battery_capacity_kwh" in new_settings:
        try:
            app_settings["battery_capacity_kwh"] = float(new_settings["battery_capacity_kwh"])
        except (TypeError, ValueError):
            pass
    if "clock_discount_percent" in new_settings:
        try:
            app_settings["clock_discount_percent"] = int(new_settings["clock_discount_percent"])
        except (TypeError, ValueError):
            pass
    if "telegram_enabled" in new_settings:
        app_settings["telegram_enabled"] = bool(new_settings["telegram_enabled"])
    if "telegram_notify_service_up" in new_settings:
        app_settings["telegram_notify_service_up"] = bool(new_settings["telegram_notify_service_up"])
    _save_settings(app_settings)
    return {"ok": True, "settings": app_settings}


def pause_ble_for(seconds: int):
    # stop bridge
    subprocess.run(["sudo", "systemctl", "stop", "evseMQTT"], check=False)

    # restart after delay
    def resume():
        subprocess.run(["sudo", "systemctl", "start", "evseMQTT"], check=False)

    t = threading.Timer(seconds, resume)
    t.daemon = True
    t.start()


@app.post("/api/pause_ble/{seconds}")
def api_pause_ble(seconds: int):
    seconds = max(5, min(seconds, 600))  # clamp 5s..10min for safety
    pause_ble_for(seconds)
    return {"ok": True, "paused_for": seconds}


@app.post("/api/restart_ble")
def api_restart_ble():
    """Restart evseMQTT service to reconnect Bluetooth."""
    subprocess.run(["sudo", "systemctl", "restart", "evseMQTT"], check=False)
    return {"ok": True, "message": "evseMQTT service restarted"}


@app.post("/api/telegram/test")
def api_telegram_test():
    """Send a test message to Telegram."""
    if not _telegram_enabled():
        return {"ok": False, "error": "Telegram messages are disabled in Settings"}
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return {"ok": False, "error": "Telegram not configured"}
    
    import random
    messages = [
        "🚗⚡ Beep boop! Your MG4 says hi! It's dreaming of electrons...",
        "🔌 Testing 1, 2, 3... Is this thing on? Your charger is ready to party!",
        "⚡ Shocking news! Your Telegram notifications are working! 🎉",
        "🔋 Your car whispered: 'Feed me electrons!' - Notification test successful!",
        "🚀 Houston, we have connection! Your charger is online and feeling electric!",
        "⚡ Plot twist: Your charger just sent you a message. Mind = blown! 🤯",
        "🔌 Your MG4 wanted to say: 'I love you more than gasoline!' 💚",
        "🎮 Achievement unlocked: Telegram notifications configured! +100 EV points!",
    ]
    message = random.choice(messages)
    _send_telegram(message)
    return {"ok": True, "message": message}


def _send_telegram_file(file_path: str, caption: str = "", silent: bool = True):
    """Send a file via Telegram bot (blocking). Silent mode disables notification sound."""
    if not _telegram_enabled():
        return False, "Telegram messages are disabled in Settings"
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False, "Telegram not configured"
    
    try:
        import urllib.request
        import urllib.parse
        
        # Read file content
        with open(file_path, 'r', encoding='utf-8') as f:
            content = f.read()
        
        # Create multipart form data
        boundary = '----WebKitFormBoundary7MA4YWxkTrZu0gW'
        filename = os.path.basename(file_path)
        
        body = (
            f'--{boundary}\r\n'
            f'Content-Disposition: form-data; name="chat_id"\r\n\r\n'
            f'{TELEGRAM_CHAT_ID}\r\n'
            f'--{boundary}\r\n'
            f'Content-Disposition: form-data; name="document"; filename="{filename}"\r\n'
            f'Content-Type: application/json\r\n\r\n'
            f'{content}\r\n'
        )
        
        if caption:
            body += (
                f'--{boundary}\r\n'
                f'Content-Disposition: form-data; name="caption"\r\n\r\n'
                f'{caption}\r\n'
            )
        
        if silent:
            body += (
                f'--{boundary}\r\n'
                f'Content-Disposition: form-data; name="disable_notification"\r\n\r\n'
                f'true\r\n'
            )
        
        body += f'--{boundary}--\r\n'
        
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendDocument"
        req = urllib.request.Request(
            url,
            data=body.encode('utf-8'),
            headers={'Content-Type': f'multipart/form-data; boundary={boundary}'}
        )
        if not _telegram_enabled():
            return False, "Telegram messages are disabled in Settings"
        urllib.request.urlopen(req, timeout=30)
        return True, "File sent successfully"
    except Exception as e:
        return False, str(e)


def _build_status_message() -> str:
    """Build a rich status message from current charger state."""
    lines = []

    # Availability
    status_emoji = "🟢" if availability == "online" else "🔴" if availability == "offline" else "⚪"
    lines.append(f"{status_emoji} <b>Charger: {availability.upper()}</b>")

    # Staleness check
    if last_mqtt_update > 0:
        age = time.time() - last_mqtt_update
        if age > 120:
            mins = int(age // 60)
            lines.append(f"⏱ Last update: {mins}m ago")

    # Plug / output / error state
    plug = latest_charge.get("plug_state", "unknown")
    output = latest_charge.get("output_state", "unknown")
    error = latest_charge.get("error_details", "")
    lines.append(f"🔌 Plug: {plug} | Output: {output}")

    if error and "no error" not in error.lower():
        lines.append(f"⚠️ Error: {error}")

    # Amps
    amps = latest_config.get("charge_amps")
    if amps is not None:
        lines.append(f"⚡ Amps: {amps}A")

    # Current session (if charging)
    if current_session is not None:
        lines.append("")
        lines.append("🔋 <b>Currently Charging</b>")
        user = (current_session.get("meta") or {}).get("user", "Unknown")
        lines.append(f"👤 User: {user}")

        started = current_session.get("started_at", "")
        if started:
            try:
                start_dt = datetime.fromisoformat(started.replace("Z", "+00:00"))
                duration_sec = (datetime.utcnow() - start_dt.replace(tzinfo=None)).total_seconds()
                hours = int(duration_sec // 3600)
                mins = int((duration_sec % 3600) // 60)
                lines.append(f"⏱ Duration: {hours}h {mins}m")
            except Exception:
                pass

        start_amt = current_session.get("start_amount_kwh")
        end_amt = current_session.get("end_amount_kwh")
        if start_amt is not None and end_amt is not None:
            energy = max(0.0, float(end_amt) - float(start_amt))
            battery_cap = app_settings.get("battery_capacity_kwh", 64.0)
            battery_pct = round((energy / battery_cap) * 100) if battery_cap > 0 else 0
            price = app_settings.get("price_per_kwh", 0.55)
            cost_est = energy * price
            lines.append(f"⚡ Energy: {energy:.2f} kWh (+{battery_pct}%)")
            lines.append(f"💰 Cost est: ₪{cost_est:.2f}")
    else:
        lines.append("")
        lines.append("💤 <b>Not charging</b>")

    # Monthly stats
    now = datetime.utcnow()
    current_month = f"{now.year}-{now.month:02d}"
    m_kwh = 0.0
    m_cost = 0.0
    m_sessions = 0

    with _sessions_lock:
        for s in sessions:
            started_at = s.get("started_at", "")
            if started_at[:7] == current_month:
                energy = _get_session_energy(s)
                m_kwh += energy
                m_cost += _calc_session_cost(energy, started_at, s.get("ended_at") or _utc_iso())
                m_sessions += 1

    lines.append("")
    month_name = now.strftime("%B %Y")
    lines.append(f"📊 <b>{month_name}</b>")
    lines.append(f"   Sessions: {m_sessions}")
    lines.append(f"   Energy: {m_kwh:.1f} kWh")
    lines.append(f"   Cost: ₪{m_cost:.2f}")

    return "\n".join(lines)


_TELEGRAM_MENU_MARKUP = {
    "inline_keyboard": [
        [{"text": "▶️ Start", "callback_data": "start"}],
        [{"text": "📊 Status", "callback_data": "status"}],
        [{"text": "📖 Help", "callback_data": "help"}],
        [{"text": "🔄 Update", "callback_data": "update"}],
    ]
}

REPO_DIR = Path(__file__).resolve().parent


def _clip(text: str, limit: int = 500) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def _git_output(args: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        args,
        cwd=REPO_DIR,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )


def _pull_main() -> tuple[bool, str, bool]:
    """Fast-forward the checkout to origin/main.

    Returns (ok, message, changed).
    """
    try:
        before = _git_output(["git", "rev-parse", "--short", "HEAD"], timeout=15)
        if before.returncode != 0:
            return False, html.escape(_clip(before.stderr or before.stdout or "git rev-parse failed")), False
        old = before.stdout.strip()
        pull = _git_output(["git", "pull", "--ff-only", "origin", "main"])
        if pull.returncode != 0:
            err = pull.stderr or pull.stdout or "git pull failed"
            return False, html.escape(_clip(err)), False
        after = _git_output(["git", "rev-parse", "--short", "HEAD"], timeout=15)
        new = after.stdout.strip() if after.returncode == 0 else old
        if old == new:
            return True, f"Already on <code>{html.escape(new)}</code>.", False
        return True, f"<code>{html.escape(old)}</code> → <code>{html.escape(new)}</code>", True
    except subprocess.TimeoutExpired:
        return False, "git timed out", False
    except Exception as e:
        return False, html.escape(str(e)), False


def _schedule_evse_ui_restart():
    """Restart after the Telegram reply has been sent. Failure is reported back."""
    def _restart():
        try:
            result = subprocess.run(
                ["sudo", "-n", "systemctl", "restart", "evse-ui"],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except Exception as e:
            _send_telegram(f"⚠️ <b>Restart failed</b>\n{html.escape(str(e))}")
            return
        if result.returncode != 0:
            err = result.stderr or result.stdout or "systemctl restart evse-ui failed"
            _send_telegram(
                "⚠️ <b>Restart failed</b>\n"
                f"<code>{html.escape(_clip(err))}</code>\n"
                "The Pi user needs passwordless sudo for <code>systemctl restart evse-ui</code>."
            )

    timer = threading.Timer(2.0, _restart)
    timer.daemon = True
    timer.start()


# In-progress /start conversation for the configured chat.
_start_wizard: dict = {}
_START_WIZARD_TTL = 10 * 60
_CHARGE_AMPS = list(range(6, 17))


def _amps_kw(amps: int) -> str:
    """Three-phase power at 230V per phase: 3 × 230V × amps."""
    return f"{3 * amps * 230 / 1000:.1f}"


def _plug_text(value) -> str:
    return " ".join(str(value or "").replace("_", " ").split()).casefold()


def _is_connected_unlocked(value) -> bool:
    # evseMQTT plug index 2 is "Connected Unlocked".
    if isinstance(value, int) and value == 2:
        return True
    return _plug_text(value) == "connected unlocked"


def _plug_value(charge: dict):
    if not isinstance(charge, dict):
        return None
    for key in ("plug_state", "plugState", "PlugState", "plug"):
        if key in charge and charge.get(key) not in (None, ""):
            return charge.get(key)
    for value in charge.values():
        if isinstance(value, str) and _is_connected_unlocked(value):
            return value
    return None


def _remember_charge(charge: dict):
    """Keep the latest plug reading, including for other processes of this app."""
    global _charge_cache
    plug = _plug_value(charge)
    if plug in (None, ""):
        return
    cached = {
        "plug_state": plug,
        "output_state": charge.get("output_state"),
        "current_energy": charge.get("current_energy"),
        "ts": time.time(),
    }
    _charge_cache = cached
    try:
        with open(_CHARGE_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cached, f)
    except Exception:
        pass


def _cached_charge() -> dict:
    if _charge_cache and time.time() - float(_charge_cache.get("ts") or 0) < 120:
        return _charge_cache
    try:
        with open(_CHARGE_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    if time.time() - float(data.get("ts") or 0) > 120:
        return {}
    return data


def _charge_for_start() -> dict:
    """Prefer the in-memory packet, then the last reading that actually had a plug."""
    if isinstance(latest_charge, dict) and _plug_value(latest_charge) not in (None, ""):
        return latest_charge
    return _cached_charge() or (latest_charge if isinstance(latest_charge, dict) else {})


def _can_start_charge() -> tuple[bool, str]:
    """Charging can begin only while the plug is Connected Unlocked and idle."""
    charge = _charge_for_start()
    seen_at = float(charge.get("ts") or 0) or last_mqtt_update
    if seen_at <= 0 or time.time() - seen_at > 120:
        return False, "No recent charger data, so I can't confirm the car is connected."
    plug = _plug_value(charge)
    if not _is_connected_unlocked(plug):
        shown = html.escape(str(plug).strip() if plug not in (None, "") else "not reported yet")
        return False, (
            "Can't start.\n"
            f"Plug is <b>{shown}</b>.\n"
            "It has to be <b>Connected Unlocked</b>."
        )
    try:
        energy = float(charge.get("current_energy") or 0)
    except (TypeError, ValueError):
        energy = 0
    if current_session is not None or _get_current_energy() > 0 or energy > 0:
        return False, "Charging is already running."
    return True, ""


def _wizard_users() -> list[str]:
    users = app_settings.get("users") or []
    names = [str(u).strip() for u in users if str(u).strip()]
    return names or ["User"]


def _clear_start_wizard():
    _start_wizard.clear()


def _wizard_fresh() -> dict | None:
    state = _start_wizard.get("state")
    if not state:
        return None
    if time.time() - state.get("at", 0) > _START_WIZARD_TTL:
        _clear_start_wizard()
        return None
    return state


def _user_keyboard() -> dict:
    rows = []
    row = []
    for i, name in enumerate(_wizard_users()):
        row.append({"text": name, "callback_data": f"su:{i}"})
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": "Cancel", "callback_data": "sx"}])
    return {"inline_keyboard": rows}


def _amps_keyboard() -> dict:
    rows = []
    row = []
    for amps in _CHARGE_AMPS:
        row.append({"text": f"{amps}A · {_amps_kw(amps)} kW", "callback_data": f"sa:{amps}"})
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": "Cancel", "callback_data": "sx"}])
    return {"inline_keyboard": rows}


def _begin_start_wizard():
    ok, reason = _can_start_charge()
    if not ok:
        _clear_start_wizard()
        return reason, _TELEGRAM_MENU_MARKUP
    _start_wizard["state"] = {"step": "user", "at": time.time()}
    return "Who is charging?", _user_keyboard()


def _wizard_pick_user(index: int):
    ok, reason = _can_start_charge()
    if not ok:
        _clear_start_wizard()
        return reason, _TELEGRAM_MENU_MARKUP
    users = _wizard_users()
    if index < 0 or index >= len(users):
        return "Pick a user from the buttons.", _user_keyboard()
    user = users[index]
    _start_wizard["state"] = {"step": "amps", "user": user, "at": time.time()}
    return (
        f"Charge rate for <b>{html.escape(user)}</b>?\n"
        "The charger sets amps. Three-phase, 6A is 4.1 kW and 16A is 11.0 kW.",
        _amps_keyboard(),
    )


def _wizard_pick_amps(amps: int):
    state = _wizard_fresh()
    if not state or state.get("step") != "amps" or not state.get("user"):
        return _begin_start_wizard()
    if amps not in _CHARGE_AMPS:
        return "Pick a rate from 6A to 16A.", _amps_keyboard()
    ok, reason = _can_start_charge()
    if not ok:
        _clear_start_wizard()
        return reason, _TELEGRAM_MENU_MARKUP
    user = state["user"]
    _clear_start_wizard()
    try:
        _start_charging(user, amps)
    except Exception as e:
        return f"❌ <b>Start failed</b>\n{html.escape(str(e))}", _TELEGRAM_MENU_MARKUP
    return (
        f"▶️ Starting for <b>{html.escape(user)}</b> at <b>{amps}A</b> ({_amps_kw(amps)} kW).",
        _TELEGRAM_MENU_MARKUP,
    )


def _handle_start_wizard(cmd: str):
    """Continue a /start conversation. Returns a reply, or None if this text is not part of it."""
    if cmd in ("/cancel", "cancel", "sx"):
        if _wizard_fresh():
            _clear_start_wizard()
            return "Start cancelled.", _TELEGRAM_MENU_MARKUP
        return None

    if cmd in ("/status", "status", "/help", "help", "/update", "update"):
        _clear_start_wizard()
        return None

    if cmd in ("/start", "start"):
        return _begin_start_wizard()

    if cmd.startswith("su:"):
        try:
            index = int(cmd.split(":", 1)[1])
        except ValueError:
            return "Pick a user from the buttons.", _user_keyboard()
        return _wizard_pick_user(index)

    if cmd.startswith("sa:"):
        try:
            amps = int(cmd.split(":", 1)[1])
        except ValueError:
            return "Pick a rate from the buttons.", _amps_keyboard()
        return _wizard_pick_amps(amps)

    state = _wizard_fresh()
    if not state or cmd.startswith("/"):
        if cmd.startswith("/") and state:
            _clear_start_wizard()
        return None

    if state.get("step") == "user":
        wanted = cmd.strip().lower()
        for i, name in enumerate(_wizard_users()):
            if name.lower() == wanted:
                return _wizard_pick_user(i)
        return "Pick a user from the buttons.", _user_keyboard()

    if state.get("step") == "amps":
        try:
            amps = int(cmd)
        except ValueError:
            return "Pick a rate from the buttons, or send an amp value from 6 to 16.", _amps_keyboard()
        return _wizard_pick_amps(amps)

    return None


def _telegram_update() -> str:
    ok, detail, changed = _pull_main()
    if not ok:
        return f"❌ <b>Update failed</b>\n{detail}"
    if not changed:
        return f"✅ <b>Up to date</b>\n{detail}"
    _schedule_evse_ui_restart()
    return f"🔄 <b>Updating</b>\n{detail}\nRestarting evse-ui…"


def _handle_telegram_command(text: str):
    """Parse a Telegram message and return (response, reply_markup) or None to ignore."""
    cmd = text.strip().lower()

    # Strip @botname suffix (group chats send "/status@MyBot")
    if "@" in cmd:
        cmd = cmd.split("@")[0]

    wizard = _handle_start_wizard(cmd)
    if wizard:
        return wizard

    if cmd in ("/status", "status"):
        return _build_status_message(), _TELEGRAM_MENU_MARKUP

    if cmd in ("/update", "update"):
        return _telegram_update(), _TELEGRAM_MENU_MARKUP

    if cmd in ("/help", "help"):
        return (
            "📖 <b>Available Commands</b>\n"
            "\n"
            "<b>/start</b> - Start charging (who, then rate). Car must be Connected Unlocked\n"
            "<b>/status</b> - Charger state, session info, monthly stats\n"
            "<b>/update</b> - Pull main and restart evse-ui\n"
            "<b>/cancel</b> - Cancel a start in progress\n"
            "<b>/help</b> - Show this message\n"
            "\n"
            "Or just tap the buttons below 👇"
        ), _TELEGRAM_MENU_MARKUP

    return None


def _telegram_poll_loop():
    """Long-poll Telegram getUpdates API and dispatch commands."""
    import urllib.request
    import urllib.parse

    offset = 0
    base_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    backoff = 1
    max_backoff = 60

    print(f"[Telegram] Polling started (chat_id={TELEGRAM_CHAT_ID})")

    while True:
        try:
            params = urllib.parse.urlencode({
                "offset": offset,
                "timeout": 30,
                "allowed_updates": '["message","callback_query"]',
            })
            url = f"{base_url}?{params}"
            req = urllib.request.Request(url)
            resp = urllib.request.urlopen(req, timeout=40)
            data = json.loads(resp.read().decode())

            if not data.get("ok"):
                print(f"[Telegram] getUpdates error: {data}")
                time.sleep(backoff)
                backoff = min(backoff * 2, max_backoff)
                continue

            backoff = 1

            results = data.get("result", [])
            if results:
                print(f"[Telegram] Got {len(results)} update(s)")

            for update in results:
                update_id = update.get("update_id", 0)
                offset = max(offset, update_id + 1)

                # Consume muted commands so they are not replayed when re-enabled.
                if not _telegram_enabled():
                    continue

                # Handle inline button presses
                callback = update.get("callback_query")
                if callback:
                    cb_chat_id = str(callback.get("message", {}).get("chat", {}).get("id", ""))
                    cb_data = callback.get("data", "")
                    cb_id = callback.get("id")
                    print(f"[Telegram] Button pressed: {cb_data!r} in chat {cb_chat_id}")

                    if cb_chat_id == TELEGRAM_CHAT_ID:
                        try:
                            result = _handle_telegram_command(cb_data)
                            if result:
                                response, markup = result
                                _send_telegram(response, silent=True, reply_markup=markup)
                        except Exception as e:
                            print(f"[Telegram] Callback error: {e}")

                    # Answer callback to remove "loading" spinner on button
                    try:
                        answer_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/answerCallbackQuery"
                        answer_data = json.dumps({"callback_query_id": cb_id}).encode()
                        answer_req = urllib.request.Request(answer_url, data=answer_data, headers={"Content-Type": "application/json"})
                        urllib.request.urlopen(answer_req, timeout=5)
                    except Exception:
                        pass
                    continue

                message = update.get("message")
                if not message:
                    continue

                chat_id = str(message.get("chat", {}).get("id", ""))
                text = message.get("text", "")
                sender = message.get("from", {}).get("first_name", "?")
                print(f"[Telegram] Message from {sender} in chat {chat_id}: {text!r}")

                if chat_id != TELEGRAM_CHAT_ID:
                    print(f"[Telegram] Ignored: chat_id {chat_id} != {TELEGRAM_CHAT_ID}")
                    continue

                if not text:
                    continue

                try:
                    result = _handle_telegram_command(text)
                    if result:
                        response, markup = result
                        print(f"[Telegram] Replying to command: {text!r}")
                        _send_telegram(response, silent=True, reply_markup=markup)
                    else:
                        print(f"[Telegram] No handler for: {text!r}")
                except Exception as e:
                    print(f"[Telegram] Command error: {e}")

        except Exception as e:
            print(f"Telegram poll error: {e}")
            time.sleep(backoff)
            backoff = min(backoff * 2, max_backoff)


# Register bot commands with Telegram (makes them clickable in chat menu)
def _register_telegram_commands():
    try:
        import urllib.request
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setMyCommands"
        commands = json.dumps({"commands": [
            {"command": "start", "description": "Start charging: who, then rate"},
            {"command": "status", "description": "Charger state, session info, monthly stats"},
            {"command": "update", "description": "Pull main and restart evse-ui"},
            {"command": "cancel", "description": "Cancel a start in progress"},
            {"command": "help", "description": "Show available commands"},
        ]}).encode()
        req = urllib.request.Request(url, data=commands, headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10)
        print("[Telegram] Bot commands registered")
    except Exception as e:
        print(f"[Telegram] Failed to register commands: {e}")

# Start Telegram polling thread for 2-way communication
if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
    _register_telegram_commands()
    threading.Thread(target=_telegram_poll_loop, daemon=True, name="telegram-poll").start()


@app.post("/api/telegram/send-sessions")
def api_telegram_send_sessions():
    """Send sessions.json via Telegram."""
    if not _telegram_enabled():
        return {"ok": False, "error": "Telegram messages are disabled in Settings"}
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return {"ok": False, "error": "Telegram not configured"}
    
    if not os.path.exists(SESSIONS_FILE):
        return {"ok": False, "error": "Sessions file not found"}
    
    success, msg = _send_telegram_file(SESSIONS_FILE, "📋 Sessions data export")
    return {"ok": success, "message": msg if success else None, "error": msg if not success else None}


@app.post("/api/telegram/send-settings")
def api_telegram_send_settings():
    """Send settings.json via Telegram."""
    if not _telegram_enabled():
        return {"ok": False, "error": "Telegram messages are disabled in Settings"}
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return {"ok": False, "error": "Telegram not configured"}
    
    if not os.path.exists(SETTINGS_FILE):
        return {"ok": False, "error": "Settings file not found"}
    
    success, msg = _send_telegram_file(SETTINGS_FILE, "⚙️ Settings data export")
    return {"ok": success, "message": msg if success else None, "error": msg if not success else None}


@app.post("/api/telegram/send-payments")
def api_telegram_send_payments():
    """Send payments.json via Telegram."""
    if not _telegram_enabled():
        return {"ok": False, "error": "Telegram messages are disabled in Settings"}
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return {"ok": False, "error": "Telegram not configured"}

    if not os.path.exists(PAYMENTS_FILE):
        return {"ok": False, "error": "Payments file not found"}

    success, msg = _send_telegram_file(PAYMENTS_FILE, "💸 Payments data export")
    return {"ok": success, "message": msg if success else None, "error": msg if not success else None}


@app.post("/api/start")
def api_start():
    # Backwards‑compat: start without explicit user (records as "Unknown")
    return api_start_for("Unknown")


def _start_charging(user: str, amps: int | None = None) -> int:
    """Record who is charging and send start at the given amps."""
    global app_settings
    app_settings["selected_user"] = user
    _save_settings(app_settings)

    if amps is None:
        amps = latest_config.get("charge_amps") or 16
    amps = int(amps)
    payload = json.dumps({"charge_state": 1, "charge_amps": amps})
    publish(payload)
    _schedule_command_verify("start")
    return amps


@app.post("/api/start_for/{user}")
def api_start_for(user: str):
    amps = _start_charging(user)
    return {"ok": True, "amps": amps, "user": user}


@app.post("/api/stop")
def api_stop():
    publish(STOP_PAYLOAD)
    _schedule_command_verify("stop")
    return {"ok": True}


@app.post("/api/amps/{amps}")
def api_amps(amps: int):
    payload = json.dumps({"charge_amps": amps})
    publish(payload)
    _schedule_command_verify("amps", expected=amps)
    return {"ok": True, "amps": amps}


# Placeholder -> partial template file. Substituted by _read_template().
_PARTIALS = {
    "{{CHART_MODAL}}": "_chart_modal.html",
    "{{SIDEBAR}}": "_sidebar.html",
    "{{NAV_BUTTON}}": "_nav_button.html",
    "{{NAV_BUTTON_RIGHT}}": "_nav_button_right.html",
    "{{ACTION_SHEET}}": "_action_sheet.html",
    "{{USER_COLORS}}": "_user_colors.html",
    "{{NEIGHBOR_PRICING}}": "_neighbor_pricing.html",
}


def _read_template(name: str) -> str:
    """Read an HTML template file, substituting {{PLACEHOLDER}} tokens with shared partials."""
    template_path = TEMPLATES_DIR / name
    with open(template_path, "r", encoding="utf-8") as f:
        html = f.read()
    for token, partial_name in _PARTIALS.items():
        if token in html:
            with open(TEMPLATES_DIR / partial_name, "r", encoding="utf-8") as f:
                html = html.replace(token, f.read())
    return html


def _check_auth(evse_auth: str | None):
    """Check if user is authenticated, return redirect if not."""
    if not _verify_auth_token(evse_auth):
        return RedirectResponse(url="/login", status_code=302)
    return None


@app.get("/login")
def login_page():
    html = _read_template("login.html")
    return HTMLResponse(html)


@app.post("/api/login")
def api_login(response: Response, pin: str):
    if pin == AUTH_PIN:
        token = _generate_auth_token()
        response.set_cookie(
            key=AUTH_COOKIE_NAME,
            value=token,
            max_age=AUTH_COOKIE_MAX_AGE,
            httponly=True,
            samesite="strict",
        )
        return {"ok": True}
    return {"ok": False, "error": "Invalid PIN"}


@app.get("/")
def ui(evse_auth: str | None = Cookie(default=None)):
    redirect = _check_auth(evse_auth)
    if redirect:
        return redirect
    html = _read_template("index.html")
    return HTMLResponse(html)


@app.get("/settings")
def settings_page(evse_auth: str | None = Cookie(default=None)):
    redirect = _check_auth(evse_auth)
    if redirect:
        return redirect
    html = _read_template("settings.html")
    return HTMLResponse(html)


@app.get("/sessions")
def sessions_page(evse_auth: str | None = Cookie(default=None)):
    redirect = _check_auth(evse_auth)
    if redirect:
        return redirect
    html = _read_template("sessions.html")
    return HTMLResponse(html)


@app.get("/calculator")
def calculator_page(evse_auth: str | None = Cookie(default=None)):
    redirect = _check_auth(evse_auth)
    if redirect:
        return redirect
    html = _read_template("calculator.html")
    return HTMLResponse(html)


@app.get("/payments")
def payments_page(evse_auth: str | None = Cookie(default=None)):
    redirect = _check_auth(evse_auth)
    if redirect:
        return redirect
    html = _read_template("payments.html")
    return HTMLResponse(html)


@app.get("/profits")
def profits_page(evse_auth: str | None = Cookie(default=None)):
    redirect = _check_auth(evse_auth)
    if redirect:
        return redirect
    html = _read_template("profits.html")
    return HTMLResponse(html)


@app.get("/monthly")
def monthly_page(evse_auth: str | None = Cookie(default=None)):
    redirect = _check_auth(evse_auth)
    if redirect:
        return redirect
    html = _read_template("monthly.html")
    return HTMLResponse(html)
