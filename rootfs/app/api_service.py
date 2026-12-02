#!/usr/bin/env python3
"""
Advanced Phone System - Main API Service
Handles calls, broadcasts, and Home Assistant integration
"""
import asyncio
import csv
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import List, Dict, Optional

import aiofiles
from fastapi import FastAPI, HTTPException, Request, UploadFile, File, Response, Cookie
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, StreamingResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from gtts import gTTS
from pydantic import BaseModel

# ============================================================================
# AUTHENTICATION CONFIGURATION
# ============================================================================
WEB_AUTH_ENABLED = os.environ.get('WEB_AUTH_ENABLED', 'false').lower() == 'true'
WEB_AUTH_USERNAME = os.environ.get('WEB_AUTH_USERNAME', 'admin')
WEB_AUTH_PASSWORD = os.environ.get('WEB_AUTH_PASSWORD', 'admin')

# Session storage (in-memory)
# Format: {token: {"expires": datetime, "duration_seconds": int}}
active_sessions: Dict[str, dict] = {}
SESSION_DURATION = timedelta(hours=24)
REMEMBER_ME_DURATION = timedelta(days=30)

class CallDirection(str, Enum):
    INTERNAL = "internal"
    OUTBOUND = "outbound"
    INBOUND = "inbound"


def detect_call_type(number: str) -> tuple:
    """
    Detect if number is internal or external
    Returns: (CallDirection, formatted_number)
    """
    # Remove non-digits
    digits = ''.join(filter(str.isdigit, number))
    
    # Internal: 2-4 digits
    if len(digits) <= 4:
        logger.info(f"🏠 INTERNAL call detected: {digits}")
        return (CallDirection.INTERNAL, digits)
    
    # External: 10+ digits
    elif len(digits) >= 10:
        # Format to E.164
        if len(digits) == 10:
            formatted = f'+1{digits}'
        elif len(digits) == 11 and digits[0] == '1':
            formatted = f'+{digits}'
        else:
            formatted = f'+{digits}'
        
        logger.info(f"📤 OUTBOUND call detected: {formatted}")
        return (CallDirection.OUTBOUND, formatted)
    
    else:
        raise ValueError(f"Invalid number: {number}")


def get_channel_string(direction: CallDirection, number: str) -> str:
    """Generate Asterisk channel string for chan_sip"""
    if direction == CallDirection.INTERNAL:
        return f"SIP/{number}"
    else:
        # Remove + for trunk routing
        clean = number.lstrip('+')
        return f"SIP/trunk_main/{clean}"

# ============================================================================
# ADD-ON OPTIONS
# ============================================================================
# Home Assistant writes the add-on's Configuration tab to this file. Options only
# change when the add-on restarts, so they are read once at import time.
CONFIG_FILE = "/data/options.json"


def _read_options() -> dict:
    try:
        with open(CONFIG_FILE, 'r') as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _int_option(value, default: int, lo: int, hi: int) -> int:
    """Parse an int option/request value, falling back to default and clamping."""
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, number))


OPTIONS: dict = _read_options()

# --- log_level -------------------------------------------------------------
_LOG_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}
LOG_LEVEL_NAME = str(OPTIONS.get("log_level") or "info").lower()
if LOG_LEVEL_NAME not in _LOG_LEVELS:
    LOG_LEVEL_NAME = "info"

logging.basicConfig(
    level=_LOG_LEVELS[LOG_LEVEL_NAME],
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)

# --- call_timing -----------------------------------------------------------
# One source of truth for every outbound call (dashboard, API, HA services,
# broadcasts and scheduled calls). Per-call values sent with a request still
# win; anything left out falls back to these add-on defaults.
_timing_opts = OPTIONS.get("call_timing") or {}
CALL_TIMING = {
    # Seconds to let the phone ring before giving up on an attempt (WaitTime).
    "max_ring_time": _int_option(_timing_opts.get("max_ring_time"), 45, 10, 120),
    # Extra attempts after the first one fails (MaxRetries).
    "max_retries": _int_option(_timing_opts.get("max_retries"), 2, 0, 10),
    # Seconds between attempts (RetryTime).
    "retry_delay": _int_option(_timing_opts.get("retry_delay"), 60, 10, 3600),
    # Seconds of silence after answer before the message plays.
    "pre_message_delay": _int_option(_timing_opts.get("pre_message_delay"), 1, 0, 10),
}

# --- max_concurrent_calls --------------------------------------------------
# Hard cap on outbound calls in progress at once, across single calls and all
# broadcasts. Extra calls wait in a queue until a slot frees up.
MAX_CONCURRENT_CALLS = _int_option(OPTIONS.get("max_concurrent_calls"), 5, 1, 20)

# --- TTS -------------------------------------------------------------------
TTS_ENGINE = str(OPTIONS.get("tts_engine") or "google_translate").lower()
if TTS_ENGINE not in ("google_translate", "piper", "home_assistant"):
    TTS_ENGINE = "google_translate"
TTS_ENTITY = str(OPTIONS.get("tts_entity") or "").strip()
if TTS_ENGINE == "piper" and not TTS_ENTITY:
    TTS_ENTITY = "tts.piper"
# Generated TTS audio older than this many days is deleted (0 = keep forever).
TTS_CACHE_DAYS = _int_option(OPTIONS.get("tts_cache_days"), 7, 0, 365)

# --- recordings_path -------------------------------------------------------
# Must live in storage that survives restarts and is mapped into the add-on.
ALLOWED_RECORDING_ROOTS = ("/data", "/share", "/media")
DEFAULT_RECORDINGS_PATH = "/data/recordings"


def resolve_recordings_path(value) -> str:
    raw = str(value or DEFAULT_RECORDINGS_PATH).strip() or DEFAULT_RECORDINGS_PATH
    if ".." in raw:
        logger.warning(f"recordings_path '{raw}' may not contain '..'; using {DEFAULT_RECORDINGS_PATH}")
        return DEFAULT_RECORDINGS_PATH
    path = os.path.normpath(raw)
    if not any(path == root or path.startswith(root + "/") for root in ALLOWED_RECORDING_ROOTS):
        logger.warning(
            f"recordings_path '{path}' is not under {', '.join(ALLOWED_RECORDING_ROOTS)}; "
            f"using {DEFAULT_RECORDINGS_PATH}"
        )
        return DEFAULT_RECORDINGS_PATH
    if path in ALLOWED_RECORDING_ROOTS:
        # Never use the bare /data, /share or /media root as the recordings dir.
        return path + "/recordings"
    return path


ADDON_VERSION = "1.2.0"

# Initialize FastAPI
app = FastAPI(title="Advanced Phone System API", version=ADDON_VERSION)


# ============================================================================
# AUTHENTICATION FUNCTIONS
# ============================================================================

def is_valid_session(session_token: str) -> bool:
    """Check if a session token is valid and not expired"""
    if not session_token or session_token not in active_sessions:
        return False

    session_data = active_sessions[session_token]
    if datetime.now() > session_data["expires"]:
        # Session expired, remove it
        del active_sessions[session_token]
        return False

    return True


def create_session(remember_me: bool = False) -> tuple:
    """Create a new session token. Returns (token, duration_seconds)"""
    token = secrets.token_urlsafe(32)
    duration = REMEMBER_ME_DURATION if remember_me else SESSION_DURATION
    duration_seconds = int(duration.total_seconds())

    active_sessions[token] = {
        "expires": datetime.now() + duration,
        "duration_seconds": duration_seconds
    }

    return token, duration_seconds


def cleanup_expired_sessions():
    """Remove expired sessions"""
    now = datetime.now()
    expired = [token for token, data in active_sessions.items() if now > data["expires"]]
    for token in expired:
        del active_sessions[token]


def _check_basic_auth(header: str) -> bool:
    """Accept HTTP Basic credentials matching the web_auth username/password.

    The browser dashboard logs in with a session cookie, but machine clients
    (the Home Assistant integration) have no cookie, so they send the same
    credentials as an Authorization: Basic header instead.
    """
    if not header or not header.lower().startswith("basic "):
        return False
    try:
        import base64
        decoded = base64.b64decode(header[6:].strip()).decode("utf-8")
        username, _, password = decoded.partition(":")
    except Exception:
        return False
    username_ok = hmac.compare_digest(username, WEB_AUTH_USERNAME)
    password_ok = hmac.compare_digest(password, WEB_AUTH_PASSWORD)
    return username_ok and password_ok


def check_auth(request: Request) -> bool:
    """Check if request is authenticated (session cookie or HTTP Basic)."""
    if not WEB_AUTH_ENABLED:
        return True

    session_token = request.cookies.get("session_token")
    if is_valid_session(session_token):
        return True
    return _check_basic_auth(request.headers.get("authorization", ""))


# ============================================================================
# AUTHENTICATION ENDPOINTS
# ============================================================================

@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    """Serve the login page"""
    # If auth is disabled, redirect to main UI
    if not WEB_AUTH_ENABLED:
        return RedirectResponse(url="/", status_code=302)

    # If already logged in, redirect to main UI
    if check_auth(request):
        return RedirectResponse(url="/", status_code=302)

    return FileResponse("/app/web/login.html")


@app.post("/api/auth/login")
async def do_login(request: Request, response: Response):
    """Process login request"""
    if not WEB_AUTH_ENABLED:
        return {"status": "success", "message": "Authentication disabled"}

    try:
        body = await request.json()
        username = body.get("username", "")
        password = body.get("password", "")
        remember_me = body.get("remember_me", False)

        # Constant-time comparison to avoid leaking credentials via timing
        username_ok = hmac.compare_digest(username, WEB_AUTH_USERNAME)
        password_ok = hmac.compare_digest(password, WEB_AUTH_PASSWORD)
        if username_ok and password_ok:
            # Create session with appropriate duration
            session_token, duration_seconds = create_session(remember_me=remember_me)
            response.set_cookie(
                key="session_token",
                value=session_token,
                httponly=True,
                max_age=duration_seconds,
                samesite="strict"
            )
            duration_desc = "30 days" if remember_me else "24 hours"
            logger.info(f"User '{username}' logged in successfully (session: {duration_desc})")
            return {"status": "success"}
        else:
            logger.warning(f"Failed login attempt for user '{username}'")
            raise HTTPException(status_code=401, detail="Invalid username or password")

    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid request body")


@app.post("/api/auth/logout")
async def do_logout(request: Request, response: Response):
    """Process logout request"""
    session_token = request.cookies.get("session_token")
    if session_token and session_token in active_sessions:
        del active_sessions[session_token]

    response.delete_cookie("session_token")
    return {"status": "success"}


@app.get("/api/auth/status")
async def auth_status(request: Request):
    """Check authentication status"""
    return {
        "authenticated": check_auth(request),
        "auth_enabled": WEB_AUTH_ENABLED
    }


@app.get("/", response_class=HTMLResponse)
async def serve_web_ui(request: Request):
    """Serve the web UI"""
    # If auth is enabled and not logged in, redirect to login
    if WEB_AUTH_ENABLED and not check_auth(request):
        return RedirectResponse(url="/login", status_code=302)

    return FileResponse("/app/web/index.html")


@app.get("/api")
async def api_info():
    """API information endpoint"""
    return {
        "service": "Advanced Phone System API",
        "version": "1.1.0",
        "status": "running",
        "auth_enabled": WEB_AUTH_ENABLED
    }


# Middleware to check authentication for API endpoints
@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """Check authentication for protected endpoints"""
    path = request.url.path

    # Public endpoints that don't require authentication.
    # NOTE: do NOT put "/api" here - the matcher below also treats each entry
    # as a path prefix ("/api/..."), which would whitelist the ENTIRE API and
    # bypass authentication. The bare "/api" info endpoint is still covered by
    # the exact-match branch (path == p) below.
    public_paths = [
        "/login",
        "/api/auth/login",
        "/api/auth/status",
        "/api/auth/logout",
    ]

    # The bare "/api" info endpoint is public by exact match only.
    if path == "/api":
        return await call_next(request)

    # Static files and assets
    if path.startswith("/static") or path.endswith(".css") or path.endswith(".js"):
        return await call_next(request)

    # Check if path is public
    if any(path == p or path.startswith(p + "/") for p in public_paths):
        return await call_next(request)

    # If auth is enabled and this is an API call, check authentication
    if WEB_AUTH_ENABLED and path.startswith("/api/"):
        if not check_auth(request):
            return JSONResponse(
                status_code=401,
                content={"detail": "Not authenticated"}
            )

    # Cleanup expired sessions periodically
    if len(active_sessions) > 100:
        cleanup_expired_sessions()

    return await call_next(request)


# Configuration paths
DB_PATH = "/data/database/phone_system.db"
ASTERISK_SPOOL = "/var/spool/asterisk/outgoing"
# Staging dir for call files: must be on the same filesystem as the spool so
# the final os.rename() is atomic (Asterisk must never see a half-written file).
ASTERISK_SPOOL_TMP = "/var/spool/asterisk/tmp"
RECORDINGS_PATH = resolve_recordings_path(OPTIONS.get("recordings_path"))
# Asterisk plays files from here; the startup script symlinks it to RECORDINGS_PATH.
ASTERISK_SOUNDS = "/var/lib/asterisk/sounds/custom"
# CDR file path
CDR_FILE = "/var/log/asterisk/cdr-csv/Master.csv"


# ============================================================================
# INPUT SANITIZATION HELPERS
# ============================================================================

def sanitize_call_file_value(value) -> str:
    """Sanitize a value before interpolating it into an Asterisk call file.

    Spool call files are newline-delimited "Key: value" records. A CR/LF (or
    any other control character) embedded in user-supplied input (caller ID,
    phone number, audio filename) would let an attacker inject extra directives
    such as 'Application: System' / 'Data: <cmd>', which Asterisk would then
    execute. Strip all control characters so every value stays on one line.
    """
    if value is None:
        return ""
    return re.sub(r'[\x00-\x1f\x7f]', '', str(value))


def safe_recording_path(filename: str) -> str:
    """Resolve a user-supplied recording name to a path inside ASTERISK_SOUNDS.

    Blocks path traversal (e.g. '../../data/database/phone_system.db') by
    rejecting any directory component and verifying the resolved real path
    stays within the recordings directory. Raises HTTPException(400) otherwise.
    """
    if not filename or filename in ('.', '..'):
        raise HTTPException(status_code=400, detail="Invalid filename")
    if '/' in filename or '\\' in filename or '..' in filename or '\x00' in filename:
        raise HTTPException(status_code=400, detail="Invalid filename")
    if os.path.basename(filename) != filename:
        raise HTTPException(status_code=400, detail="Invalid filename")
    sounds_root = os.path.realpath(ASTERISK_SOUNDS)
    resolved = os.path.realpath(os.path.join(sounds_root, filename))
    if resolved != sounds_root and not resolved.startswith(sounds_root + os.sep):
        raise HTTPException(status_code=400, detail="Invalid filename")
    return resolved


# Home Assistant API
HA_URL = os.getenv("SUPERVISOR_TOKEN") and "http://supervisor/core/api" or "http://homeassistant:8123/api"
HA_TOKEN = os.getenv("SUPERVISOR_TOKEN", "")

# ============================================================================
# DATABASE SETUP
# ============================================================================

# Database connection helper with timeout
def get_db_connection():
    """Get database connection with timeout and WAL mode"""
    conn = sqlite3.connect(DB_PATH, timeout=10.0)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn

def init_database():
    """Initialize SQLite database"""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

    # A brand-new database is created with local-time defaults from the start,
    # so it never needs the one-time UTC -> local conversion in migrate_database_v7.
    is_new_database = not os.path.exists(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    # Call history table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS call_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            call_id TEXT UNIQUE NOT NULL,
            phone_number TEXT NOT NULL,
            direction TEXT NOT NULL,
            status TEXT NOT NULL,
            audio_file TEXT,
            caller_id TEXT,
            started_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            ended_at TIMESTAMP,
            duration INTEGER,
            group_name TEXT,
            broadcast_id TEXT
        )
    ''')
    
    # Broadcasts table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS broadcasts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            broadcast_id TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            status TEXT NOT NULL,
            total_numbers INTEGER NOT NULL,
            completed INTEGER DEFAULT 0,
            failed INTEGER DEFAULT 0,
            in_progress INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            completed_at TIMESTAMP,
            caller_id TEXT,
            audio_file TEXT
        )
    ''')

    # Broadcast callbacks table - tracks caller IDs that should trigger playback
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS broadcast_callbacks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            caller_id TEXT NOT NULL,
            audio_file TEXT NOT NULL,
            broadcast_id TEXT NOT NULL,
            broadcast_name TEXT,
            created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            expires_at TIMESTAMP,
            enabled INTEGER DEFAULT 1
        )
    ''')

    # System settings table (key-value store)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT (datetime('now','localtime'))
        )
    ''')

    # Insert default admin PIN if not exists
    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value) VALUES ('admin_pin', '1234')
    ''')

    # DIDs (Direct Inward Dialing numbers) table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS dids (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone_number TEXT UNIQUE NOT NULL,
            name TEXT,
            description TEXT,
            is_default INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT (datetime('now','localtime'))
        )
    ''')

    # Contact groups table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS contact_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            caller_id TEXT,
            created_at TIMESTAMP DEFAULT (datetime('now','localtime'))
        )
    ''')
    
    # Group members table WITH contact_name column
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS group_members (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL,
            phone_number TEXT NOT NULL,
            contact_name TEXT,
            FOREIGN KEY (group_id) REFERENCES contact_groups(id) ON DELETE CASCADE
        )
    ''')
    
    # Call Detail Records table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS call_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            uniqueid TEXT UNIQUE,
            caller_id TEXT,
            source_number TEXT,
            destination_number TEXT,
            context TEXT,
            channel TEXT,
            destination_channel TEXT,
            extension TEXT,
            call_type TEXT,
            direction TEXT,
            start_time TEXT,
            answer_time TEXT,
            end_time TEXT,
            duration INTEGER,
            billsec INTEGER,
            disposition TEXT,
            broadcast_id TEXT,
            recording_id TEXT,
            created_at TEXT DEFAULT (datetime('now','localtime'))
        )
    ''')

    # Scheduled calls table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS scheduled_calls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            phone_number TEXT,
            group_name TEXT,
            message TEXT,
            tts_text TEXT,
            recording_file TEXT,
            caller_id TEXT,
            scheduled_time TEXT NOT NULL,
            repeat_type TEXT DEFAULT 'none',
            repeat_days TEXT,
            enabled INTEGER DEFAULT 1,
            last_run TEXT,
            next_run TEXT,
            status TEXT DEFAULT 'pending',
            created_at TEXT DEFAULT (datetime('now','localtime')),
            is_broadcast INTEGER DEFAULT 0,
            concurrent_calls INTEGER DEFAULT 5,
            pre_message_delay INTEGER DEFAULT 1,
            max_ring_time INTEGER DEFAULT 45
        )
    ''')

    if is_new_database:
        cursor.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('timestamps_localtime', '1')"
        )

    conn.commit()
    conn.close()
    logger.info("✓ Database initialized")

# CDR monitoring functions
async def monitor_cdr():
    """Monitor Asterisk CDR file and import new call records"""
    last_position = 0
    first_run = True
    
    while True:
        try:
            if os.path.exists(CDR_FILE):
                # Detect rotation/truncation: if the file is now smaller than
                # where we last read, it was rotated - start over from the top
                # instead of seeking past EOF (which would silently stop imports).
                file_size = os.path.getsize(CDR_FILE)
                if file_size < last_position:
                    logger.warning(
                        f"CDR file shrank ({file_size} < {last_position}); "
                        "resetting to start (log rotation?)"
                    )
                    last_position = 0

                with open(CDR_FILE, 'r') as f:
                    if first_run:
                        f.seek(0)
                        first_run = False
                    else:
                        f.seek(last_position)

                    reader = csv.reader(f)
                    for row in reader:
                        if len(row) >= 17:
                            await process_cdr_record(row)
                    
                    last_position = f.tell()
            
            await asyncio.sleep(2)
            
        except Exception as e:
            logger.error(f"CDR monitoring error: {e}")
            await asyncio.sleep(5)


async def cleanup_stale_active_calls():
    """Safety net: end calls stuck in an active state.

    Call outcomes normally come from Asterisk's CDR records. If one is ever
    missed (log rotation, module misconfig, an unmatched row) a call would show
    as active forever. This periodic sweep bounds that failure mode using each
    call's own timing, so a call that is legitimately waiting to retry is never
    cut short:
      - an unanswered call (initiated/ringing/retrying) is ended as no_answer
        once it has run longer than all its attempts could take
        ((max_ring_time + retry_delay) x (max_retries + 1)) plus a grace period
        and Asterisk no longer holds its call file
      - an answered call older than MAX_CALL_DURATION is ended as answered
    """
    GRACE_SECONDS = 120
    MAX_CALL_DURATION_SECONDS = 4 * 60 * 60  # 4 hours

    while True:
        try:
            conn = get_db()
            rows = conn.execute('''
                SELECT call_id, status, started_at, max_ring_time, max_retries, retry_delay
                FROM call_history
                WHERE status IN ('initiated', 'ringing', 'retrying', 'answered')
            ''').fetchall()
            conn.close()

            now = datetime.now()
            ended = 0
            for row in rows:
                started = _parse_db_time(row["started_at"])
                if started is None:
                    continue
                elapsed = (now - started).total_seconds()
                if row["status"] == "answered":
                    if elapsed > MAX_CALL_DURATION_SECONDS:
                        ended += finalize_call(row["call_id"], "answered", error="stale: no CDR received")
                    continue
                budget = call_time_budget(
                    row["max_ring_time"] or CALL_TIMING["max_ring_time"],
                    row["max_retries"] if row["max_retries"] is not None else CALL_TIMING["max_retries"],
                    row["retry_delay"] or CALL_TIMING["retry_delay"],
                ) + GRACE_SECONDS
                if elapsed <= budget:
                    continue
                # Asterisk still owns the call file -> it is still working on
                # it; only force-end it if it is wildly overdue.
                if call_file_pending(row["call_id"]) and elapsed <= budget * 3:
                    continue
                ended += finalize_call(row["call_id"], "no_answer",
                                       error="timed out waiting for the call result")

            if ended:
                logger.info(f"🧹 Stale-call sweep: ended {ended} call(s) with no call record")
        except Exception as e:
            logger.error(f"Stale-call cleanup error: {e}")

        await asyncio.sleep(30)


def cancel_orphaned_queued_calls():
    """Calls still 'queued' at startup were waiting in memory when the add-on
    stopped; they were never dialled, so close them out as cancelled."""
    conn = get_db_connection()
    try:
        ids = [r[0] for r in conn.execute(
            "SELECT call_id FROM call_history WHERE status = 'queued'"
        ).fetchall()]
    finally:
        conn.close()
    for call_id in ids:
        finalize_call(call_id, "cancelled", error="add-on restarted before the call was dialled")
    if ids:
        logger.warning(f"Cancelled {len(ids)} queued call(s) left over from before the restart")


async def process_cdr_record(row):
    """Process a single CDR record"""
    try:
        # Skip if not enough columns
        if len(row) < 17:
            return
        
        # Parse CDR with CORRECT column positions (18 total columns)
        # 0: accountcode (empty)
        # 1: src (source number)
        # 2: dst (destination - usually 's' for outbound)
        # 3: dcontext (destination context)
        # 4: clid (caller ID with format)
        # 5: channel
        # 6: dstchannel (destination channel)
        # 7: lastapp
        # 8: lastdata
        # 9: start (call start time)
        # 10: answer (answer time)
        # 11: end (end time)
        # 12: duration (total duration in seconds)
        # 13: billsec (billable seconds - talk time)
        # 14: disposition (ANSWERED/NO ANSWER/BUSY/FAILED)
        # 15: amaflags
        # 16: uniqueid
        # 17: userfield (optional)
        
        source = row[1]
        dest = row[2]
        context = row[3]
        clid = row[4]
        channel = row[5]
        dst_channel = row[6]
        lastapp = row[7]
        lastdata = row[8]
        start = row[9]
        answer = row[10]
        end = row[11]
        duration = row[12]
        billsec = row[13]
        disposition = row[14]
        uniqueid = row[16]
        userfield = row[17] if len(row) > 17 else ""

        # Skip if uniqueid is empty
        if not uniqueid or uniqueid == '':
            return

        # Extract caller_id from clid field
        caller_id = ""
        if "<" in clid and ">" in clid:
            caller_id = clid.split("<")[1].split(">")[0]

        # Parse userfield for enhanced call info (format: TYPE|caller|destination|context_info)
        # This gives us accurate from/to data that may not be in standard CDR fields
        userfield_type = ""
        userfield_caller = ""
        userfield_dest = ""
        userfield_context = ""
        amd_result = ""  # Answering Machine Detection result: HUMAN, MACHINE, NOTSURE, HANGUP
        if userfield and "|" in userfield:
            parts = userfield.split("|")
            if len(parts) >= 4:
                userfield_type = parts[0]
                userfield_caller = parts[1]
                userfield_dest = parts[2]
                userfield_context = parts[3]
                if len(parts) >= 5:
                    amd_result = parts[4]
                logger.info(f"📋 Parsed userfield: type={userfield_type}, caller={userfield_caller}, dest={userfield_dest}, ctx={userfield_context}, amd={amd_result}")

        # Calls placed by this add-on carry their call_id as the CDR accountcode
        # (Account: line in the call file) - an exact match, even when many
        # calls to the same number run at once.
        accountcode = (row[0] or "").strip()
        matched_call = get_call_row(accountcode) if accountcode else None

        # Determine call type and direction
        call_type = "unknown"
        direction = "unknown"
        extension = None

        # First, check userfield_type - this gives us the TRUE call direction
        # even if the call ended in a different context (e.g., inbound call that went through IVR)
        if userfield_type == "INBOUND":
            call_type = "inbound"
            direction = "inbound"
            if userfield_caller:
                source = userfield_caller
                caller_id = userfield_caller
            if userfield_dest:
                dest = userfield_dest  # The DID that was called
            extension = userfield_context  # e.g., "callback"
            logger.info(f"📞 Inbound call (from userfield): {source} → DID:{dest}")
        elif userfield_type == "OUTBOUND":
            call_type = "outbound"
            direction = "outbound"
            if userfield_caller:
                caller_id = userfield_caller
                source = "System"
            if userfield_dest:
                dest = userfield_dest
            extension = userfield_context  # e.g., "broadcast"
            logger.info(f"📤 Outbound call (from userfield): {caller_id} → {dest}")

        # If no userfield, determine based on context
        elif context == "outbound-playback":
            call_type = "outbound"
            direction = "outbound"
            logger.info(f"🔍 Processing outbound-playback: channel={channel}")

            # First try userfield for accurate data
            if userfield_type == "OUTBOUND":
                if userfield_caller:
                    caller_id = userfield_caller
                    source = "System"
                if userfield_dest:
                    dest = userfield_dest
                extension = userfield_context  # e.g., "broadcast"
                logger.info(f"📤 Outbound call (from userfield): {caller_id} → {dest}")
            # Fallback: Extract actual destination from channel: SIP/trunk_main/18455021412
            elif "trunk_main/" in channel:
                logger.info(f"✅ Found trunk_main in channel!")
                try:
                    # Get the phone number after trunk_main/
                    actual_dest = channel.split("trunk_main/")[1].split("-")[0]
                    dest = actual_dest  # The number we called (18455021412)
                    source = caller_id if caller_id else "System"  # Who made the call
                    logger.info(f"🔍 Extracted from channel: dest={dest}, source={source}, caller_id={caller_id}")
                except Exception as e:
                    logger.error(f"Failed to parse channel: {channel}, error: {e}")
            elif source and source != "s":
                # Fallback to old method if channel doesn't have trunk_main
                actual_dest = source
                source = "System"
                dest = actual_dest
        elif context == "internal":
            # Check if destination is an internal extension (3 digits starting with 1)
            # Check if destination is an internal extension (3 digits starting with 1)
            if dest.startswith("1") and len(dest) == 3:
                call_type = "internal"
                direction = "internal"
            elif dest == "999":
                call_type = "recording_system"
                direction = "internal"
            # If destination is an external number (10+ digits), it's an outbound call
            elif len(dest) >= 10:
                call_type = "outbound"
                direction = "outbound"
            else:
                call_type = "outbound"
                direction = "outbound"
        elif context == "inbound":
            # Fallback if userfield wasn't set
            call_type = "inbound"
            direction = "inbound"
        elif context == "broadcast":
            call_type = "broadcast"
            direction = "outbound"
        
        # Parse extension from dst_channel
        if "SIP/" in dst_channel:
            try:
                extension = dst_channel.split("/")[1].split("-")[0]
            except (IndexError, AttributeError):
                pass

        # Parse extension from channel if not found
        if not extension and "SIP/" in channel:
            try:
                extension = channel.split("/")[1].split("-")[0]
                # Check if it looks like an extension (3 digits starting with 1)
                if not (extension.startswith("1") and len(extension) == 3):
                    if extension == "trunk_main":
                        extension = None  # This is the trunk, not an extension
            except (IndexError, AttributeError):
                pass

        # Convert to integers
        try:
            duration_int = int(float(duration))
            billsec_int = int(float(billsec))
        except (ValueError, TypeError):
            duration_int = 0
            billsec_int = 0

        # ✅ FIX: Get correct phone number from call_history if this is an outbound call
        if matched_call is not None:
            dest = matched_call["phone_number"]
            caller_id = matched_call["caller_id"] or caller_id
            source = "System"
            if matched_call["direction"] == "internal":
                call_type = direction = "internal"
            else:
                call_type = direction = "outbound"
            extension = "broadcast" if matched_call["broadcast_id"] else (extension or "call")
        elif context == "outbound-playback":
            # Legacy call files (no Account code): guess from recent calls
            try:
                conn_temp = sqlite3.connect(DB_PATH)
                c_temp = conn_temp.cursor()
        
                # First, let's see what's actually in the table
                c_temp.execute('''
                    SELECT call_id, phone_number, caller_id, status, started_at 
                    FROM call_history 
                    WHERE started_at >= datetime('now', 'localtime', '-120 seconds')
                    ORDER BY started_at DESC
                ''')
                all_recent = c_temp.fetchall()
                logger.info(f"🔍 Recent calls in call_history: {len(all_recent)} found")
                for call in all_recent:
                    logger.info(f"   - {call[0][:8]}... → {call[1]} (status: {call[3]}, time: {call[4]})")
        
                # Now try to get the most recent one
                c_temp.execute('''
                    SELECT phone_number, caller_id 
                    FROM call_history 
                    ORDER BY started_at DESC
                    LIMIT 1
                ''')
                history_row = c_temp.fetchone()
                conn_temp.close()
        
                if history_row:
                    dest = history_row[0]  # Correct phone number
                    caller_id = history_row[1] if history_row[1] else caller_id  # Correct caller ID
                    source = "System"
                    logger.info(f"✅ Retrieved correct data from call_history: dest={dest}, caller_id={caller_id}")
                else:
                    logger.warning(f"⚠️ No calls found in call_history at all!")
            except Exception as e:
                logger.error(f"Error looking up call in call_history: {e}")
                import traceback
                logger.error(traceback.format_exc())

        # Insert into database
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()

        c.execute('''
            INSERT OR IGNORE INTO call_records
            (uniqueid, caller_id, source_number, destination_number, context,
             channel, destination_channel, extension, call_type, direction,
             start_time, answer_time, end_time, duration, billsec, disposition,
             broadcast_id, recording_id, amd_status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (uniqueid, caller_id, source, dest, context, channel, dst_channel,
              extension, call_type, direction, start, answer, end,
              duration_int, billsec_int, disposition,
              matched_call["broadcast_id"] if matched_call is not None else None,
              None, amd_result or None))

        # rowcount 0 = this CDR was already imported (the whole CSV is re-read
        # at startup); never apply the same attempt twice.
        is_new_record = c.rowcount > 0
        conn.commit()
        conn.close()
        if not is_new_record:
            return

        # Log AMD result if available
        amd_info = f", AMD: {amd_result}" if amd_result else ""
        logger.info(f"📞 Recorded call: {source} → {dest} ({call_type}) - Duration: {duration_int}s, Talk: {billsec_int}s, Status: {disposition}{amd_info}")

        # Update call_history status for ALL outbound calls (not just outbound-playback).
        # This catches calls regardless of their context, as long as they went
        # through the trunk. Call-file originated calls often have dst='s' and the
        # trunk in dstchannel rather than channel, so check BOTH channels and the
        # userfield direction marker set by the dialplan.
        is_outbound_trunk_call = "trunk_main" in channel or "trunk_main" in dst_channel
        is_outbound_userfield = userfield_type == "OUTBOUND"
        is_outbound_context = context in ("outbound-playback", "default", "internal", "from-asterisk")
        is_outbound_number = dest and len(dest) >= 10 and dest.isdigit()

        if matched_call is not None:
            # Only real AMD verdicts; "DISABLED"/"N/A" mean AMD did not run.
            amd_verdict = amd_result if amd_result in ("HUMAN", "MACHINE", "NOTSURE", "HANGUP") else None
            _spawn(handle_call_attempt(accountcode, disposition, duration_int,
                                       billsec_int, amd_verdict))
        elif is_outbound_trunk_call or is_outbound_userfield or (is_outbound_context and is_outbound_number):
            logger.info(f"🔄 Updating call_history for outbound call to {dest}")
            update_call_history_from_cdr(dest, duration_int, billsec_int, disposition)

    except Exception as e:
        logger.error(f"Error processing CDR: {e}")
        logger.error(f"Row data: {row}")


def normalize_phone_number(phone: str) -> str:
    """Normalize phone number by removing non-digits and keeping last 10 digits"""
    if not phone:
        return ""
    digits = ''.join(c for c in phone if c.isdigit())
    # Return last 10 digits (or all if less than 10)
    return digits[-10:] if len(digits) >= 10 else digits


def update_call_history_from_cdr(phone_number: str, duration: int, billsec: int, disposition: str):
    """Update call_history status when a call completes based on CDR data"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # Normalize the phone number for matching
        normalized_phone = normalize_phone_number(phone_number)
        logger.info(f"🔍 Looking for call to update: original={phone_number}, normalized={normalized_phone}")

        # Determine voicemail status based on billable seconds
        if billsec >= 3:
            # Human answered and stayed on call
            is_voicemail = 0
            status = "completed"
        elif billsec > 0 and billsec < 3:
            # Quick hangup - likely declined
            is_voicemail = 2
            status = "completed"
        elif billsec == 0 and duration > 0:
            # No talk time but call connected - voicemail
            is_voicemail = 1
            status = "voicemail"
        else:
            # No answer
            is_voicemail = None
            status = "no_answer" if disposition == "NO ANSWER" else "failed"

        # First, find pending calls to see what we're working with
        cursor.execute('''
            SELECT id, phone_number, status, started_at FROM call_history
            WHERE status IN ('initiated', 'ringing', 'answered', 'hangup')
            ORDER BY started_at DESC
            LIMIT 10
        ''')
        pending_calls = cursor.fetchall()
        logger.info(f"🔍 Found {len(pending_calls)} pending calls in call_history")
        for call in pending_calls:
            logger.debug(f"   - ID: {call[0]}, Phone: {call[1]}, Status: {call[2]}, Started: {call[3]}")

        # Find and update the most recent matching call in call_history
        # Match by normalized phone number (last 10 digits)
        # Use subquery since SQLite doesn't support ORDER BY/LIMIT in UPDATE
        cursor.execute('''
            UPDATE call_history
            SET status = ?,
                is_voicemail = ?,
                duration = ?,
                ended_at = datetime('now','localtime')
            WHERE id = (
                SELECT id FROM call_history
                WHERE (
                    phone_number LIKE ?
                    OR phone_number LIKE ?
                    OR phone_number = ?
                    OR SUBSTR(REPLACE(REPLACE(REPLACE(phone_number, '-', ''), ' ', ''), '(', ''), -10) = ?
                )
                AND status IN ('initiated', 'ringing', 'answered', 'hangup')
                ORDER BY started_at DESC
                LIMIT 1
            )
        ''', (status, is_voicemail, duration,
              f'%{normalized_phone}', f'%{normalized_phone}%', phone_number, normalized_phone))

        rows_updated = cursor.rowcount
        conn.commit()
        conn.close()

        if rows_updated > 0:
            logger.info(f"✅ Updated call_history for {phone_number}: status={status}, is_voicemail={is_voicemail}, duration={duration}s")
        else:
            logger.warning(f"⚠️ No pending call found in call_history for {phone_number} (normalized: {normalized_phone})")

        return rows_updated > 0

    except Exception as e:
        logger.error(f"Failed to update call_history: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return False


def migrate_database():
    """Migrate database to add contact names"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    # Check if group_members table exists
    cursor.execute('''
        SELECT name FROM sqlite_master 
        WHERE type='table' AND name='group_members'
    ''')
    
    if cursor.fetchone() is None:
        # Table doesn't exist yet, skip migration
        conn.close()
        return
    
    # Check if contact_name column exists
    cursor.execute("PRAGMA table_info(group_members)")
    columns = [column[1] for column in cursor.fetchall()]
    
    if 'contact_name' not in columns:
        logger.info("Migrating database: adding contact_name column")
        cursor.execute('''
            ALTER TABLE group_members 
            ADD COLUMN contact_name TEXT
        ''')
        conn.commit()
        logger.info("✓ Database migration completed")
    
    conn.close()

@app.on_event("startup")
async def startup_event():
    """Initialize on startup"""
    init_database()
    logger.info("✓ Database initialized")

    migrate_database()
    logger.info("✓ Database migrated")

    migrate_database_v2()
    logger.info("✓ Database migrated v2")

    migrate_database_v3()
    logger.info("✓ Database migrated v3")

    migrate_database_v4()
    logger.info("✓ Database migrated v4")

    migrate_database_v5()
    logger.info("✓ Database migrated v5")

    migrate_database_v6()
    logger.info("✓ Database migrated v6")

    migrate_database_v7()
    logger.info("✓ Database migrated v7")

    cancel_orphaned_queued_calls()
    sync_config_contact_groups()

    asyncio.create_task(monitor_cdr())
    logger.info("✓ CDR monitoring task started")

    _spawn(tts_cache_cleanup_loop())
    logger.info(f"✓ TTS cache cleanup task started (keep {TTS_CACHE_DAYS or 'forever'} days)")

    asyncio.create_task(cleanup_stale_active_calls())
    logger.info("✓ Stale-call cleanup task started")

    asyncio.create_task(run_scheduler())
    logger.info("✓ Call scheduler task started")

    os.makedirs(RECORDINGS_PATH, exist_ok=True)
    os.makedirs(ASTERISK_SOUNDS, exist_ok=True)
    logger.info(
        f"✓ API Service started (v{ADDON_VERSION}, log level {LOG_LEVEL_NAME}, "
        f"max {MAX_CONCURRENT_CALLS} concurrent calls, TTS {TTS_ENGINE}"
        f"{' via ' + TTS_ENTITY if TTS_ENGINE != 'google_translate' else ''}, "
        f"recordings in {RECORDINGS_PATH}, timing {CALL_TIMING})"
    )


def sync_config_contact_groups():
    """Create/extend contact groups from the add-on's `contact_groups` option.

    Additive only: missing groups are created, missing numbers are added and a
    configured caller_id is applied. Nothing is ever removed, so groups and
    contacts managed in the dashboard are safe. Groups with no numbers are
    skipped (the option ships with an empty example "Family" group).
    """
    groups = OPTIONS.get("contact_groups") or []
    if not isinstance(groups, list):
        return
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        for group in groups:
            if not isinstance(group, dict):
                continue
            name = str(group.get("name") or "").strip()
            numbers = [str(n).strip() for n in (group.get("numbers") or []) if str(n).strip()]
            caller_id = str(group.get("caller_id") or "").strip() or None
            if not name or not numbers:
                continue
            cursor.execute("SELECT id FROM contact_groups WHERE name = ?", (name,))
            existing = cursor.fetchone()
            if existing:
                group_id = existing[0]
                if caller_id:
                    cursor.execute("UPDATE contact_groups SET caller_id = ? WHERE id = ?", (caller_id, group_id))
            else:
                cursor.execute(
                    "INSERT INTO contact_groups (name, caller_id, created_at) VALUES (?, ?, ?)",
                    (name, caller_id, local_now_str()),
                )
                group_id = cursor.lastrowid
            cursor.execute("SELECT phone_number FROM group_members WHERE group_id = ?", (group_id,))
            have = {normalize_phone_number(r[0]) for r in cursor.fetchall()}
            added = 0
            for number in numbers:
                if normalize_phone_number(number) in have:
                    continue
                cursor.execute(
                    "INSERT INTO group_members (group_id, phone_number, contact_name) VALUES (?, ?, ?)",
                    (group_id, number, number),
                )
                have.add(normalize_phone_number(number))
                added += 1
            logger.info(f"✓ Contact group '{name}' synced from add-on config ({added} number(s) added)")
        conn.commit()
    except Exception as e:
        logger.error(f"Could not sync contact_groups from add-on config: {e}")
    finally:
        conn.close()

def migrate_database_v2():
    """Add is_voicemail column to call_history"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    # Check if is_voicemail column exists
    cursor.execute("PRAGMA table_info(call_history)")
    columns = [column[1] for column in cursor.fetchall()]

    if 'is_voicemail' not in columns:
        logger.info("Migrating database: adding is_voicemail column")
        cursor.execute('''
            ALTER TABLE call_history
            ADD COLUMN is_voicemail INTEGER DEFAULT NULL
        ''')
        conn.commit()
        logger.info("✓ Database migration v2 completed")

    conn.close()


def migrate_database_v3():
    """Add broadcast-related columns to scheduled_calls"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    # Check if is_broadcast column exists
    cursor.execute("PRAGMA table_info(scheduled_calls)")
    columns = [column[1] for column in cursor.fetchall()]

    if 'is_broadcast' not in columns:
        logger.info("Migrating database: adding broadcast columns to scheduled_calls")
        cursor.execute('ALTER TABLE scheduled_calls ADD COLUMN is_broadcast INTEGER DEFAULT 0')
        cursor.execute('ALTER TABLE scheduled_calls ADD COLUMN concurrent_calls INTEGER DEFAULT 5')
        cursor.execute('ALTER TABLE scheduled_calls ADD COLUMN pre_message_delay INTEGER DEFAULT 1')
        cursor.execute('ALTER TABLE scheduled_calls ADD COLUMN max_ring_time INTEGER DEFAULT 45')
        conn.commit()
        logger.info("✓ Database migration v3 completed")

    conn.close()


def migrate_database_v4():
    """Add callback-related columns to broadcasts table"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    # Check if caller_id column exists in broadcasts
    cursor.execute("PRAGMA table_info(broadcasts)")
    columns = [column[1] for column in cursor.fetchall()]

    if 'caller_id' not in columns:
        logger.info("Migrating database: adding callback columns to broadcasts")
        cursor.execute('ALTER TABLE broadcasts ADD COLUMN caller_id TEXT')
        cursor.execute('ALTER TABLE broadcasts ADD COLUMN audio_file TEXT')
        conn.commit()
        logger.info("✓ Database migration v4 completed")

    conn.close()


def migrate_database_v5():
    """Ensure broadcast_callbacks table exists for existing databases"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    # Check if broadcast_callbacks table exists
    cursor.execute('''
        SELECT name FROM sqlite_master
        WHERE type='table' AND name='broadcast_callbacks'
    ''')

    if cursor.fetchone() is None:
        logger.info("Migrating database: creating broadcast_callbacks table")
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS broadcast_callbacks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                caller_id TEXT NOT NULL,
                audio_file TEXT NOT NULL,
                broadcast_id TEXT NOT NULL,
                broadcast_name TEXT,
                created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
                expires_at TIMESTAMP,
                enabled INTEGER DEFAULT 1
            )
        ''')
        conn.commit()
        logger.info("✓ Database migration v5 completed - broadcast_callbacks table created")

    conn.close()


def migrate_database_v6():
    """Add amd_status column to call_records for Answering Machine Detection results"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    # Check if amd_status column exists
    cursor.execute('PRAGMA table_info(call_records)')
    columns = [col[1] for col in cursor.fetchall()]

    if 'amd_status' not in columns:
        logger.info("Migrating database: adding amd_status column to call_records")
        cursor.execute('ALTER TABLE call_records ADD COLUMN amd_status TEXT')
        conn.commit()
        logger.info("✓ Database migration v6 completed - amd_status column added")

    conn.close()


# Columns added to call_history in v7 for per-call timing, retries, AMD and events.
CALL_HISTORY_V7_COLUMNS = {
    "result": "TEXT",            # answered / voicemail / no_answer / busy / failed / cancelled
    "amd_status": "TEXT",        # HUMAN / MACHINE / NOTSURE / HANGUP (when AMD ran)
    "attempts": "INTEGER DEFAULT 0",
    "max_retries": "INTEGER",
    "max_ring_time": "INTEGER",
    "retry_delay": "INTEGER",
    "pre_message_delay": "INTEGER",
    "amd_enabled": "INTEGER",
    "leave_voicemail": "INTEGER",
    "tag": "TEXT",               # free-text label from the caller, echoed in events
    "error": "TEXT",
}

# Timestamp columns that used to default to SQLite's CURRENT_TIMESTAMP (UTC).
LOCALTIME_DEFAULT_COLUMNS = [
    ("call_history", "started_at"),
    ("broadcasts", "created_at"),
    ("broadcast_callbacks", "created_at"),
    ("settings", "updated_at"),
    ("dids", "created_at"),
    ("contact_groups", "created_at"),
    ("call_records", "created_at"),
    ("scheduled_calls", "created_at"),
]

# Every column that may hold a UTC timestamp written by versions before 1.2.0.
LEGACY_UTC_COLUMNS = LOCALTIME_DEFAULT_COLUMNS + [
    ("call_history", "ended_at"),
    ("broadcasts", "completed_at"),
]


def migrate_database_v7():
    """v1.2.0: per-call tracking columns + store every timestamp in local time.

    Before 1.2.0 some timestamps were written in UTC (SQLite CURRENT_TIMESTAMP)
    while others (CDR records, schedules, callbacks) used the add-on's local
    timezone, so times on the dashboard and in the scheduler did not line up.
    From 1.2.0 everything is stored in the configured local timezone:
      * new databases get local-time column defaults (see init_database)
      * existing databases keep their old UTC defaults (SQLite cannot alter a
        column default), so an AFTER INSERT trigger converts any value that
        equals the current UTC time - i.e. one that came from the old
        default - to local time. Explicit local values never match, and when
        the timezone is UTC the conversion is a no-op.
      * existing rows are converted from UTC to local time exactly once.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("PRAGMA table_info(call_history)")
        existing = {col[1] for col in cursor.fetchall()}
        for column, ddl in CALL_HISTORY_V7_COLUMNS.items():
            if column not in existing:
                cursor.execute(f"ALTER TABLE call_history ADD COLUMN {column} {ddl}")

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_call_history_status ON call_history(status)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_call_history_broadcast ON call_history(broadcast_id)")

        cursor.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        tables = {row[0] for row in cursor.fetchall()}

        for table, column in LOCALTIME_DEFAULT_COLUMNS:
            if table not in tables:
                continue
            cursor.execute(f'''
                CREATE TRIGGER IF NOT EXISTS trg_localtime_{table}_{column}
                AFTER INSERT ON {table}
                WHEN NEW.{column} = datetime('now')
                BEGIN
                    UPDATE {table} SET {column} = datetime(NEW.{column}, 'localtime')
                    WHERE rowid = NEW.rowid;
                END
            ''')

        cursor.execute("SELECT value FROM settings WHERE key = 'timestamps_localtime'")
        if cursor.fetchone() is None:
            logger.info("Migrating database: converting stored UTC timestamps to local time")
            for table, column in LEGACY_UTC_COLUMNS:
                if table not in tables:
                    continue
                cursor.execute(f"PRAGMA table_info({table})")
                if column not in {col[1] for col in cursor.fetchall()}:
                    continue
                cursor.execute(
                    f"UPDATE {table} SET {column} = datetime({column}, 'localtime') "
                    f"WHERE {column} IS NOT NULL AND datetime({column}) IS NOT NULL"
                )
            cursor.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('timestamps_localtime', '1')"
            )
        conn.commit()
        logger.info("✓ Database migration v7 completed")
    finally:
        conn.close()


async def run_scheduler():
    """Background task to execute scheduled calls.

    scheduled_time is a naive "YYYY-MM-DDTHH:MM" string in the add-on's
    timezone (the `timezone` option, or Home Assistant's timezone when empty);
    datetime.now() uses the same timezone, so the comparison lines up.
    """
    import json as json_lib

    while True:
        try:
            conn = get_db_connection()
            cursor = conn.cursor()

            # Get all enabled scheduled calls that are due
            now = datetime.now().strftime("%Y-%m-%dT%H:%M")
            cursor.execute('''
                SELECT id, name, phone_number, group_name, message, tts_text,
                       recording_file, caller_id, scheduled_time, repeat_type, repeat_days,
                       is_broadcast, concurrent_calls, pre_message_delay, max_ring_time
                FROM scheduled_calls
                WHERE enabled = 1
                  AND status = 'pending'
                  AND scheduled_time <= ?
            ''', (now,))

            due_calls = cursor.fetchall()
            conn.close()

            for call in due_calls:
                (call_id, name, phone_number, group_name, message, tts_text, recording_file,
                 caller_id, scheduled_time, repeat_type, repeat_days, is_broadcast,
                 concurrent_calls, pre_message_delay, max_ring_time) = call

                is_broadcast = is_broadcast or 0

                logger.info(f"⏰ Executing scheduled {'broadcast' if is_broadcast or group_name else 'call'}: {name}")

                # Called in-process (not over HTTP) so scheduled calls also work
                # when web_auth is enabled. Timing values stored with the
                # schedule win; NULLs fall back to the call_timing options.
                is_broadcast_call = is_broadcast or group_name
                try:
                    if is_broadcast_call:
                        phones = None
                        if not group_name and phone_number:
                            try:
                                parsed = json_lib.loads(phone_number)
                                phones = parsed if isinstance(parsed, list) else [phone_number]
                            except (json_lib.JSONDecodeError, TypeError):
                                phones = [phone_number]
                        result = await start_broadcast(BroadcastRequest(
                            name=f"Scheduled: {name}",
                            phone_numbers=phones,
                            group_name=group_name or None,
                            tts_text=tts_text or None,
                            recording_file=None if tts_text else (recording_file or message or None),
                            caller_id=caller_id,
                            concurrent_calls=concurrent_calls,
                            pre_message_delay=pre_message_delay,
                            max_ring_time=max_ring_time,
                            tag=f"schedule:{call_id}",
                        ))
                    else:
                        result = await start_call(
                            phone_number=phone_number,
                            tts_text=tts_text or None,
                            recording_file=None if tts_text else recording_file,
                            message=None if (tts_text or recording_file) else message,
                            caller_id=caller_id,
                            pre_message_delay=pre_message_delay,
                            max_ring_time=max_ring_time,
                            tag=f"schedule:{call_id}",
                        )

                    if result.get("status") == "success":
                        logger.info(f"✅ Scheduled {'broadcast' if is_broadcast_call else 'call'} executed: {name}")
                    else:
                        logger.error(f"❌ Scheduled {'broadcast' if is_broadcast_call else 'call'} failed: {name} - {result}")

                except Exception as e:
                    logger.error(f"Error executing scheduled call {name}: {e}")

                # Update the scheduled call status
                conn = get_db_connection()
                cursor = conn.cursor()

                if repeat_type == 'none':
                    # One-time call - mark as completed
                    cursor.execute('''
                        UPDATE scheduled_calls
                        SET status = 'completed', last_run = ?
                        WHERE id = ?
                    ''', (datetime.now().isoformat(), call_id))
                else:
                    # Recurring call - calculate next run time
                    next_run = calculate_next_run(scheduled_time, repeat_type, repeat_days)
                    cursor.execute('''
                        UPDATE scheduled_calls
                        SET last_run = ?, scheduled_time = ?, next_run = ?
                        WHERE id = ?
                    ''', (datetime.now().isoformat(), next_run, next_run, call_id))

                conn.commit()
                conn.close()

            # Check every 30 seconds
            await asyncio.sleep(30)

        except Exception as e:
            logger.error(f"Scheduler error: {e}")
            await asyncio.sleep(60)


def calculate_next_run(current_time: str, repeat_type: str, repeat_days: str) -> str:
    """Calculate the next run time for recurring scheduled calls"""
    from datetime import timedelta

    try:
        # Parse the current scheduled time
        dt = datetime.fromisoformat(current_time.replace('Z', '+00:00').replace('.000', ''))
    except ValueError:
        dt = datetime.strptime(current_time[:16], "%Y-%m-%dT%H:%M")

    if repeat_type == 'daily':
        next_dt = dt + timedelta(days=1)
    elif repeat_type == 'weekly':
        next_dt = dt + timedelta(weeks=1)
    elif repeat_type == 'monthly':
        # Add roughly a month
        next_dt = dt + timedelta(days=30)
    else:
        next_dt = dt

    return next_dt.strftime("%Y-%m-%dT%H:%M")


# ============================================================================
# MODELS
# ============================================================================

class CallRequest(BaseModel):
    """Body of POST /api/call (also accepted as a plain JSON dict).

    Timing fields left out (None) use the add-on's call_timing options; amd /
    leave_voicemail left out use the dashboard Call Settings toggles.
    """
    phone_number: str
    message: Optional[str] = None
    recording_file: Optional[str] = None
    tts_text: Optional[str] = None
    caller_id: Optional[str] = None
    max_retries: Optional[int] = None
    retry_delay: Optional[int] = None
    pre_message_delay: Optional[int] = None
    max_ring_time: Optional[int] = None
    amd: Optional[bool] = None
    leave_voicemail: Optional[bool] = None
    tag: Optional[str] = None

class BroadcastRequest(BaseModel):
    name: str
    phone_numbers: Optional[List[str]] = None
    group_name: Optional[str] = None
    message: Optional[str] = None          # legacy: name of a recording
    recording_file: Optional[str] = None
    tts_text: Optional[str] = None
    caller_id: Optional[str] = None
    # Max simultaneous calls for this broadcast (never above max_concurrent_calls)
    concurrent_calls: Optional[int] = None
    max_retries: Optional[int] = None
    retry_delay: Optional[int] = None
    pre_message_delay: Optional[int] = None
    max_ring_time: Optional[int] = None
    amd: Optional[bool] = None
    leave_voicemail: Optional[bool] = None
    tag: Optional[str] = None

class ContactMember(BaseModel):
    name: str
    phone_number: str

class ContactGroup(BaseModel):
    name: str
    contacts: List[ContactMember]  # Changed from phone_numbers
    caller_id: Optional[str] = None

class ScheduledCall(BaseModel):
    name: str
    phone_number: Optional[str] = None
    group_name: Optional[str] = None
    message: Optional[str] = None
    tts_text: Optional[str] = None
    recording_file: Optional[str] = None
    caller_id: Optional[str] = None
    scheduled_time: str  # ISO format datetime
    repeat_type: str = "none"  # none, daily, weekly, monthly
    repeat_days: Optional[str] = None  # comma-separated days for weekly (0-6, 0=Monday)
    enabled: bool = True
    is_broadcast: bool = False  # Whether this is a broadcast or single call
    concurrent_calls: int = 5  # For broadcasts
    pre_message_delay: int = 1  # For broadcasts
    max_ring_time: int = 45  # For broadcasts

# ============================================================================
# HELPER FUNCTIONS
# ============================================================================

def load_config():
    """Load add-on configuration"""
    try:
        with open(CONFIG_FILE, 'r') as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"Error loading config: {e}")
        return {}

def _post_ha_event(event_type: str, event_data: dict):
    """Blocking POST of one event to the Home Assistant event bus."""
    try:
        import requests
        headers = {
            "Authorization": f"Bearer {HA_TOKEN}",
            "Content-Type": "application/json"
        }
        response = requests.post(
            f"{HA_URL}/events/phone_system_{event_type}",
            headers=headers,
            json=event_data,
            timeout=5
        )
        if response.status_code >= 400:
            logger.warning(f"HA rejected event phone_system_{event_type}: HTTP {response.status_code}")
        else:
            logger.info(f"Event fired: phone_system_{event_type}")
    except Exception as e:
        logger.error(f"Error firing HA event: {e}")


def fire_ha_event(event_type: str, event_data: dict):
    """Fire `phone_system_<event_type>` on the Home Assistant event bus.

    When called from async code the HTTP request runs in a worker thread so a
    slow or unreachable Home Assistant never freezes the API's event loop.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        loop.run_in_executor(None, _post_ha_event, event_type, dict(event_data))
    else:
        _post_ha_event(event_type, event_data)

def get_db():
    """Get database connection"""
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    return conn

def get_default_did() -> Optional[str]:
    """Get the default DID (caller ID) from the database.

    Returns the phone number of the default DID, or None if not set.
    """
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute('SELECT phone_number FROM dids WHERE is_default = 1 LIMIT 1')
        row = cursor.fetchone()
        conn.close()
        if row:
            return row['phone_number']
        return None
    except Exception as e:
        logger.error(f"Error getting default DID: {e}")
        return None

# ============================================================================
# TEXT-TO-SPEECH
# ============================================================================
# Generated audio is cached in the recordings folder as tts_<hash>.wav so the
# same message is only synthesised once. Files that have not been used for
# `tts_cache_days` days are deleted by tts_cache_cleanup_loop().
TTS_FILE_PREFIX = "tts_"


def _tts_cache_name(text: str) -> str:
    """Cache file name (without extension) for a message.

    Google keeps the pre-1.2.0 naming (hash of the text only) so files already
    in the cache keep being reused; other engines include the engine and voice
    entity so switching engine never plays audio from the old one.
    """
    key = text if TTS_ENGINE == "google_translate" else f"{TTS_ENGINE}|{TTS_ENTITY}|{text}"
    return f"{TTS_FILE_PREFIX}{hashlib.md5(key.encode()).hexdigest()}"


def _convert_for_asterisk(source_path: str, output_path: str) -> bool:
    """Convert any audio file to 8 kHz mono WAV (sox first, ffmpeg fallback)."""
    commands = [
        ['sox', source_path, '-r', '8000', '-c', '1', output_path],
        ['ffmpeg', '-i', source_path, '-ar', '8000', '-ac', '1', '-y', output_path],
    ]
    for cmd in commands:
        try:
            result = subprocess.run(cmd, capture_output=True, check=False, timeout=30)
            if result.returncode == 0 and os.path.exists(output_path) and os.path.getsize(output_path) > 0:
                logger.debug(f"✓ Converted with {cmd[0]}")
                return True
        except Exception as e:
            logger.warning(f"{cmd[0]} conversion failed: {e}")
    return False


def _fetch_home_assistant_tts(text: str, work_path_base: str) -> Optional[str]:
    """Synthesise `text` with a Home Assistant TTS entity (e.g. Piper).

    Uses HA's tts_get_url API through the Supervisor proxy, then downloads the
    generated file. Returns the local path of the downloaded audio.
    """
    import requests
    if not HA_TOKEN:
        raise RuntimeError("no Supervisor token - Home Assistant API not available")
    headers = {"Authorization": f"Bearer {HA_TOKEN}", "Content-Type": "application/json"}
    response = requests.post(
        f"{HA_URL}/tts_get_url",
        headers=headers,
        json={"engine_id": TTS_ENTITY, "message": text, "cache": True},
        timeout=60,
    )
    if response.status_code != 200:
        raise RuntimeError(f"tts_get_url returned HTTP {response.status_code}: {response.text[:200]}")
    info = response.json()
    media_path = info.get("path") or ""
    if not media_path and info.get("url"):
        from urllib.parse import urlparse
        media_path = urlparse(info["url"]).path
    if not media_path.startswith("/"):
        raise RuntimeError(f"unexpected tts_get_url response: {info}")

    # HA_URL is ".../api"; the media path already starts with "/api/..."
    base = HA_URL[:-len("/api")] if HA_URL.endswith("/api") else HA_URL
    audio = requests.get(f"{base}{media_path}", headers=headers, timeout=60)
    if audio.status_code != 200 or not audio.content:
        raise RuntimeError(f"downloading TTS audio failed: HTTP {audio.status_code}")

    ext = os.path.splitext(media_path)[1] or ".mp3"
    local_path = f"{work_path_base}{ext}"
    with open(local_path, "wb") as f:
        f.write(audio.content)
    return local_path


def _generate_tts_sync(text: str) -> Optional[str]:
    """Blocking TTS generation (network request + sox/ffmpeg conversion).

    Runs in a worker thread via generate_tts() so the network call and the
    subprocesses never block the asyncio event loop. Returns the Asterisk
    sound name (no extension), or "beep" if generation failed.
    """
    source_path = None
    try:
        if not text or text.strip() == '':
            logger.warning("⚠️ Empty text provided, using default message")
            text = "This is a test message from your phone system"

        name = _tts_cache_name(text)
        output_path = os.path.join(ASTERISK_SOUNDS, f"{name}.wav")

        if os.path.exists(output_path):
            # Touch the file so the cache cleanup counts "days since last used",
            # not "days since first generated" - frequently used messages stay.
            try:
                os.utime(output_path, None)
            except OSError:
                pass
            logger.info(f"TTS cache hit: {name}")
            return name

        os.makedirs(ASTERISK_SOUNDS, exist_ok=True)
        work_base = os.path.join(ASTERISK_SOUNDS, f"{name}.src")
        logger.info(f"Generating TTS ({TTS_ENGINE}): {text[:50]}...")

        if TTS_ENGINE in ("piper", "home_assistant"):
            if TTS_ENTITY:
                try:
                    source_path = _fetch_home_assistant_tts(text, work_base)
                    logger.info(f"✓ TTS from Home Assistant entity {TTS_ENTITY}")
                except Exception as e:
                    logger.warning(
                        f"Home Assistant TTS ({TTS_ENTITY}) failed, falling back to Google: {e}"
                    )
            else:
                logger.warning("tts_engine is home_assistant but tts_entity is empty; using Google")

        if source_path is None:
            from gtts import gTTS
            source_path = f"{work_base}.mp3"
            gTTS(text=text, lang='en', slow=False).save(source_path)

        if not _convert_for_asterisk(source_path, output_path):
            logger.error("❌ Audio conversion failed")
            return "beep"  # Asterisk ships a built-in beep sound

        try:
            subprocess.run(['chown', 'asterisk:asterisk', output_path], check=False)
            os.chmod(output_path, 0o644)
        except (OSError, subprocess.SubprocessError):
            pass  # Permissions might fail in some environments

        logger.info(f"✓ TTS file created: {name}.wav")
        return name

    except Exception as e:
        logger.error(f"❌ Error generating TTS: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return "beep"
    finally:
        if source_path and os.path.exists(source_path):
            try:
                os.remove(source_path)
            except OSError:
                pass


async def generate_tts(text: str) -> Optional[str]:
    """Generate a TTS audio file without blocking the event loop."""
    return await asyncio.to_thread(_generate_tts_sync, text)


def _sound_name(value: Optional[str]) -> str:
    """'/var/lib/.../custom/tts_ab.wav' or 'tts_ab' -> 'tts_ab'."""
    if not value:
        return ""
    return os.path.splitext(os.path.basename(str(value)))[0]


def cleanup_tts_cache() -> int:
    """Delete cached TTS audio unused for more than tts_cache_days days.

    Files still needed are always kept: audio for calls that are queued,
    ringing or waiting to retry, and audio behind a broadcast callback that has
    not expired yet (people can call back and hear the message for 7 days).
    Returns the number of files deleted.
    """
    if TTS_CACHE_DAYS <= 0 or not os.path.isdir(ASTERISK_SOUNDS):
        return 0

    in_use = set()
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        placeholders = ",".join("?" * len(PENDING_CALL_STATUSES))
        cursor.execute(
            f"SELECT audio_file FROM call_history WHERE status IN ({placeholders})",
            PENDING_CALL_STATUSES,
        )
        in_use.update(_sound_name(row[0]) for row in cursor.fetchall())
        cursor.execute(
            "SELECT audio_file FROM broadcast_callbacks "
            "WHERE enabled = 1 AND (expires_at IS NULL OR expires_at > ?)",
            (datetime.now().isoformat(),),
        )
        in_use.update(_sound_name(row[0]) for row in cursor.fetchall())
        conn.close()
    except Exception as e:
        # If we cannot tell what is in use, delete nothing.
        logger.error(f"TTS cleanup skipped - could not read in-use audio: {e}")
        return 0

    cutoff = datetime.now().timestamp() - TTS_CACHE_DAYS * 86400
    removed = 0
    for filename in os.listdir(ASTERISK_SOUNDS):
        if not filename.startswith(TTS_FILE_PREFIX):
            continue
        path = os.path.join(ASTERISK_SOUNDS, filename)
        base = filename.split(".", 1)[0]
        try:
            if not os.path.isfile(path) or base in in_use:
                continue
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
                removed += 1
        except OSError as e:
            logger.warning(f"Could not remove old TTS file {filename}: {e}")
    if removed:
        logger.info(f"🧹 TTS cache cleanup: removed {removed} file(s) unused for {TTS_CACHE_DAYS}+ days")
    return removed


async def tts_cache_cleanup_loop():
    """Run the TTS cache cleanup shortly after startup and then every 6 hours."""
    if TTS_CACHE_DAYS <= 0:
        logger.info("TTS cache cleanup disabled (tts_cache_days = 0)")
        return
    await asyncio.sleep(60)
    while True:
        try:
            await asyncio.to_thread(cleanup_tts_cache)
        except Exception as e:
            logger.error(f"TTS cache cleanup error: {e}")
        await asyncio.sleep(6 * 60 * 60)


# ============================================================================
# CALL ENGINE
# ============================================================================
# Every outbound call - dashboard, REST API, Home Assistant services,
# broadcasts and scheduled calls - goes through start_call()/process_broadcast()
# and the helpers below, so timing defaults, the concurrency limit, per-call
# AMD settings and Home Assistant events behave the same everywhere.
#
# call_history.status lifecycle:
#   queued -> initiated -> (retrying -> ...) -> completed | voicemail |
#                                               no_answer | busy | failed | hangup
# The call_id is written into the call file as the CDR "Account" code, so the
# CDR record Asterisk writes for each attempt is matched to the exact call.

ACTIVE_CALL_STATUSES = ("initiated", "ringing", "answered", "retrying")
PENDING_CALL_STATUSES = ("queued",) + ACTIVE_CALL_STATUSES
RESULT_TO_STATUS = {
    "answered": "completed",
    "voicemail": "voicemail",
    "no_answer": "no_answer",
    "busy": "busy",
    "failed": "failed",
    "cancelled": "hangup",
}
DISPOSITION_TO_RESULT = {
    "NO ANSWER": "no_answer",
    "BUSY": "busy",
    "FAILED": "failed",
    "CONGESTION": "failed",
}

# Keep references to fire-and-forget tasks so they are not garbage collected.
_background_tasks = set()


def _spawn(coro):
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def local_now_str() -> str:
    """Current time in the add-on's timezone, in SQLite's datetime format."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_db_time(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", ""))
    except ValueError:
        try:
            return datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None


def parse_bool(value) -> Optional[bool]:
    """Lenient bool parsing for API/JSON input; None means 'not specified'."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return None


def resolve_timing(max_ring_time=None, max_retries=None, retry_delay=None,
                   pre_message_delay=None) -> dict:
    """Per-call timing: request values win, otherwise the call_timing option."""
    return {
        "max_ring_time": _int_option(max_ring_time, CALL_TIMING["max_ring_time"], 10, 120),
        "max_retries": _int_option(max_retries, CALL_TIMING["max_retries"], 0, 10),
        "retry_delay": _int_option(retry_delay, CALL_TIMING["retry_delay"], 10, 3600),
        "pre_message_delay": _int_option(pre_message_delay, CALL_TIMING["pre_message_delay"], 0, 10),
    }


def call_time_budget(max_ring_time: int, max_retries: int, retry_delay: int) -> int:
    """Longest a call can legitimately stay unanswered: every attempt rings for
    max_ring_time and waits retry_delay before the next one."""
    return (max_ring_time + retry_delay) * (max_retries + 1)


def resolve_caller_id(custom: Optional[str]) -> str:
    """Caller ID priority: explicit value > default DID > sip_trunk.caller_number."""
    if custom and str(custom).strip():
        caller_id = str(custom).strip()
    else:
        caller_id = (
            get_default_did()
            or os.getenv('CALLER_NUMBER', '')
            or (OPTIONS.get('sip_trunk') or {}).get('caller_number')
            or ''
        )
    caller_id = sanitize_call_file_value(caller_id).strip()
    # Bare digits are a number - send it in E.164. Names are left alone.
    if caller_id.isdigit():
        caller_id = f'+{caller_id}'
    return caller_id


@dataclass
class CallSpec:
    """Everything needed to place (and later report on) one outbound call."""
    call_id: str
    phone_number: str           # E.164 number or internal extension
    direction: str              # "outbound" or "internal"
    audio_file: str             # Asterisk sound name, no extension
    caller_id: str
    max_ring_time: int
    max_retries: int
    retry_delay: int
    pre_message_delay: int
    amd: bool
    leave_voicemail: bool
    broadcast_id: Optional[str] = None
    group_name: Optional[str] = None
    tag: Optional[str] = None


def build_call_spec(phone_number: str, audio_file: str, caller_id: Optional[str] = None,
                    timing: Optional[dict] = None, amd=None, leave_voicemail=None,
                    broadcast_id: Optional[str] = None, group_name: Optional[str] = None,
                    tag: Optional[str] = None, call_id: Optional[str] = None) -> CallSpec:
    """Validate the number and resolve every default. Raises ValueError for a bad number."""
    direction, formatted = detect_call_type(phone_number)
    timing = timing or resolve_timing()
    amd_flag = parse_bool(amd)
    leave_flag = parse_bool(leave_voicemail)
    return CallSpec(
        call_id=call_id or uuid.uuid4().hex,
        phone_number=formatted,
        direction=direction.value,
        audio_file=audio_file or "beep",
        caller_id=resolve_caller_id(caller_id),
        max_ring_time=timing["max_ring_time"],
        max_retries=timing["max_retries"],
        retry_delay=timing["retry_delay"],
        pre_message_delay=timing["pre_message_delay"],
        # Per-call override, else the dashboard Call Settings toggles.
        amd=is_amd_enabled() if amd_flag is None else amd_flag,
        leave_voicemail=is_voicemail_message_enabled() if leave_flag is None else leave_flag,
        broadcast_id=broadcast_id,
        group_name=group_name,
        tag=(str(tag)[:200] if tag else None),
    )


def build_call_file(spec: CallSpec) -> str:
    """Render the Asterisk spool call file for a call.

    Every value is passed through sanitize_call_file_value() so a CR/LF in
    user input can never inject extra call-file directives.
    """
    clean = sanitize_call_file_value
    channel = get_channel_string(CallDirection(spec.direction), clean(spec.phone_number))
    if spec.direction == CallDirection.INTERNAL.value:
        callerid_line = 'CallerID: "Internal" <100>'
    elif spec.caller_id:
        callerid_line = f'CallerID: {clean(spec.caller_id)}'
    else:
        logger.warning("⚠️ No caller ID configured! Calls may fail or show unknown caller.")
        callerid_line = 'CallerID: "Phone System" <0000000000>'

    return (
        f"Channel: {channel}\n"
        f"{callerid_line}\n"
        f"MaxRetries: {int(spec.max_retries)}\n"
        f"RetryTime: {int(spec.retry_delay)}\n"
        f"WaitTime: {int(spec.max_ring_time)}\n"
        # CDR accountcode = our call_id, so each CDR row maps to this exact call
        f"Account: {clean(spec.call_id)}\n"
        f"Context: outbound-playback\n"
        f"Extension: s\n"
        f"Priority: 1\n"
        f"Setvar: AUDIO_FILE={clean(spec.audio_file)}\n"
        f"Setvar: CALL_ID={clean(spec.call_id)}\n"
        f"Setvar: PHONE_NUMBER={clean(spec.phone_number)}\n"
        f"Setvar: CALL_DIRECTION={clean(spec.direction)}\n"
        f"Setvar: PRE_MESSAGE_DELAY={int(spec.pre_message_delay)}\n"
        f"Setvar: CUSTOM_CALLERID={clean(spec.caller_id)}\n"
        f"Setvar: AMD_ENABLED={1 if spec.amd else 0}\n"
        f"Setvar: VOICEMAIL_LEAVE_MESSAGE={1 if spec.leave_voicemail else 0}\n"
    )


def spool_file_path(call_id: str) -> str:
    return os.path.join(ASTERISK_SPOOL, f"call_{call_id}.call")


def call_file_pending(call_id: str) -> bool:
    """True while Asterisk still owns the call file (dialing or waiting to retry)."""
    try:
        return any(call_id in name for name in os.listdir(ASTERISK_SPOOL))
    except OSError:
        return False


def register_call(spec: CallSpec, status: str = "queued", error: Optional[str] = None):
    """Insert the call_history row for a call (before it is dialled)."""
    conn = get_db_connection()
    try:
        conn.execute('''
            INSERT INTO call_history
            (call_id, phone_number, direction, status, audio_file, caller_id, group_name,
             broadcast_id, started_at, attempts, max_retries, max_ring_time, retry_delay,
             pre_message_delay, amd_enabled, leave_voicemail, tag, error)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (spec.call_id, spec.phone_number, spec.direction, status, spec.audio_file,
              spec.caller_id, spec.group_name, spec.broadcast_id, local_now_str(),
              spec.max_retries, spec.max_ring_time, spec.retry_delay, spec.pre_message_delay,
              1 if spec.amd else 0, 1 if spec.leave_voicemail else 0, spec.tag, error))
        conn.commit()
    finally:
        conn.close()


def count_active_calls(broadcast_id: Optional[str] = None) -> int:
    placeholders = ",".join("?" * len(ACTIVE_CALL_STATUSES))
    sql = f"SELECT COUNT(*) FROM call_history WHERE status IN ({placeholders})"
    params = list(ACTIVE_CALL_STATUSES)
    if broadcast_id:
        sql += " AND broadcast_id = ?"
        params.append(broadcast_id)
    conn = get_db_connection()
    try:
        return conn.execute(sql, params).fetchone()[0]
    finally:
        conn.close()


def count_queued_calls() -> int:
    conn = get_db_connection()
    try:
        return conn.execute("SELECT COUNT(*) FROM call_history WHERE status = 'queued'").fetchone()[0]
    finally:
        conn.close()


def has_call_capacity(broadcast_id: Optional[str] = None, broadcast_limit: Optional[int] = None) -> bool:
    if count_active_calls() >= MAX_CONCURRENT_CALLS:
        return False
    if broadcast_id and broadcast_limit and count_active_calls(broadcast_id) >= broadcast_limit:
        return False
    return True


def get_call_row(call_id: str) -> Optional[sqlite3.Row]:
    if not call_id:
        return None
    conn = get_db()
    try:
        return conn.execute("SELECT * FROM call_history WHERE call_id = ?", (call_id,)).fetchone()
    finally:
        conn.close()


def call_event_payload(row, **extra) -> dict:
    """Event data for phone_system_call_* events built from a call_history row."""
    keys = row.keys()

    def col(name):
        return row[name] if name in keys else None

    payload = {
        "call_id": col("call_id"),
        "tag": col("tag"),
        "phone_number": col("phone_number"),
        "direction": col("direction"),
        "caller_id": col("caller_id"),
        "status": col("status"),
        "result": col("result"),
        "amd_status": col("amd_status"),
        "attempts": col("attempts") or 0,
        "max_retries": col("max_retries"),
        "duration": col("duration"),
        "broadcast_id": col("broadcast_id"),
        "group_name": col("group_name"),
        "started_at": col("started_at"),
        "ended_at": col("ended_at"),
    }
    payload.update(extra)
    return payload


def spool_call(spec: CallSpec):
    """Hand the call to Asterisk and mark it initiated.

    The call file is written to a staging dir and renamed into the spool so
    Asterisk never reads a partially written file.
    """
    os.makedirs(ASTERISK_SPOOL_TMP, exist_ok=True)
    temp_file = os.path.join(ASTERISK_SPOOL_TMP, f"call_{spec.call_id}.call")
    with open(temp_file, 'w') as f:
        f.write(build_call_file(spec))
    os.chmod(temp_file, 0o644)
    os.rename(temp_file, spool_file_path(spec.call_id))

    conn = get_db_connection()
    try:
        conn.execute(
            "UPDATE call_history SET status = 'initiated', started_at = ? WHERE call_id = ?",
            (local_now_str(), spec.call_id),
        )
        conn.commit()
    finally:
        conn.close()

    logger.info(
        f"📞 Call {spec.call_id} -> {spec.phone_number} spooled "
        f"(ring {spec.max_ring_time}s, retries {spec.max_retries} every {spec.retry_delay}s, "
        f"AMD {'on' if spec.amd else 'off'})"
    )
    row = get_call_row(spec.call_id)
    if row is not None:
        fire_ha_event("call_started", call_event_payload(row))


async def dispatch_call(spec: CallSpec, broadcast_limit: Optional[int] = None) -> bool:
    """Wait for a free call slot, then spool the call.

    Capacity check and spooling run without an await in between, and the API
    runs on a single event loop, so two waiting calls can never both grab the
    last slot. Returns False if the call was cancelled while queued.
    """
    announced = False
    while True:
        row = get_call_row(spec.call_id)
        if row is None or row["status"] != "queued":
            logger.info(f"Queued call {spec.call_id} no longer queued ({row['status'] if row else 'missing'}) - not dialling")
            return False
        if has_call_capacity(spec.broadcast_id, broadcast_limit):
            try:
                spool_call(spec)
                return True
            except Exception as e:
                logger.error(f"Could not spool call {spec.call_id}: {e}")
                finalize_call(spec.call_id, "failed", error=str(e))
                return False
        if not announced:
            logger.info(f"⏳ Call {spec.call_id} queued - {MAX_CONCURRENT_CALLS} call(s) already in progress")
            announced = True
        await asyncio.sleep(2)


def finalize_call(call_id: str, result: str, *, duration: Optional[int] = None,
                  talk_time: Optional[int] = None, amd_status: Optional[str] = None,
                  disposition: Optional[str] = None, error: Optional[str] = None,
                  attempts: Optional[int] = None) -> bool:
    """Record the final outcome of a call and fire phone_system_call_ended.

    Idempotent: a call that already has a final status is left alone (so a CDR
    replayed at startup, or a CDR arriving after a manual hangup, is ignored).
    """
    status = RESULT_TO_STATUS.get(result, "failed")
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM call_history WHERE call_id = ?", (call_id,)).fetchone()
        if row is None or row["status"] not in PENDING_CALL_STATUSES:
            return False
        is_voicemail = 1 if result == "voicemail" else (0 if result == "answered" else None)
        conn.execute('''
            UPDATE call_history
            SET status = ?, result = ?, is_voicemail = ?,
                duration = COALESCE(?, duration),
                amd_status = COALESCE(?, amd_status),
                attempts = COALESCE(?, attempts),
                error = COALESCE(?, error),
                ended_at = ?
            WHERE call_id = ?
        ''', (status, result, is_voicemail, duration, amd_status or None, attempts,
              error, local_now_str(), call_id))
        conn.commit()
        row = conn.execute("SELECT * FROM call_history WHERE call_id = ?", (call_id,)).fetchone()
    finally:
        conn.close()

    message_left = None
    if result == "voicemail":
        message_left = bool(row["leave_voicemail"]) if row["leave_voicemail"] is not None else True
    logger.info(f"🏁 Call {call_id} -> {row['phone_number']} ended: {result}"
                + (f" (AMD {row['amd_status']})" if row["amd_status"] else ""))
    fire_ha_event("call_ended", call_event_payload(
        row, disposition=disposition, talk_time=talk_time,
        message_left=message_left, error=row["error"],
    ))

    if row["broadcast_id"]:
        refresh_broadcast(row["broadcast_id"])
    return True


def mark_call_retrying(call_id: str, result: str, attempts: int, disposition: Optional[str]):
    conn = get_db()
    try:
        conn.execute(
            "UPDATE call_history SET status = 'retrying', attempts = ? "
            "WHERE call_id = ? AND status IN ('initiated', 'ringing', 'retrying')",
            (attempts, call_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM call_history WHERE call_id = ?", (call_id,)).fetchone()
    finally:
        conn.close()
    if row is None or row["status"] != "retrying":
        return
    logger.info(f"🔁 Call {call_id} attempt {attempts} ended {result}; Asterisk will retry "
                f"in {row['retry_delay']}s")
    fire_ha_event("call_retrying", call_event_payload(
        row, last_result=result, disposition=disposition,
        next_attempt_in=row["retry_delay"],
    ))


async def handle_call_attempt(call_id: str, disposition: str, duration: int,
                              talk_time: int, amd_status: Optional[str]):
    """Process the CDR of one dial attempt of a call we placed."""
    row = get_call_row(call_id)
    if row is None or row["status"] not in PENDING_CALL_STATUSES:
        return
    attempts = (row["attempts"] or 0) + 1
    disposition = (disposition or "").upper()

    if disposition == "ANSWERED":
        result = "voicemail" if (amd_status or "").upper() == "MACHINE" else "answered"
        finalize_call(call_id, result, duration=duration, talk_time=talk_time,
                      amd_status=amd_status, disposition=disposition, attempts=attempts)
        return

    result = DISPOSITION_TO_RESULT.get(disposition, "failed")
    max_retries = row["max_retries"] if row["max_retries"] is not None else CALL_TIMING["max_retries"]
    if attempts > max_retries:
        finalize_call(call_id, result, duration=duration, talk_time=talk_time,
                      disposition=disposition, attempts=attempts)
        return

    # Asterisk keeps the call file while a retry is pending and deletes it when
    # it gives up. Give it a moment to update the spool, then decide.
    await asyncio.sleep(3)
    if call_file_pending(call_id):
        mark_call_retrying(call_id, result, attempts, disposition)
    else:
        finalize_call(call_id, result, duration=duration, talk_time=talk_time,
                      disposition=disposition, attempts=attempts)


def refresh_broadcast(broadcast_id: str):
    """Recompute a broadcast's counters from its calls; complete it when all are done."""
    conn = get_db()
    try:
        counts = {row[0]: row[1] for row in conn.execute(
            "SELECT status, COUNT(*) FROM call_history WHERE broadcast_id = ? GROUP BY status",
            (broadcast_id,),
        ).fetchall()}
        pending = sum(counts.get(s, 0) for s in PENDING_CALL_STATUSES)
        active = sum(counts.get(s, 0) for s in ACTIVE_CALL_STATUSES)
        answered = counts.get("completed", 0)
        voicemail = counts.get("voicemail", 0)
        failed = sum(counts.get(s, 0) for s in ("no_answer", "busy", "failed", "hangup"))
        conn.execute(
            "UPDATE broadcasts SET completed = ?, failed = ?, in_progress = ? WHERE broadcast_id = ?",
            (answered + voicemail, failed, active, broadcast_id),
        )
        broadcast = conn.execute(
            "SELECT name, status FROM broadcasts WHERE broadcast_id = ?", (broadcast_id,)
        ).fetchone()
        # Only a broadcast that has registered all its recipients ("processing")
        # can complete - otherwise an early failure could end it prematurely.
        finished = (
            broadcast is not None and pending == 0 and sum(counts.values()) > 0
            and broadcast["status"] == "processing"
        )
        if finished:
            conn.execute(
                "UPDATE broadcasts SET status = 'completed', completed_at = ? WHERE broadcast_id = ?",
                (local_now_str(), broadcast_id),
            )
        conn.commit()
    finally:
        conn.close()

    if finished:
        logger.info(f"📣 Broadcast {broadcast_id} finished: {answered} answered, "
                    f"{voicemail} voicemail, {failed} not reached")
        fire_ha_event("broadcast_completed", {
            "broadcast_id": broadcast_id,
            "name": broadcast["name"],
            "total": sum(counts.values()),
            "answered": answered,
            "voicemail": voicemail,
            "no_answer": counts.get("no_answer", 0),
            "busy": counts.get("busy", 0),
            "failed": counts.get("failed", 0),
            "cancelled": counts.get("hangup", 0),
        })


def create_callback_entry(phone_number: str, audio_file: str, source_id: str, label: str):
    """Let the recipient call back within 7 days and hear the message again."""
    normalized = ''.join(c for c in phone_number if c.isdigit())
    if len(normalized) > 10:
        normalized = normalized[-10:]
    full_audio_path = audio_file if audio_file.startswith('/') else f"{ASTERISK_SOUNDS}/{audio_file}.wav"
    expires_at = (datetime.now() + timedelta(days=7)).isoformat()
    conn = get_db_connection()
    try:
        conn.execute('''
            INSERT INTO broadcast_callbacks
            (caller_id, audio_file, broadcast_id, broadcast_name, created_at, expires_at, enabled)
            VALUES (?, ?, ?, ?, ?, ?, 1)
        ''', (normalized, full_audio_path, source_id, label, local_now_str(), expires_at))
        conn.commit()
    finally:
        conn.close()


async def prepare_audio(message: Optional[str] = None, tts_text: Optional[str] = None,
                        recording_file: Optional[str] = None) -> str:
    """Return the Asterisk sound name for a call: a recording, or TTS of the text."""
    if recording_file:
        # "/var/lib/asterisk/sounds/custom/outbound-123.wav" or "outbound-123.wav" -> "outbound-123"
        audio_file = _sound_name(recording_file)
        logger.info(f"🎙️ Using recording file: {recording_file} -> {audio_file}")
        return sanitize_call_file_value(audio_file) or "beep"
    text = tts_text or message
    if not text or not str(text).strip():
        text = "This is a test call from your phone system"
        logger.warning("⚠️ No message provided, using default")
    logger.info(f"📝 Message: {str(text)[:100]}")
    return await generate_tts(str(text)) or "beep"


async def start_call(phone_number: str, message: Optional[str] = None,
                     tts_text: Optional[str] = None, recording_file: Optional[str] = None,
                     caller_id: Optional[str] = None, max_ring_time=None, max_retries=None,
                     retry_delay=None, pre_message_delay=None, amd=None,
                     leave_voicemail=None, tag: Optional[str] = None) -> dict:
    """Place one call. Dials right away if a slot is free, otherwise queues it.

    Raises ValueError for an invalid phone number.
    """
    logger.info(f"📞 Call request: {phone_number}")
    detect_call_type(phone_number)  # validate before spending time on TTS
    audio_file = await prepare_audio(message, tts_text, recording_file)
    spec = build_call_spec(
        phone_number, audio_file, caller_id,
        timing=resolve_timing(max_ring_time, max_retries, retry_delay, pre_message_delay),
        amd=amd, leave_voicemail=leave_voicemail, tag=tag,
    )
    register_call(spec)

    queued = False
    if has_call_capacity():
        spool_call(spec)
    else:
        queued = True
        _spawn(dispatch_call(spec))

    if spec.direction == CallDirection.INTERNAL.value:
        logger.info(f"📞 Internal call to extension {spec.phone_number} - skipping callback creation")
    else:
        try:
            create_callback_entry(spec.phone_number, spec.audio_file, spec.call_id,
                                  f"Call to {spec.phone_number}")
        except Exception as cb_err:
            logger.warning(f"Could not create callback: {cb_err}")

    return {
        "status": "success",
        "call_id": spec.call_id,
        "queued": queued,
        "direction": spec.direction,
        "phone_number": spec.phone_number,
        "caller_id": spec.caller_id,
        "tag": spec.tag,
        "max_ring_time": spec.max_ring_time,
        "max_retries": spec.max_retries,
        "retry_delay": spec.retry_delay,
        "amd": spec.amd,
        "leave_voicemail": spec.leave_voicemail,
    }


async def process_broadcast(broadcast_id: str, request: BroadcastRequest):
    """Resolve recipients and audio, then dial everyone within the call limits."""
    logger.info(f"Processing broadcast: {broadcast_id}")

    def set_broadcast_status(status: str):
        c = get_db_connection()
        try:
            c.execute('UPDATE broadcasts SET status = ? WHERE broadcast_id = ?', (status, broadcast_id))
            c.commit()
        finally:
            c.close()

    conn = get_db()
    cursor = conn.cursor()
    phone_numbers = list(request.phone_numbers or [])
    group_caller_id = None
    if request.group_name:
        cursor.execute('SELECT caller_id FROM contact_groups WHERE name = ?', (request.group_name,))
        group_row = cursor.fetchone()
        if group_row and group_row[0]:
            group_caller_id = group_row[0]
            logger.info(f"📞 Using group '{request.group_name}' caller ID: {group_caller_id}")
        cursor.execute('''
            SELECT gm.phone_number
            FROM group_members gm
            JOIN contact_groups cg ON gm.group_id = cg.id
            WHERE cg.name = ?
        ''', (request.group_name,))
        phone_numbers.extend(row[0] for row in cursor.fetchall())
    conn.close()

    # Drop exact duplicates so nobody is called twice by the same broadcast.
    phone_numbers = list(dict.fromkeys(n for n in phone_numbers if n and str(n).strip()))
    if not phone_numbers:
        logger.error(f"No phone numbers for broadcast {broadcast_id}")
        set_broadcast_status('failed')
        return

    # Audio: tts_text -> TTS; recording_file -> recording; legacy `message` is
    # treated as a recording name for broadcasts (unchanged from 1.1.x).
    if request.tts_text:
        audio_file = await generate_tts(request.tts_text)
    elif request.recording_file or request.message:
        audio_file = _sound_name(request.recording_file or request.message)
    else:
        audio_file = None
    if not audio_file:
        logger.error(f"No audio file for broadcast {broadcast_id}")
        set_broadcast_status('failed')
        return
    audio_file = sanitize_call_file_value(audio_file)

    # Caller ID priority: group > request > default DID > trunk caller_number
    effective_caller_id = group_caller_id or request.caller_id
    timing = resolve_timing(request.max_ring_time, request.max_retries,
                            request.retry_delay, request.pre_message_delay)
    broadcast_limit = _int_option(request.concurrent_calls, MAX_CONCURRENT_CALLS, 1, MAX_CONCURRENT_CALLS)

    # Register every recipient up front ("queued") so counters and completion
    # detection always see the whole broadcast.
    specs = []
    for number in phone_numbers:
        try:
            spec = build_call_spec(
                number, audio_file, effective_caller_id, timing=timing,
                amd=request.amd, leave_voicemail=request.leave_voicemail,
                broadcast_id=broadcast_id, group_name=request.group_name, tag=request.tag,
            )
            register_call(spec)
            specs.append(spec)
        except ValueError as e:
            logger.error(f"Broadcast {broadcast_id}: skipping invalid number {number}: {e}")
            bad = CallSpec(
                call_id=uuid.uuid4().hex, phone_number=sanitize_call_file_value(number)[:40],
                direction="outbound", audio_file=audio_file, caller_id="",
                max_ring_time=timing["max_ring_time"], max_retries=timing["max_retries"],
                retry_delay=timing["retry_delay"], pre_message_delay=timing["pre_message_delay"],
                amd=False, leave_voicemail=False, broadcast_id=broadcast_id,
                group_name=request.group_name, tag=request.tag,
            )
            register_call(bad)
            finalize_call(bad.call_id, "failed", error=f"Invalid number: {number}")

    c = get_db_connection()
    try:
        c.execute('''
            UPDATE broadcasts SET status = 'processing', caller_id = ?, audio_file = ?, total_numbers = ?
            WHERE broadcast_id = ?
        ''', (resolve_caller_id(effective_caller_id), audio_file, len(phone_numbers), broadcast_id))
        c.commit()
    finally:
        c.close()

    for spec in specs:
        if spec.direction != CallDirection.INTERNAL.value:
            try:
                create_callback_entry(spec.phone_number, audio_file, broadcast_id, request.name)
            except Exception as cb_err:
                logger.warning(f"Could not create callback for {spec.phone_number}: {cb_err}")
    logger.info(f"📞 Broadcast {broadcast_id}: dialling {len(specs)} number(s), "
                f"up to {broadcast_limit} at a time (system limit {MAX_CONCURRENT_CALLS})")

    # Dial in list order. dispatch_call() waits for a free slot (system-wide
    # max_concurrent_calls and this broadcast's concurrent_calls); the short
    # pause keeps the call setup rate gentle on the SIP trunk.
    for spec in specs:
        if await dispatch_call(spec, broadcast_limit):
            await asyncio.sleep(1)
    # Completion (status + phone_system_broadcast_completed) happens in
    # refresh_broadcast() once the last call has actually finished.
    refresh_broadcast(broadcast_id)


async def start_broadcast(request: BroadcastRequest) -> dict:
    """Create a broadcast record and start dialling in the background."""
    broadcast_id = uuid.uuid4().hex
    logger.info(f"Broadcast request: {broadcast_id} - {request.name}")

    total_numbers = len(request.phone_numbers or [])
    conn = get_db()
    try:
        if request.group_name:
            total_numbers += conn.execute('''
                SELECT COUNT(*) FROM group_members gm
                JOIN contact_groups cg ON gm.group_id = cg.id
                WHERE cg.name = ?
            ''', (request.group_name,)).fetchone()[0]
        conn.execute('''
            INSERT INTO broadcasts (broadcast_id, name, status, total_numbers, created_at)
            VALUES (?, ?, ?, ?, ?)
        ''', (broadcast_id, request.name, 'initiated', total_numbers, local_now_str()))
        conn.commit()
    finally:
        conn.close()

    _spawn(process_broadcast(broadcast_id, request))
    fire_ha_event("broadcast_started", {
        "broadcast_id": broadcast_id,
        "name": request.name,
        "total_numbers": total_numbers,
        "tag": request.tag,
    })
    return {"status": "success", "broadcast_id": broadcast_id, "total_numbers": total_numbers}


# ============================================================================
# API ENDPOINTS
# ============================================================================

@app.get("/health")
async def health():
    """Health check endpoint"""
    return {"status": "healthy", "timestamp": datetime.now().isoformat()}


@app.post("/api/call")
async def make_call(request: Request):
    """Place a call. See CallRequest for the accepted fields.

    Returns immediately with the call_id; the outcome arrives later as the
    phone_system_call_ended Home Assistant event (and in GET /api/calls/{id}).
    If max_concurrent_calls calls are already in progress the call is queued
    ("queued": true) and dialled as soon as a slot frees up.
    """
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError("Request body must be a JSON object")
        return await start_call(
            phone_number=str(data.get('phone_number', '')),
            message=data.get('message'),
            tts_text=data.get('tts_text'),
            recording_file=data.get('recording_file'),
            caller_id=data.get('caller_id'),
            max_ring_time=data.get('max_ring_time'),
            max_retries=data.get('max_retries'),
            retry_delay=data.get('retry_delay'),
            pre_message_delay=data.get('pre_message_delay'),
            amd=data.get('amd'),
            leave_voicemail=data.get('leave_voicemail'),
            tag=data.get('tag'),
        )
    except ValueError as e:
        logger.error(f"❌ Invalid input: {e}")
        return {"status": "error", "message": str(e)}
    except Exception as e:
        logger.error(f"❌ Call error: {e}")
        return {"status": "error", "message": str(e)}


@app.post("/api/broadcast")
async def create_broadcast(request: BroadcastRequest):
    """Create and start a broadcast"""
    try:
        return await start_broadcast(request)
    except Exception as e:
        logger.error(f"Error creating broadcast: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/call_status")
async def update_call_status(call_id: str, status: str):
    """Update call status - uses duration-based voicemail detection"""
    try:
        conn = get_db()
        cursor = conn.cursor()
        
        if status == "completed":
            # Get the call duration from CDR to determine if human answered
            cursor.execute('''
                SELECT billsec, duration FROM call_records 
                WHERE uniqueid LIKE ? 
                ORDER BY created_at DESC LIMIT 1
            ''', (f'%{call_id}%',))
            
            cdr_row = cursor.fetchone()
            
            if cdr_row:
                billsec = int(cdr_row[0]) if cdr_row[0] else 0
                duration = int(cdr_row[1]) if cdr_row[1] else 0
                
                # Duration-based detection logic
                if billsec >= 3:
                    # Human answered and stayed on call
                    is_voicemail = 0
                    status = "human_answered"
                elif billsec > 0 and billsec < 3:
                    # Quick hangup - likely declined or brief answer
                    is_voicemail = 2
                    status = "uncertain"
                elif billsec == 0 and duration > 0:
                    # No talk time but call connected - voicemail
                    is_voicemail = 1
                    status = "voicemail"
                else:
                    # Unknown
                    is_voicemail = 2
                    status = "uncertain"
                
                # Update call_history with detection result
                cursor.execute('''
                    UPDATE call_history 
                    SET status = ?, is_voicemail = ?, 
                        ended_at = datetime('now','localtime'),
                        duration = ?
                    WHERE call_id = ?
                ''', (status, is_voicemail, duration, call_id))
            else:
                # No CDR found yet, just mark as completed
                cursor.execute('''
                    UPDATE call_history 
                    SET status = ?, ended_at = datetime('now','localtime'),
                        duration = (julianday('now','localtime') - julianday(started_at)) * 86400
                    WHERE call_id = ?
                ''', (status, call_id))
            
            # Update broadcast stats if applicable
            cursor.execute('SELECT broadcast_id FROM call_history WHERE call_id = ?', (call_id,))
            row = cursor.fetchone()
            if row and row[0]:
                broadcast_id = row[0]
                cursor.execute('''
                    UPDATE broadcasts 
                    SET completed = completed + 1, in_progress = in_progress - 1
                    WHERE broadcast_id = ?
                ''', (broadcast_id,))
        
        elif status in ("hangup", "failed"):
            cursor.execute('''
                UPDATE call_history 
                SET status = ?, ended_at = datetime('now','localtime')
                WHERE call_id = ?
            ''', (status, call_id))
            
            # Update broadcast stats
            cursor.execute('SELECT broadcast_id FROM call_history WHERE call_id = ?', (call_id,))
            row = cursor.fetchone()
            if row and row[0]:
                broadcast_id = row[0]
                cursor.execute('''
                    UPDATE broadcasts 
                    SET failed = failed + 1, in_progress = in_progress - 1
                    WHERE broadcast_id = ?
                ''', (broadcast_id,))
        
        conn.commit()
        conn.close()
        
        return {"status": "ok"}
        
    except Exception as e:
        logger.error(f"Error updating call status: {e}")
        return {"status": "error", "message": str(e)}
@app.post("/api/call_status/ringing")
async def update_call_ringing(call_id: str):
    """Mark call as ringing"""
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute('''
            UPDATE call_history 
            SET status = 'ringing'
            WHERE call_id = ?
        ''', (call_id,))
        conn.commit()
        conn.close()
        return {"status": "ok"}
    except Exception as e:
        logger.error(f"Error updating ringing status: {e}")
        return {"status": "error", "message": str(e)}

@app.post("/api/call_status/answered")
async def update_call_answered(call_id: str):
    """Mark call as answered"""
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute('''
            UPDATE call_history 
            SET status = 'answered'
            WHERE call_id = ?
        ''', (call_id,))
        conn.commit()
        conn.close()
        return {"status": "ok"}
    except Exception as e:
        logger.error(f"Error updating answered status: {e}")
        return {"status": "error", "message": str(e)}

@app.get("/api/calls/active")
async def get_active_calls():
    """Get currently active calls"""
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT call_id, phone_number, caller_id, status, audio_file,
                   strftime('%s', 'now', 'localtime') - strftime('%s', started_at) as duration_seconds,
                   started_at, attempts, tag
            FROM call_history
            WHERE status IN ('queued', 'initiated', 'ringing', 'answered', 'retrying')
            ORDER BY started_at DESC
        ''')

        active_calls = []
        for row in cursor.fetchall():
            active_calls.append({
                "call_id": row[0],
                "phone_number": row[1],
                "caller_id": row[2],
                "status": row[3],
                "audio_file": row[4],
                "duration": row[5],
                "started_at": row[6],
                "attempts": row[7] or 0,
                "tag": row[8]
            })
        
        conn.close()
        return {"active_calls": active_calls}
        
    except Exception as e:
        logger.error(f"Error getting active calls: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/calls/{call_id}")
async def get_call(call_id: str):
    """Status and outcome of one call (same fields as the phone_system_call_* events)."""
    row = get_call_row(call_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Call not found")
    return call_event_payload(row, is_final=row["status"] not in PENDING_CALL_STATUSES)


@app.get("/api/broadcasts")
async def list_broadcasts():
    """List all broadcasts"""
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT broadcast_id, name, status, total_numbers, 
                   completed, failed, in_progress, created_at, completed_at
            FROM broadcasts
            ORDER BY created_at DESC
            LIMIT 50
        ''')
        
        broadcasts = []
        for row in cursor.fetchall():
            broadcasts.append({
                "broadcast_id": row[0],
                "name": row[1],
                "status": row[2],
                "total_numbers": row[3],
                "completed": row[4],
                "failed": row[5],
                "in_progress": row[6],
                "created_at": row[7],
                "completed_at": row[8]
            })
        
        conn.close()
        return {"broadcasts": broadcasts}
        
    except Exception as e:
        logger.error(f"Error listing broadcasts: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/call_history")
async def get_call_history(limit: int = 50):
    """Get call history"""
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT call_id, phone_number, direction, status, 
                   caller_id, started_at, ended_at, duration, group_name
            FROM call_history
            ORDER BY started_at DESC
            LIMIT ?
        ''', (limit,))
        
        calls = []
        for row in cursor.fetchall():
            calls.append({
                "call_id": row[0],
                "phone_number": row[1],
                "direction": row[2],
                "status": row[3],
                "caller_id": row[4],
                "started_at": row[5],
                "ended_at": row[6],
                "duration": row[7],
                "group_name": row[8]
            })
        
        conn.close()
        return {"calls": calls}
        
    except Exception as e:
        logger.error(f"Error getting call history: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/groups")
async def create_group(group: ContactGroup):
    """Create a contact group"""
    conn = None
    try:
        conn = get_db()
        cursor = conn.cursor()

        # Create group
        cursor.execute('''
            INSERT INTO contact_groups (name, caller_id)
            VALUES (?, ?)
        ''', (group.name, group.caller_id))

        group_id = cursor.lastrowid

        # Add members with names
        for contact in group.contacts:
            cursor.execute('''
                INSERT INTO group_members (group_id, phone_number, contact_name)
                VALUES (?, ?, ?)
            ''', (group_id, contact.phone_number, contact.name))

        conn.commit()

        return {"status": "success", "group_id": group_id, "name": group.name}

    except sqlite3.IntegrityError:
        raise HTTPException(status_code=400, detail="Group already exists")
    except Exception as e:
        logger.error(f"Error creating group: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if conn:
            conn.close()

@app.get("/api/groups")
async def list_groups():
    """List all contact groups"""
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT cg.id, cg.name, cg.caller_id, COUNT(gm.id) as member_count
            FROM contact_groups cg
            LEFT JOIN group_members gm ON cg.id = gm.group_id
            GROUP BY cg.id
        ''')
        
        groups = []
        for row in cursor.fetchall():
            groups.append({
                "id": row[0],
                "name": row[1],
                "caller_id": row[2],
                "member_count": row[3]
            })
        
        conn.close()
        return {"groups": groups}
        
    except Exception as e:
        logger.error(f"Error listing groups: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/groups/{group_name}")
async def get_group_details(group_name: str):
    """Get details of a specific contact group"""
    try:
        conn = get_db()
        cursor = conn.cursor()
        
        # Get group info
        cursor.execute('''
            SELECT id, name, caller_id
            FROM contact_groups
            WHERE name = ?
        ''', (group_name,))
        
        group_row = cursor.fetchone()
        if not group_row:
            raise HTTPException(status_code=404, detail="Group not found")
        
        group_id, name, caller_id = group_row
        
        # Get group members with names
        cursor.execute('''
            SELECT phone_number, contact_name
            FROM group_members
            WHERE group_id = ?
        ''', (group_id,))
        
        contacts = []
        for row in cursor.fetchall():
            contacts.append({
                "phone_number": row[0],
                "name": row[1] or ""  # Default to empty string if NULL
            })
        
        conn.close()
        
        return {
            "id": group_id,
            "name": name,
            "caller_id": caller_id,
            "contacts": contacts
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting group details: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.put("/api/groups/{group_name}")
async def update_group(group_name: str, group: ContactGroup):
    """Update a contact group"""
    conn = None
    try:
        conn = get_db()
        cursor = conn.cursor()

        # Get group ID
        cursor.execute('SELECT id FROM contact_groups WHERE name = ?', (group_name,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Group not found")

        group_id = row[0]

        # Update group info
        cursor.execute('''
            UPDATE contact_groups
            SET name = ?, caller_id = ?
            WHERE id = ?
        ''', (group.name, group.caller_id, group_id))

        # Delete old members
        cursor.execute('DELETE FROM group_members WHERE group_id = ?', (group_id,))

        # Add new members with names
        for contact in group.contacts:
            cursor.execute('''
                INSERT INTO group_members (group_id, phone_number, contact_name)
                VALUES (?, ?, ?)
            ''', (group_id, contact.phone_number, contact.name))

        conn.commit()

        return {"status": "success", "message": "Group updated successfully"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating group: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if conn:
            conn.close()

@app.delete("/api/groups/{group_name}")
async def delete_group(group_name: str):
    """Delete a contact group"""
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute('DELETE FROM contact_groups WHERE name = ?', (group_name,))
        conn.commit()
        conn.close()
        
        return {"status": "success", "message": "Group deleted"}
        
    except Exception as e:
        logger.error(f"Error deleting group: {e}")
        raise HTTPException(status_code=500, detail=str(e))

# ... rest of your code including hangup_call stays the same
@app.post("/api/calls/{call_id}/hangup")
async def hangup_call(call_id: str):
    """Cancel a queued call, or hang up a call that is dialling/ringing/connected."""
    try:
        logger.info(f"Hangup requested for call_id: {call_id}")
        row = get_call_row(call_id)

        # A queued call has not reached Asterisk yet: cancelling it is enough,
        # dispatch_call() sees the status change and never dials it.
        if row is not None and row["status"] == "queued":
            finalize_call(call_id, "cancelled", error="cancelled by user")
            return {"status": "success", "message": "Queued call cancelled"}

        # 1. Remove the call file so Asterisk does not dial (or retry) it.
        deleted_file = False
        try:
            for filename in os.listdir(ASTERISK_SPOOL):
                if call_id in filename:
                    os.remove(os.path.join(ASTERISK_SPOOL, filename))
                    logger.info(f"Deleted call file: {filename}")
                    deleted_file = True
        except Exception as e:
            logger.warning(f"Could not delete call file: {e}")

        # 2. Hang up the live channel. Calls from this add-on carry the call_id
        #    as their accountcode, so we hang up exactly this call.
        #    concise format: Channel!Context!Exten!Prio!State!App!Data!CallerID!Accountcode!...
        result = await asyncio.to_thread(
            subprocess.run, ['asterisk', '-rx', 'core show channels concise'],
            capture_output=True, text=True, check=False, timeout=10,
        )
        channels = [line.split('!') for line in result.stdout.split('\n') if line.strip()]
        channel = next((p[0] for p in channels if len(p) > 8 and p[8] == call_id), None)
        if channel is None:
            # Legacy call without an accountcode: only act when the choice is
            # unambiguous, never hang up some other caller's call.
            candidates = [p[0] for p in channels
                          if len(p) > 1 and p[1] == 'outbound-playback' and len(p) > 8 and not p[8]]
            if len(candidates) == 1:
                channel = candidates[0]

        if channel:
            hangup_result = await asyncio.to_thread(
                subprocess.run, ['asterisk', '-rx', f'channel request hangup {channel}'],
                capture_output=True, text=True, check=False, timeout=10,
            )
            logger.info(f"Hangup {channel}: {hangup_result.stdout.strip()}")

        # 3. Record the outcome (fires phone_system_call_ended with result
        #    "cancelled"). A CDR that arrives afterwards is ignored.
        finalize_call(call_id, "cancelled", error="hung up by user")

        if deleted_file or channel:
            return {"status": "success", "message": "Call hangup requested"}
        return {"status": "error", "message": "Call not found or already ended"}

    except Exception as e:
        logger.error(f"Error hanging up call: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# RECORDINGS MANAGEMENT ENDPOINTS
# ============================================================================

@app.get("/api/recordings")
async def list_recordings():
    try:
        recordings = []
        recordings_dir = Path(ASTERISK_SOUNDS)
        
        if recordings_dir.exists():
            for file in recordings_dir.glob('*'):
                if file.is_file() and file.suffix.lower() in ['.wav', '.gsm', '.mp3', '.ulaw']:
                    stat = file.stat()
                    recordings.append({
                        "filename": file.name,
                        "display_name": file.stem,
                        "size": stat.st_size,
                        "size_mb": round(stat.st_size / 1024 / 1024, 2),
                        "format": file.suffix[1:].upper(),
                        "created": datetime.fromtimestamp(stat.st_ctime).isoformat()
                    })
        
        # Sort by creation date, newest first
        recordings.sort(key=lambda x: x['created'], reverse=True)
        
        return {"recordings": recordings}
        
    except Exception as e:
        logger.error(f"Error listing recordings: {e}")
        raise HTTPException(status_code=500, detail=str(e))

# Call Records API with clear from/to formatting
@app.get("/api/call_records")
async def get_call_records(limit: int = 50, call_type: str = None, direction: str = None):
    """Get call records with optional filtering and clear from/to display"""
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()

        query = """
            SELECT id, uniqueid, caller_id, source_number, destination_number,
                   context, channel, extension, call_type, direction,
                   start_time, answer_time, end_time, duration, billsec,
                   disposition, broadcast_id, created_at, amd_status
            FROM call_records
        """
        conditions = []
        params = []

        if call_type:
            conditions.append("call_type = ?")
            params.append(call_type)

        if direction:
            conditions.append("direction = ?")
            params.append(direction)

        if conditions:
            query += " WHERE " + " AND ".join(conditions)

        query += " ORDER BY start_time DESC LIMIT ?"
        params.append(limit)

        c.execute(query, params)
        rows = c.fetchall()
        conn.close()

        results = []
        for row in rows:
            (id_, uniqueid, caller_id, source_number, destination_number,
             context, channel, extension, call_type_, direction_,
             start_time, answer_time, end_time, duration, billsec,
             disposition, broadcast_id, created_at, amd_status) = row

            # Format the from/to display based on call direction
            if direction_ == "inbound":
                # Inbound: caller → DID (system)
                from_display = source_number or caller_id or "Unknown"
                to_display = destination_number or "System"
                summary = f"📞 {from_display} → {to_display}"
                if extension:
                    summary += f" ({extension})"
            elif direction_ == "outbound":
                # Outbound: system (caller_id) → destination
                from_display = caller_id or "System"
                to_display = destination_number or "Unknown"
                summary = f"📤 {from_display} → {to_display}"
            elif direction_ == "internal":
                # Internal: extension → extension
                from_display = source_number or "Internal"
                to_display = destination_number or extension or "Unknown"
                summary = f"🔄 {from_display} → {to_display}"
            else:
                from_display = source_number or caller_id or "Unknown"
                to_display = destination_number or "Unknown"
                summary = f"{from_display} → {to_display}"

            # Add disposition indicator - enhanced with AMD detection
            if disposition == "ANSWERED":
                if amd_status == "HUMAN":
                    status_icon = "👤"
                    answer_type = "Human Answered"
                elif amd_status == "MACHINE":
                    status_icon = "📠"
                    answer_type = "Voicemail/Machine"
                elif amd_status == "NOTSURE":
                    status_icon = "❓"
                    answer_type = "Uncertain"
                else:
                    status_icon = "✅"
                    answer_type = "Answered"
            elif disposition == "NO ANSWER":
                status_icon = "📵"
                answer_type = "No Answer"
            elif disposition == "BUSY":
                status_icon = "🔴"
                answer_type = "Busy"
            elif disposition == "FAILED":
                status_icon = "❌"
                answer_type = "Failed"
            else:
                status_icon = "❓"
                answer_type = disposition or "Unknown"

            results.append({
                "id": id_,
                "uniqueid": uniqueid,
                "summary": f"{status_icon} {summary}",
                "from": from_display,
                "to": to_display,
                "caller_id": caller_id,
                "direction": direction_,
                "call_type": call_type_,
                "context": context,
                "extension": extension,
                "start_time": start_time,
                "answer_time": answer_time,
                "end_time": end_time,
                "duration": duration,
                "talk_time": billsec,
                "disposition": disposition,
                "status_icon": status_icon,
                "broadcast_id": broadcast_id,
                "amd_status": amd_status,
                "answer_type": answer_type
            })

        return {"calls": results, "total": len(results)}

    except Exception as e:
        logger.error(f"Error fetching call records: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/recordings/upload")
async def upload_recording(file: UploadFile = File(...)):
    try:
        allowed_extensions = ['.wav', '.mp3', '.gsm']
        file_ext = Path(file.filename).suffix.lower()
        
        if file_ext not in allowed_extensions:
            raise HTTPException(
                status_code=400, 
                detail=f"Invalid file type. Allowed: WAV, MP3, GSM"
            )
        
        # Generate safe filename - replace spaces with underscores
        base_name = Path(file.filename).stem.replace(' ', '_')
        safe_filename = f"{base_name}_{uuid.uuid4().hex[:8]}{file_ext}"
        
        # Save to Asterisk sounds directory
        file_path = os.path.join(ASTERISK_SOUNDS, safe_filename)
        
        # Save uploaded file
        async with aiofiles.open(file_path, 'wb') as f:
            content = await file.read()
            await f.write(content)
        
        # Convert to Asterisk-compatible format (8kHz, 16-bit signed WAV)
        if file_ext in ['.mp3', '.wav']:
            output_path = file_path.replace(file_ext, '_temp.wav')
            result = subprocess.run(
                ['sox', file_path, '-r', '8000', '-c', '1', '-b', '16', '-e', 'signed-integer', output_path],
                capture_output=True,
                check=False,
                timeout=30
            )
            if result.returncode == 0:
                os.remove(file_path)
                os.rename(output_path, file_path.replace(file_ext, '.wav'))
                safe_filename = safe_filename.replace(file_ext, '.wav')
                file_path = file_path.replace(file_ext, '.wav')
            else:
                logger.error(f"Audio conversion failed: {result.stderr}")
                raise HTTPException(status_code=500, detail="Audio conversion failed")
        
        # Set ownership
        subprocess.run(['chown', 'asterisk:asterisk', file_path], check=False)
        
        logger.info(f"✓ Recording uploaded: {safe_filename}")
        
        return {
            "status": "success",
            "filename": safe_filename,
            "message": "Recording uploaded and converted successfully"
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error uploading recording: {e}")
        raise HTTPException(status_code=500, detail=str(e))
@app.post("/api/recordings/rename")
async def rename_recording(old_name: str, new_name: str):
    try:
        old_path = safe_recording_path(old_name)

        # Replace spaces with underscores
        new_name = new_name.replace(' ', '_')

        # Keep the same extension
        extension = Path(old_name).suffix
        if not new_name.endswith(extension):
            new_name += extension

        # Validate the destination name too (blocks traversal via new_name)
        new_path = safe_recording_path(new_name)

        if not os.path.exists(old_path):
            raise HTTPException(status_code=404, detail="Recording not found")
        
        if os.path.exists(new_path):
            raise HTTPException(status_code=400, detail="A recording with that name already exists")
        
        os.rename(old_path, new_path)
        logger.info(f"Recording renamed: {old_name} -> {new_name}")
        
        return {"status": "success", "new_name": new_name}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error renaming recording: {e}")
        raise HTTPException(status_code=500, detail=str(e))
@app.delete("/api/recordings/{filename}")
async def delete_recording(filename: str):
    try:
        file_path = safe_recording_path(filename)

        if not os.path.exists(file_path):
            raise HTTPException(status_code=404, detail="Recording not found")

        os.remove(file_path)
        logger.info(f"Recording deleted: {filename}")
        
        return {"status": "success", "message": "Recording deleted"}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting recording: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/recordings/play/{filename}")
async def play_recording(filename: str, request: Request):
    """Stream a recording file"""
    try:
        file_path = safe_recording_path(filename)

        if not os.path.exists(file_path):
            raise HTTPException(status_code=404, detail="Recording not found")
        
        # Get file size
        file_size = os.path.getsize(file_path)
        
        if file_size < 100:
            raise HTTPException(status_code=400, detail="Recording file is empty or corrupted")
        
        # Parse range header for streaming
        range_header = request.headers.get("range")
        
        if range_header:
            # Handle range requests for audio streaming
            range_match = range_header.replace("bytes=", "").split("-")
            start = int(range_match[0]) if range_match[0] else 0
            end = int(range_match[1]) if len(range_match) > 1 and range_match[1] else file_size - 1
            
            chunk_size = end - start + 1
            
            def iterfile():
                with open(file_path, "rb") as f:
                    f.seek(start)
                    yield f.read(chunk_size)
            
            headers = {
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Accept-Ranges": "bytes",
                "Content-Length": str(chunk_size),
                "Content-Type": "audio/wav",
            }
            
            return StreamingResponse(iterfile(), status_code=206, headers=headers)

        # No range header - send entire file
        return FileResponse(
            file_path,
            media_type="audio/wav",
            headers={
                "Accept-Ranges": "bytes",
                "Content-Length": str(file_size)
            }
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error playing recording: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/recordings/download/{filename}")
async def download_recording(filename: str):
    """Download a recording file"""
    try:
        file_path = safe_recording_path(filename)

        if not os.path.exists(file_path):
            raise HTTPException(status_code=404, detail="Recording not found")

        file_size = os.path.getsize(file_path)

        if file_size < 100:
            raise HTTPException(status_code=400, detail="Recording file is empty or corrupted")

        # Determine media type based on file extension
        ext = os.path.splitext(filename)[1].lower()
        media_types = {
            '.wav': 'audio/wav',
            '.mp3': 'audio/mpeg',
            '.gsm': 'audio/x-gsm',
            '.ulaw': 'audio/basic'
        }
        media_type = media_types.get(ext, 'application/octet-stream')

        return FileResponse(
            file_path,
            media_type=media_type,
            filename=filename,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Length": str(file_size)
            }
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error downloading recording: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/recordings/register")
async def register_recording(filename: str, recording_id: str):
    """Register a recording created via phone system"""
    try:
        file_path = safe_recording_path(filename)

        # Wait for file to be written
        import time
        for i in range(10):
            if os.path.exists(file_path):
                break
            time.sleep(0.5)
        
        if not os.path.exists(file_path):
            logger.warning(f"Recording file not found: {file_path}")
            return {"status": "pending", "message": "Recording will be available shortly"}
        
        # Ensure file is not empty
        file_size = os.path.getsize(file_path)
        if file_size == 0:
            logger.error(f"Recording file is empty: {file_path}")
            return {"status": "error", "message": "Recording file is empty"}
        
        # Get file info
        created_time = datetime.fromtimestamp(os.path.getctime(file_path))
        
        logger.info(f"✓ Registered recording: {filename} (ID: {recording_id}, Size: {file_size} bytes)")
        
        return {
            "status": "success",
            "filename": filename,
            "recording_id": recording_id,
            "size": file_size,
            "created": created_time.isoformat()
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error registering recording: {e}")
        return {"status": "error", "message": str(e)}

# ============================================================================
# SCHEDULED CALLS ENDPOINTS
# ============================================================================

@app.get("/api/scheduled")
async def get_scheduled_calls():
    """Get all scheduled calls"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT id, name, phone_number, group_name, message, tts_text,
                   recording_file, caller_id, scheduled_time, repeat_type,
                   repeat_days, enabled, last_run, next_run, status, created_at,
                   is_broadcast, concurrent_calls, pre_message_delay, max_ring_time
            FROM scheduled_calls
            ORDER BY scheduled_time ASC
        ''')
        rows = cursor.fetchall()
        conn.close()

        scheduled = []
        for row in rows:
            scheduled.append({
                "id": row[0],
                "name": row[1],
                "phone_number": row[2],
                "group_name": row[3],
                "message": row[4],
                "tts_text": row[5],
                "recording_file": row[6],
                "caller_id": row[7],
                "scheduled_time": row[8],
                "repeat_type": row[9],
                "repeat_days": row[10],
                "enabled": bool(row[11]),
                "last_run": row[12],
                "next_run": row[13],
                "status": row[14],
                "created_at": row[15],
                "is_broadcast": row[16] if len(row) > 16 else 0,
                "concurrent_calls": row[17] if len(row) > 17 else 5,
                "pre_message_delay": row[18] if len(row) > 18 else 1,
                "max_ring_time": row[19] if len(row) > 19 else 45
            })

        return {"scheduled": scheduled}

    except Exception as e:
        logger.error(f"Error getting scheduled calls: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/scheduled")
async def create_scheduled_call(schedule: ScheduledCall):
    """Create a new scheduled call"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute('''
            INSERT INTO scheduled_calls
            (name, phone_number, group_name, message, tts_text, recording_file,
             caller_id, scheduled_time, repeat_type, repeat_days, enabled, status, next_run,
             is_broadcast, concurrent_calls, pre_message_delay, max_ring_time)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)
        ''', (
            schedule.name,
            schedule.phone_number,
            schedule.group_name,
            schedule.message,
            schedule.tts_text,
            schedule.recording_file,
            schedule.caller_id,
            schedule.scheduled_time,
            schedule.repeat_type,
            schedule.repeat_days,
            1 if schedule.enabled else 0,
            schedule.scheduled_time,
            1 if schedule.is_broadcast else 0,
            schedule.concurrent_calls,
            schedule.pre_message_delay,
            schedule.max_ring_time
        ))

        schedule_id = cursor.lastrowid
        conn.commit()
        conn.close()

        logger.info(f"✅ Scheduled {'broadcast' if schedule.is_broadcast else 'call'} created: {schedule.name} for {schedule.scheduled_time}")
        return {
            "status": "success",
            "id": schedule_id,
            "name": schedule.name,
            "scheduled_time": schedule.scheduled_time,
            "is_broadcast": schedule.is_broadcast
        }

    except Exception as e:
        logger.error(f"Error creating scheduled call: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/scheduled/{schedule_id}")
async def get_scheduled_call(schedule_id: int):
    """Get a specific scheduled call"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT id, name, phone_number, group_name, message, tts_text,
                   recording_file, caller_id, scheduled_time, repeat_type,
                   repeat_days, enabled, last_run, next_run, status, created_at
            FROM scheduled_calls
            WHERE id = ?
        ''', (schedule_id,))
        row = cursor.fetchone()
        conn.close()

        if not row:
            raise HTTPException(status_code=404, detail="Scheduled call not found")

        return {
            "id": row[0],
            "name": row[1],
            "phone_number": row[2],
            "group_name": row[3],
            "message": row[4],
            "tts_text": row[5],
            "recording_file": row[6],
            "caller_id": row[7],
            "scheduled_time": row[8],
            "repeat_type": row[9],
            "repeat_days": row[10],
            "enabled": bool(row[11]),
            "last_run": row[12],
            "next_run": row[13],
            "status": row[14],
            "created_at": row[15]
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting scheduled call: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/scheduled/{schedule_id}")
async def update_scheduled_call(schedule_id: int, schedule: ScheduledCall):
    """Update a scheduled call"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute('''
            UPDATE scheduled_calls
            SET name = ?, phone_number = ?, group_name = ?, message = ?,
                tts_text = ?, recording_file = ?, caller_id = ?, scheduled_time = ?,
                repeat_type = ?, repeat_days = ?, enabled = ?, next_run = ?,
                status = CASE WHEN status = 'completed' THEN 'pending' ELSE status END
            WHERE id = ?
        ''', (
            schedule.name,
            schedule.phone_number,
            schedule.group_name,
            schedule.message,
            schedule.tts_text,
            schedule.recording_file,
            schedule.caller_id,
            schedule.scheduled_time,
            schedule.repeat_type,
            schedule.repeat_days,
            1 if schedule.enabled else 0,
            schedule.scheduled_time,
            schedule_id
        ))

        if cursor.rowcount == 0:
            conn.close()
            raise HTTPException(status_code=404, detail="Scheduled call not found")

        conn.commit()
        conn.close()

        logger.info(f"✅ Scheduled call updated: {schedule.name}")
        return {"status": "success", "id": schedule_id}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating scheduled call: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/scheduled/{schedule_id}")
async def delete_scheduled_call(schedule_id: int):
    """Delete a scheduled call"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute('DELETE FROM scheduled_calls WHERE id = ?', (schedule_id,))

        if cursor.rowcount == 0:
            conn.close()
            raise HTTPException(status_code=404, detail="Scheduled call not found")

        conn.commit()
        conn.close()

        logger.info(f"✅ Scheduled call deleted: {schedule_id}")
        return {"status": "success", "id": schedule_id}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting scheduled call: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/scheduled/{schedule_id}/toggle")
async def toggle_scheduled_call(schedule_id: int):
    """Enable/disable a scheduled call"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute('''
            UPDATE scheduled_calls
            SET enabled = CASE WHEN enabled = 1 THEN 0 ELSE 1 END
            WHERE id = ?
        ''', (schedule_id,))

        if cursor.rowcount == 0:
            conn.close()
            raise HTTPException(status_code=404, detail="Scheduled call not found")

        # Get new status
        cursor.execute('SELECT enabled FROM scheduled_calls WHERE id = ?', (schedule_id,))
        enabled = cursor.fetchone()[0]

        conn.commit()
        conn.close()

        return {"status": "success", "id": schedule_id, "enabled": bool(enabled)}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error toggling scheduled call: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# SETTINGS ENDPOINTS
# ============================================================================

@app.get("/api/settings")
async def get_all_settings():
    """Get all system settings"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT key, value, updated_at FROM settings')
        rows = cursor.fetchall()
        conn.close()

        settings = {row[0]: {"value": row[1], "updated_at": row[2]} for row in rows}
        return {"settings": settings}

    except Exception as e:
        logger.error(f"Error getting settings: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# CALL SETTINGS ENDPOINTS
# ============================================================================

@app.get("/api/settings/call")
async def get_call_settings():
    """Get call settings including AMD and default caller ID"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # Get AMD enabled setting
        cursor.execute('SELECT value FROM settings WHERE key = ?', ('amd_enabled',))
        amd_row = cursor.fetchone()
        amd_enabled = amd_row[0].lower() == 'true' if amd_row else True  # Default to True

        cursor.execute('SELECT value FROM settings WHERE key = ?', ('voicemail_leave_message',))
        vm_row = cursor.fetchone()
        voicemail_leave_message = vm_row[0].lower() == 'true' if vm_row else True  # Default to True

        # Get default caller ID from DIDs
        cursor.execute('SELECT phone_number FROM dids WHERE is_default = 1 LIMIT 1')
        did_row = cursor.fetchone()
        default_caller_id = did_row[0] if did_row else None

        conn.close()

        return {
            "amd_enabled": amd_enabled,
            "voicemail_leave_message": voicemail_leave_message,
            "default_caller_id": default_caller_id,
            # Read-only defaults from the add-on Configuration tab; the
            # dashboard pre-fills its call/broadcast forms with these.
            "call_timing": CALL_TIMING,
            "max_concurrent_calls": MAX_CONCURRENT_CALLS,
        }

    except Exception as e:
        logger.error(f"Error getting call settings: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/settings/call")
async def update_call_settings(request: dict):
    """Update call settings"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # Update AMD setting if provided
        if 'amd_enabled' in request:
            amd_value = 'true' if request['amd_enabled'] else 'false'
            cursor.execute('''
                INSERT INTO settings (key, value, updated_at)
                VALUES ('amd_enabled', ?, datetime('now','localtime'))
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = datetime('now','localtime')
            ''', (amd_value,))
            logger.info(f"✅ AMD enabled set to: {amd_value}")

        # Update "leave message on voicemail" setting if provided
        if 'voicemail_leave_message' in request:
            vm_value = 'true' if request['voicemail_leave_message'] else 'false'
            cursor.execute('''
                INSERT INTO settings (key, value, updated_at)
                VALUES ('voicemail_leave_message', ?, datetime('now','localtime'))
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = datetime('now','localtime')
            ''', (vm_value,))
            logger.info(f"✅ Leave message on voicemail set to: {vm_value}")

        conn.commit()
        conn.close()

        return {"status": "success"}

    except Exception as e:
        logger.error(f"Error updating call settings: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/settings/{key}")
async def get_setting(key: str):
    """Get a specific setting"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT value, updated_at FROM settings WHERE key = ?', (key,))
        row = cursor.fetchone()
        conn.close()

        if not row:
            raise HTTPException(status_code=404, detail=f"Setting '{key}' not found")

        return {"key": key, "value": row[0], "updated_at": row[1]}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting setting {key}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/settings/{key}")
async def update_setting(key: str, request: dict):
    """Update a setting"""
    try:
        value = request.get("value")
        if value is None:
            raise HTTPException(status_code=400, detail="Value is required")

        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute('''
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, ?, datetime('now','localtime'))
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = datetime('now','localtime')
        ''', (key, str(value)))

        conn.commit()
        conn.close()

        logger.info(f"✅ Setting updated: {key} = {value}")
        return {"status": "success", "key": key, "value": value}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating setting {key}: {e}")
        raise HTTPException(status_code=500, detail=str(e))





def is_voicemail_message_enabled():
    """When AMD detects voicemail: True = wait for the beep and leave the message, False = hang up."""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT value FROM settings WHERE key = ?', ('voicemail_leave_message',))
        row = cursor.fetchone()
        conn.close()
        if row:
            return row[0].lower() == 'true'
        return True  # Default: leave the message
    except Exception:
        return True


def is_amd_enabled():
    """Check if AMD is enabled in settings"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT value FROM settings WHERE key = ?', ('amd_enabled',))
        row = cursor.fetchone()
        conn.close()
        if row:
            return row[0].lower() == 'true'
        return True  # Default to enabled
    except Exception:
        return True  # Default to enabled on error


# ============================================================================
# DID MANAGEMENT ENDPOINTS
# ============================================================================

@app.get("/api/dids")
async def list_dids():
    """Get all DIDs"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT id, phone_number, name, description, is_default, created_at FROM dids ORDER BY is_default DESC, name ASC')
        rows = cursor.fetchall()
        conn.close()

        dids = []
        for row in rows:
            dids.append({
                "id": row[0],
                "phone_number": row[1],
                "name": row[2],
                "description": row[3],
                "is_default": bool(row[4]),
                "created_at": row[5]
            })

        return {"dids": dids}

    except Exception as e:
        logger.error(f"Error listing DIDs: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/dids")
async def add_did(request: dict):
    """Add a new DID"""
    try:
        phone_number = request.get("phone_number", "").strip()
        name = request.get("name", "").strip()
        description = request.get("description", "").strip()
        is_default = request.get("is_default", False)

        if not phone_number:
            raise HTTPException(status_code=400, detail="Phone number is required")

        conn = get_db_connection()
        cursor = conn.cursor()

        # If this is set as default, unset other defaults first
        if is_default:
            cursor.execute('UPDATE dids SET is_default = 0')

        cursor.execute('''
            INSERT INTO dids (phone_number, name, description, is_default)
            VALUES (?, ?, ?, ?)
        ''', (phone_number, name or None, description or None, 1 if is_default else 0))

        did_id = cursor.lastrowid
        conn.commit()
        conn.close()

        logger.info(f"✅ DID added: {phone_number} ({name})")
        return {"status": "success", "id": did_id, "phone_number": phone_number}

    except sqlite3.IntegrityError:
        raise HTTPException(status_code=400, detail="This phone number already exists")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error adding DID: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/dids/{did_id}")
async def update_did(did_id: int, request: dict):
    """Update a DID"""
    try:
        phone_number = request.get("phone_number", "").strip()
        name = request.get("name", "").strip()
        description = request.get("description", "").strip()
        is_default = request.get("is_default", False)

        if not phone_number:
            raise HTTPException(status_code=400, detail="Phone number is required")

        conn = get_db_connection()
        cursor = conn.cursor()

        # If this is set as default, unset other defaults first
        if is_default:
            cursor.execute('UPDATE dids SET is_default = 0')

        cursor.execute('''
            UPDATE dids SET phone_number = ?, name = ?, description = ?, is_default = ?
            WHERE id = ?
        ''', (phone_number, name or None, description or None, 1 if is_default else 0, did_id))

        if cursor.rowcount == 0:
            conn.close()
            raise HTTPException(status_code=404, detail="DID not found")

        conn.commit()
        conn.close()

        logger.info(f"✅ DID updated: {phone_number}")
        return {"status": "success", "id": did_id}

    except sqlite3.IntegrityError:
        raise HTTPException(status_code=400, detail="This phone number already exists")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating DID: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/dids/{did_id}")
async def delete_did(did_id: int):
    """Delete a DID"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute('DELETE FROM dids WHERE id = ?', (did_id,))

        if cursor.rowcount == 0:
            conn.close()
            raise HTTPException(status_code=404, detail="DID not found")

        conn.commit()
        conn.close()

        logger.info(f"✅ DID deleted: {did_id}")
        return {"status": "success"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting DID: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/dids/{did_id}/set-default")
async def set_default_did(did_id: int):
    """Set a DID as the default"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # Unset all defaults
        cursor.execute('UPDATE dids SET is_default = 0')

        # Set this one as default
        cursor.execute('UPDATE dids SET is_default = 1 WHERE id = ?', (did_id,))

        if cursor.rowcount == 0:
            conn.close()
            raise HTTPException(status_code=404, detail="DID not found")

        conn.commit()
        conn.close()

        logger.info(f"✅ Default DID set: {did_id}")
        return {"status": "success"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error setting default DID: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# SIP TRUNK STATUS
# ============================================================================

@app.get("/api/sip/status")
async def get_sip_status():
    """Get SIP trunk registration status"""
    try:
        # Check SIP registrations using Asterisk CLI
        result = subprocess.run(
            ['asterisk', '-rx', 'sip show registry'],
            capture_output=True,
            text=True,
            timeout=10
        )

        registrations = []
        lines = result.stdout.strip().split('\n')

        for line in lines:
            if 'trunk' in line.lower() or 'sip.' in line.lower() or ':5060' in line:
                parts = line.split()
                if len(parts) >= 5:
                    registrations.append({
                        "host": parts[0] if parts else "Unknown",
                        "username": parts[2] if len(parts) > 2 else "Unknown",
                        "state": parts[-1] if parts else "Unknown"
                    })

        # Check SIP peers
        result_peers = subprocess.run(
            ['asterisk', '-rx', 'sip show peers'],
            capture_output=True,
            text=True,
            timeout=10
        )

        peers = []
        peer_lines = result_peers.stdout.strip().split('\n')
        for line in peer_lines:
            if 'trunk_main' in line.lower():
                parts = line.split()
                if len(parts) >= 3:
                    peers.append({
                        "name": parts[0],
                        "host": parts[1] if len(parts) > 1 else "Unknown",
                        "status": parts[-1] if parts else "Unknown"
                    })

        # Determine overall status
        is_registered = any('Registered' in str(r.get('state', '')) for r in registrations)
        is_reachable = any('OK' in str(p.get('status', '')) for p in peers)

        return {
            "status": "connected" if is_registered else "disconnected",
            "registered": is_registered,
            "reachable": is_reachable,
            "registrations": registrations,
            "peers": peers,
            "raw_registry": result.stdout,
            "raw_peers": result_peers.stdout
        }

    except subprocess.TimeoutExpired:
        logger.error("Asterisk CLI timed out")
        return {"status": "error", "message": "Asterisk not responding"}
    except Exception as e:
        logger.error(f"Error getting SIP status: {e}")
        return {"status": "error", "message": str(e)}


# Cached so Home Assistant sensors polling /api/status don't hammer the CLI.
_sip_status_cache = {"at": 0.0, "value": None}


def _query_sip_registration() -> dict:
    """Blocking: ask Asterisk whether the SIP trunk is registered and reachable."""
    registry = subprocess.run(['asterisk', '-rx', 'sip show registry'],
                              capture_output=True, text=True, timeout=10).stdout
    peers = subprocess.run(['asterisk', '-rx', 'sip show peer trunk_main'],
                           capture_output=True, text=True, timeout=10).stdout
    trunk_configured = bool((OPTIONS.get("sip_trunk") or {}).get("enabled"))
    registered = "Registered" in registry
    status_line = next((l for l in peers.splitlines() if l.strip().startswith("Status")), "")
    return {
        "configured": trunk_configured,
        "registered": registered,
        "reachable": "OK" in status_line,
        "peer_status": status_line.split(":", 1)[1].strip() if ":" in status_line else None,
    }


async def get_cached_sip_registration(max_age: float = 10.0) -> dict:
    now = datetime.now().timestamp()
    if _sip_status_cache["value"] is None or now - _sip_status_cache["at"] > max_age:
        try:
            _sip_status_cache["value"] = await asyncio.to_thread(_query_sip_registration)
        except Exception as e:
            logger.warning(f"SIP status check failed: {e}")
            _sip_status_cache["value"] = {"configured": None, "registered": False,
                                          "reachable": False, "peer_status": None,
                                          "error": str(e)}
        _sip_status_cache["at"] = now
    return _sip_status_cache["value"]


@app.get("/api/status")
async def get_system_status():
    """One-call summary for the Home Assistant sensors.

    sip:   trunk registration/reachability
    calls: active/queued counts and the configured limit
    last_call: the most recently finished call (same fields as the
               phone_system_call_ended event), or null
    """
    sip = await get_cached_sip_registration()
    conn = get_db()
    try:
        last = conn.execute('''
            SELECT * FROM call_history
            WHERE ended_at IS NOT NULL AND result IS NOT NULL
            ORDER BY ended_at DESC, id DESC LIMIT 1
        ''').fetchone()
    finally:
        conn.close()
    return {
        "version": ADDON_VERSION,
        "sip": sip,
        "calls": {
            "active": count_active_calls(),
            "queued": count_queued_calls(),
            "max_concurrent": MAX_CONCURRENT_CALLS,
        },
        "last_call": call_event_payload(last) if last is not None else None,
        "call_timing": CALL_TIMING,
        "timezone": os.environ.get("TZ") or "UTC",
    }


@app.post("/api/sip/reload")
async def reload_sip():
    """Reload SIP configuration to re-register trunks"""
    try:
        # Reload SIP module
        result = subprocess.run(
            ['asterisk', '-rx', 'sip reload'],
            capture_output=True,
            text=True,
            timeout=30
        )

        logger.info("🔄 SIP configuration reloaded")

        # Wait a moment for registration
        await asyncio.sleep(3)

        # Check new status
        status = await get_sip_status()

        return {
            "status": "success",
            "message": "SIP configuration reloaded",
            "sip_status": status
        }

    except Exception as e:
        logger.error(f"Error reloading SIP: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# BACKUP AND RESTORE
# ============================================================================

@app.get("/api/backup")
async def create_backup():
    """Export entire system configuration as a downloadable JSON backup"""
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        backup_data = {
            "version": "1.0",
            "created_at": datetime.now().isoformat(),
            "tables": {}
        }

        # List of tables to backup
        tables_to_backup = [
            "call_history",
            "broadcasts",
            "contact_groups",
            "group_members",
            "scheduled_calls",
            "dids",
            "settings",
            "broadcast_callbacks"
        ]

        for table in tables_to_backup:
            try:
                cursor.execute(f"SELECT * FROM {table}")
                rows = cursor.fetchall()
                backup_data["tables"][table] = [dict(row) for row in rows]
                logger.info(f"📦 Backed up {len(rows)} rows from {table}")
            except sqlite3.OperationalError as e:
                logger.warning(f"Table {table} not found or error: {e}")
                backup_data["tables"][table] = []

        conn.close()

        # Convert to JSON
        backup_json = json.dumps(backup_data, indent=2, default=str)

        # Create filename with timestamp
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"phone_system_backup_{timestamp}.json"

        logger.info(f"✅ Backup created: {filename}")

        return Response(
            content=backup_json,
            media_type="application/json",
            headers={
                "Content-Disposition": f"attachment; filename={filename}"
            }
        )

    except Exception as e:
        logger.error(f"Error creating backup: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/restore")
async def restore_backup(file: UploadFile = File(...)):
    """Restore system configuration from a backup file"""
    try:
        # Read and parse the backup file
        content = await file.read()
        try:
            backup_data = json.loads(content.decode('utf-8'))
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Invalid backup file format")

        # Validate backup structure
        if "version" not in backup_data or "tables" not in backup_data:
            raise HTTPException(status_code=400, detail="Invalid backup file structure")

        # Only these tables may ever be written by a restore. Table and column
        # names cannot be parameterized in SQL, so they MUST be validated against
        # a hardcoded whitelist / the live schema before interpolation - a
        # crafted backup could otherwise inject arbitrary SQL via the names.
        ALLOWED_TABLES = {
            "call_history", "broadcasts", "contact_groups", "group_members",
            "scheduled_calls", "dids", "settings", "broadcast_callbacks",
        }

        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()

        # Validate the ENTIRE payload before touching any data - a malformed or
        # hostile table name must not leave the DB half-wiped.
        for table_name in backup_data["tables"].keys():
            if table_name not in ALLOWED_TABLES:
                conn.close()
                raise HTTPException(
                    status_code=400,
                    detail=f"Backup contains unknown table: {table_name}"
                )

        restored_counts = {}

        try:
            # Restore each table (single transaction - rolls back on failure)
            for table_name, rows in backup_data["tables"].items():
                if not rows:
                    restored_counts[table_name] = 0
                    continue

                # Determine the real columns of the target table and only accept
                # backup keys that match them exactly.
                cursor.execute(f"PRAGMA table_info({table_name})")
                real_columns = {info[1] for info in cursor.fetchall()}
                columns = [c for c in rows[0].keys() if c in real_columns]
                if not columns:
                    logger.warning(f"No valid columns for table {table_name}; skipping")
                    restored_counts[table_name] = 0
                    continue

                # Clear existing data (except for some tables we want to merge)
                if table_name not in ["call_history"]:  # Don't clear call history
                    cursor.execute(f"DELETE FROM {table_name}")

                # Identifiers are now whitelist/schema-validated - safe to quote.
                placeholders = ",".join(["?" for _ in columns])
                column_names = ",".join(f'"{c}"' for c in columns)

                for row in rows:
                    values = [row.get(col) for col in columns]
                    try:
                        cursor.execute(
                            f'INSERT OR REPLACE INTO {table_name} ({column_names}) VALUES ({placeholders})',
                            values
                        )
                    except sqlite3.Error as e:
                        logger.warning(f"Error inserting row into {table_name}: {e}")

                restored_counts[table_name] = len(rows)
                logger.info(f"📥 Restored {len(rows)} rows to {table_name}")

            conn.commit()
        except Exception:
            conn.rollback()
            conn.close()
            raise
        conn.close()

        logger.info(f"✅ Backup restored successfully from {file.filename}")

        return {
            "status": "success",
            "message": "Backup restored successfully",
            "restored": restored_counts,
            "backup_date": backup_data.get("created_at", "Unknown")
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error restoring backup: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# SECURITY ENDPOINTS
# ============================================================================

@app.get("/api/security/status")
async def get_security_status():
    """Get fail2ban status and banned IPs"""
    try:
        # Check if fail2ban is running
        result = subprocess.run(
            ['pgrep', '-x', 'fail2ban-server'],
            capture_output=True,
            text=True,
            check=False
        )
        fail2ban_running = result.returncode == 0

        banned_ips = []
        if fail2ban_running:
            # Get banned IPs from fail2ban
            result = subprocess.run(
                ['fail2ban-client', 'status', 'asterisk'],
                capture_output=True,
                text=True,
                check=False
            )
            if result.returncode == 0:
                # Parse banned IPs from output
                for line in result.stdout.split('\n'):
                    if 'Banned IP list:' in line:
                        ips = line.split(':')[1].strip()
                        if ips:
                            banned_ips = [ip.strip() for ip in ips.split()]

        # Get iptables blocked IPs
        result = subprocess.run(
            ['iptables', '-L', 'INPUT', '-n'],
            capture_output=True,
            text=True,
            check=False
        )
        iptables_blocked = []
        if result.returncode == 0:
            for line in result.stdout.split('\n'):
                if 'DROP' in line and 'all' in line:
                    parts = line.split()
                    for part in parts:
                        if '.' in part and part[0].isdigit():
                            iptables_blocked.append(part)
                            break

        return {
            "fail2ban_running": fail2ban_running,
            "banned_ips": banned_ips,
            "iptables_blocked": iptables_blocked,
            "total_blocked": len(set(banned_ips + iptables_blocked))
        }

    except Exception as e:
        logger.error(f"Error getting security status: {e}")
        return {"fail2ban_running": False, "banned_ips": [], "error": str(e)}


@app.post("/api/security/block/{ip}")
async def block_ip(ip: str):
    """Manually block an IP address"""
    try:
        # Validate IP format (basic check)
        import re
        if not re.match(r'^[\d./]+$', ip):
            raise HTTPException(status_code=400, detail="Invalid IP address format")

        # Add to iptables
        result = subprocess.run(
            ['iptables', '-A', 'INPUT', '-s', ip, '-j', 'DROP'],
            capture_output=True,
            text=True,
            check=False
        )

        if result.returncode == 0:
            logger.info(f"🚫 Blocked IP: {ip}")
            return {"status": "success", "message": f"IP {ip} blocked"}
        else:
            raise HTTPException(status_code=500, detail=f"Failed to block IP: {result.stderr}")

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error blocking IP: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/security/unblock/{ip}")
async def unblock_ip(ip: str):
    """Unblock an IP address"""
    try:
        # Remove from iptables
        result = subprocess.run(
            ['iptables', '-D', 'INPUT', '-s', ip, '-j', 'DROP'],
            capture_output=True,
            text=True,
            check=False
        )

        # Also try to unban from fail2ban
        subprocess.run(
            ['fail2ban-client', 'set', 'asterisk', 'unbanip', ip],
            capture_output=True,
            check=False
        )

        logger.info(f"✅ Unblocked IP: {ip}")
        return {"status": "success", "message": f"IP {ip} unblocked"}

    except Exception as e:
        logger.error(f"Error unblocking IP: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/security/attacks")
async def get_recent_attacks():
    """Get recent attack attempts from Asterisk logs"""
    try:
        attacks = []
        log_file = "/var/log/asterisk/messages"

        if os.path.exists(log_file):
            result = subprocess.run(
                ['tail', '-n', '500', log_file],
                capture_output=True,
                text=True,
                check=False
            )

            if result.returncode == 0:
                import re
                # Pattern to match failed auth and registration attempts
                patterns = [
                    (r'Registration from .* failed for \'(\d+\.\d+\.\d+\.\d+)', 'Registration Failed'),
                    (r'Failed to authenticate.*\((\d+\.\d+\.\d+\.\d+)', 'Auth Failed'),
                    (r'Call from .* \((\d+\.\d+\.\d+\.\d+):\d+\) to extension .* rejected', 'Call Rejected'),
                ]

                seen = set()
                for line in result.stdout.split('\n'):
                    for pattern, attack_type in patterns:
                        match = re.search(pattern, line)
                        if match:
                            ip = match.group(1)
                            key = f"{ip}:{attack_type}"
                            if key not in seen:
                                seen.add(key)
                                # Extract timestamp if available
                                time_match = re.match(r'\[([^\]]+)\]', line)
                                timestamp = time_match.group(1) if time_match else "Unknown"
                                attacks.append({
                                    "ip": ip,
                                    "type": attack_type,
                                    "timestamp": timestamp,
                                    "raw": line[:200]
                                })

        # Sort by timestamp (most recent first) and limit
        attacks = attacks[-50:]
        attacks.reverse()

        return {"attacks": attacks, "count": len(attacks)}

    except Exception as e:
        logger.error(f"Error getting attacks: {e}")
        return {"attacks": [], "error": str(e)}


# ============================================================================
# START SERVER
# ============================================================================

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8088, log_level=LOG_LEVEL_NAME)
