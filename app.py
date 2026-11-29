"""
fleetctl - a small web UI for running update commands on your servers over Tailscale (SSH).

Runs on the control box (Rocky Linux). Targets (any common Linux distro) need only an SSH user + this app's public key.
"""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import smtplib
import socket
import sqlite3
import ssl
import struct
import time
from collections import defaultdict, deque
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlsplit

import asyncssh
import uvicorn
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("FLEETCTL_DATA", BASE / "data"))
DB_PATH = DATA / "fleetctl.db"
KEY_PATH = Path(os.environ.get("FLEETCTL_SSH_KEY", DATA / "id_ed25519"))
# Only used to create the first user when the users table is empty.
ADMIN_USER = os.environ.get("FLEETCTL_USER", "admin")
ADMIN_PASS = os.environ.get("FLEETCTL_PASSWORD", "")
SESSION_COOKIE = "fleetctl_session"
SESSION_TTL = int(os.environ.get("FLEETCTL_SESSION_HOURS", "12")) * 3600
LOGIN_MAX_FAILS = 5          # per IP ...
LOGIN_FAIL_WINDOW = 300      # ... per 5 minutes
BIND = os.environ.get("FLEETCTL_BIND", "127.0.0.1")
PORT = int(os.environ.get("FLEETCTL_PORT", "80"))
MAX_PARALLEL = int(os.environ.get("FLEETCTL_PARALLEL", "10"))
CONNECT_TIMEOUT = 15
PING_INTERVAL = int(os.environ.get("FLEETCTL_PING_INTERVAL", "60"))   # seconds between status checks

# Prepended to every script. NEEDRESTART_MODE=l = only *list* services needing restart
# (don't auto-restart FreeSWITCH mid-call on Debian 12+).
PREAMBLE = "export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l\n"

# Remote wrapper: save the script (sent on stdin) to a temp file, then run it with stdin = /dev/null.
# Nobody is there to answer prompts, so anything that asks a question gets EOF immediately
# (instead of hanging, or swallowing the rest of the script as its "answer").
RUNNER = "bash -c " + shlex.quote(
    'f=$(mktemp) && cat > "$f" && bash "$f" < /dev/null; rc=$?; rm -f "$f"; exit $rc')

# Aborts the script (exit 2) if FreeSWITCH has calls up. Hosts without fs_cli pass through.
NO_ACTIVE_CALLS = (
    "if command -v fs_cli >/dev/null; then\n"
    "  calls=$(fs_cli -x 'show calls count' 2>/dev/null | grep -oE '^[0-9]+' | head -n1)\n"
    "  if [ \"${calls:-0}\" -gt 0 ]; then echo \"ABORTED: $calls active call(s) - try again later\"; exit 2; fi\n"
    "  echo \"No active calls - continuing\"\n"
    "fi\n"
)

# FS PBX single-server update, per /var/www/fspbx/documentation/docs/tutorials/03-updates.md.
# NOT for multinode (replicated) pairs - those need the migrate:delete-last-batch dance on the 2nd node.
FSPBX_UPDATE = NO_ACTIVE_CALLS + """set -e
cd /var/www/fspbx
git pull --ff-only
php artisan app:update --no-interaction
php artisan migrate --force --no-interaction
chown -R www-data:www-data /var/www/fspbx
echo "== Pending migrations after update (should be none) =="
php artisan migrate:status --pending --no-interaction || true
echo "FS PBX update complete: $(git log -1 --format='%h %cd' --date=short)"
"""

SEED_COMMANDS = [
    ("Check: active calls", "fs_cli -x 'show calls count'\nfs_cli -x 'show registrations count'", True, 60),
    ("Check: pending updates / reboot required",
     "apt-get update -qq\necho '== Upgradable packages =='\napt list --upgradable 2>/dev/null | tail -n +2\n"
     "if [ -f /var/run/reboot-required ]; then echo '== REBOOT REQUIRED =='; cat /var/run/reboot-required.pkgs 2>/dev/null;"
     " else echo '== No reboot required =='; fi", True, 300),
    ("apt: update & upgrade (skips if calls active)", NO_ACTIVE_CALLS +
     "apt-get update\napt-get -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold upgrade\n"
     "[ -f /var/run/reboot-required ] && echo '*** REBOOT REQUIRED ***' || true", True, 1800),
    ("FusionPBX: upgrade (skips if calls active)", NO_ACTIVE_CALLS +
     "cd /var/www/fusionpbx\ngit pull\nphp /var/www/fusionpbx/core/upgrade/upgrade.php", True, 1800),
    ("FS PBX: update (skips if calls active)", FSPBX_UPDATE, True, 1800),
    ("Versions: FreeSWITCH / FusionPBX",
     "fs_cli -x version\nfor d in /var/www/fusionpbx /var/www/fspbx; do [ -d \"$d/.git\" ] && "
     "echo \"$d: $(git -C \"$d\" log -1 --format='%h %cd' --date=short) ($(git -C \"$d\" rev-parse --abbrev-ref HEAD))\"; done; true",
     True, 120),
    ("Health: uptime / disk / memory", "hostname\nuptime\ndf -h -x tmpfs -x devtmpfs\nfree -h", False, 60),
    ("Reboot (in 1 minute)", "shutdown -r +1 'Reboot scheduled by fleetctl'", True, 60),
]

# ---------------------------------------------------------------- database

db: sqlite3.Connection  # opened in init_db()


def init_db():
    global db
    DATA.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS servers (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, host TEXT NOT NULL, port INTEGER NOT NULL DEFAULT 22,
        username TEXT NOT NULL DEFAULT 'fleetctl', tags TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
        host_key TEXT, fingerprint TEXT, os_info TEXT, last_seen REAL, created_at REAL);
    CREATE TABLE IF NOT EXISTS commands (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, script TEXT NOT NULL,
        use_sudo INTEGER NOT NULL DEFAULT 1, timeout INTEGER NOT NULL DEFAULT 1800);
    CREATE TABLE IF NOT EXISTS jobs (
        id INTEGER PRIMARY KEY, label TEXT, script TEXT NOT NULL, use_sudo INTEGER, timeout INTEGER,
        status TEXT NOT NULL, created_at REAL, finished_at REAL);
    CREATE TABLE IF NOT EXISTS job_hosts (
        id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
        server_id INTEGER, server_name TEXT, host TEXT, status TEXT NOT NULL, exit_code INTEGER,
        output TEXT NOT NULL DEFAULT '', started_at REAL, finished_at REAL);
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, pw_hash TEXT NOT NULL,
        created_at REAL, last_login REAL);
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        created_at REAL, expires_at REAL NOT NULL, ip TEXT);
    CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS invites (
        id INTEGER PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, email TEXT NOT NULL,
        invited_by TEXT, created_at REAL, expires_at REAL NOT NULL, accepted_at REAL);
    """)
    if "created_by" not in [r[1] for r in db.execute("PRAGMA table_info(jobs)")]:
        db.execute("ALTER TABLE jobs ADD COLUMN created_by TEXT")
    ucols = [r[1] for r in db.execute("PRAGMA table_info(users)")]
    if "email" not in ucols:
        db.execute("ALTER TABLE users ADD COLUMN email TEXT")
    if "totp_secret" not in ucols:   # two-factor sign-in
        db.execute("ALTER TABLE users ADD COLUMN totp_secret TEXT")
        db.execute("ALTER TABLE users ADD COLUMN totp_enabled INTEGER NOT NULL DEFAULT 0")
        db.execute("ALTER TABLE users ADD COLUMN totp_last INTEGER")   # last accepted time step (no replays)
    db.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
    if db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
        if len(ADMIN_PASS) < 8:
            raise SystemExit("No users exist yet: set FLEETCTL_USER / FLEETCTL_PASSWORD (8+ chars) in "
                             "/etc/fleetctl.env to create the first account.")
        db.execute("INSERT INTO users(username, pw_hash, created_at) VALUES (?,?,?)",
                   (ADMIN_USER, hash_password(ADMIN_PASS), time.time()))
    if db.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 0:
        db.executemany("INSERT INTO commands(name, script, use_sudo, timeout) VALUES (?,?,?,?)", SEED_COMMANDS)
    # Anything left running from a previous process died with it.
    db.execute("UPDATE job_hosts SET status='interrupted' WHERE status IN ('queued','running')")
    db.execute("UPDATE jobs SET status='interrupted' WHERE status='running'")
    db.commit()


def rows(sql, *args):
    return [dict(r) for r in db.execute(sql, args).fetchall()]


def row(sql, *args):
    r = db.execute(sql, args).fetchone()
    return dict(r) if r else None


def execute(sql, *args):
    cur = db.execute(sql, args)
    db.commit()
    return cur.lastrowid


# ---------------------------------------------------------------- ssh

LIVE: dict[int, list[str]] = {}   # job_host id -> output lines while running
TASKS: set[asyncio.Task] = set()
SEM: asyncio.Semaphore | None = None


async def connect(server: dict):
    if not server.get("host_key"):
        raise RuntimeError("Host key not trusted yet - click 'Test' on the Servers tab first.")
    key = asyncssh.import_public_key(server["host_key"])
    return await asyncssh.connect(
        server["host"], port=server["port"], username=server["username"],
        client_keys=[str(KEY_PATH)], known_hosts=([key], [], []),
        connect_timeout=CONNECT_TIMEOUT, agent_path=None,
    )


# ---------------------------------------------------------------- settings + email

SMTP_DEFAULT = {"host": "", "port": 587, "security": "starttls", "username": "", "password": "",
                "from_addr": "", "from_name": "fleetctl"}
ALERTS_DEFAULT = {"recipients": "", "on_offline": True, "on_online": True, "on_job_failed": True,
                  "offline_after": 2}
EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
INVITE_TTL = 72 * 3600


def get_setting(key: str, default):
    r = row("SELECT value FROM settings WHERE key=?", key)
    val = json.loads(r["value"]) if r else None
    return {**default, **val} if isinstance(default, dict) and isinstance(val, dict) else (val if r else default)


def set_setting(key: str, value):
    execute("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            key, json.dumps(value))


def parse_emails(text: str) -> list[str]:
    return [e for e in re.split(r"[\s,;]+", text or "") if e]


def smtp_ready(cfg: dict) -> bool:
    return bool(cfg["host"] and cfg["from_addr"])


def _send_sync(cfg: dict, to: list[str], subject: str, body: str):
    msg = EmailMessage()
    msg["Subject"] = " ".join(subject.split())          # no CR/LF can reach the header
    msg["From"] = formataddr((cfg["from_name"] or "fleetctl", cfg["from_addr"]))
    msg["To"] = ", ".join(to)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    msg.set_content(body)
    ctx = ssl.create_default_context()
    smtp = (smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=20, context=ctx) if cfg["security"] == "ssl"
            else smtplib.SMTP(cfg["host"], cfg["port"], timeout=20))
    with smtp:
        if cfg["security"] == "starttls":
            smtp.starttls(context=ctx)
        if cfg["username"]:
            smtp.login(cfg["username"], cfg["password"])
        smtp.send_message(msg)


async def send_email(to: list[str], subject: str, body: str):
    cfg = get_setting("smtp", SMTP_DEFAULT)
    if not smtp_ready(cfg):
        raise RuntimeError("Email isn't set up yet. Add the SMTP settings on the Settings page.")
    await asyncio.to_thread(_send_sync, cfg, to, subject, body)


def app_url() -> str:
    return (get_setting("app_url", "") or "").rstrip("/")


def send_alert(subject: str, body: str):
    """Fire-and-forget alert to the configured recipients. Failures are logged, never raised."""
    to = parse_emails(get_setting("alerts", ALERTS_DEFAULT)["recipients"])
    if not to or not smtp_ready(get_setting("smtp", SMTP_DEFAULT)):
        return
    url = app_url()
    body += f"\n\n--\nfleetctl{'  ' + url if url else ''}\n"

    async def go():
        try:
            await send_email(to, subject, body)
        except Exception as e:
            print(f"alert email failed: {type(e).__name__}: {e}", flush=True)
    t = asyncio.create_task(go())
    TASKS.add(t); t.add_done_callback(TASKS.discard)


def alert_servers(kind: str, servers: list[dict], misses: int):
    names = ", ".join(s["name"] for s in servers)
    lines = "\n".join(f"  - {s['name']} ({s['host']})" for s in servers)
    if kind == "offline":
        n = f"{len(servers)} servers" if len(servers) > 1 else servers[0]["name"]
        send_alert(f"[fleetctl] OFFLINE: {names}",
                   f"{n} stopped responding. No reply to ping or on the SSH port for "
                   f"{misses} checks in a row (about {misses * PING_INTERVAL // 60 or 1} min):\n\n{lines}")
    else:
        send_alert(f"[fleetctl] Back online: {names}", f"These servers are responding again:\n\n{lines}")


def alert_job_failed(job_id: int):
    job = row("SELECT * FROM jobs WHERE id=?", job_id)
    bad = rows("SELECT server_name, host, status, exit_code, output FROM job_hosts "
               "WHERE job_id=? AND status!='ok' ORDER BY server_name", job_id)
    total = db.execute("SELECT COUNT(*) FROM job_hosts WHERE job_id=?", (job_id,)).fetchone()[0]
    parts = []
    for h in bad:
        tail = "\n".join("    " + ln for ln in (h["output"] or "").strip().splitlines()[-15:])
        code = f", exit code {h['exit_code']}" if h["exit_code"] is not None else ""
        parts.append(f"{h['server_name']} ({h['host']}): {h['status']}{code}\n{tail or '    (no output)'}")
    url = app_url()
    send_alert(f"[fleetctl] Job #{job_id} failed on {len(bad)} of {total}: {job['label']}",
               f"Job #{job_id} \"{job['label']}\", started by {job['created_by'] or '?'}, "
               f"failed on {len(bad)} of {total} servers.\n\n" + "\n\n".join(parts)
               + (f"\n\nFull output: {url}/#history" if url else ""))


# ---------------------------------------------------------------- online status (ping)

STATUS: dict[int, dict] = {}       # server id -> {online, rtt_ms, via, checked, since}
PING_SEM = asyncio.Semaphore(50)   # cap concurrent pings on big fleets


def _icmp_checksum(b: bytes) -> int:
    if len(b) % 2:
        b += b"\0"
    s = sum(struct.unpack(f"!{len(b) // 2}H", b))
    s = (s >> 16) + (s & 0xFFFF)
    s += s >> 16
    return ~s & 0xFFFF


async def icmp_ping(host: str, timeout: float = 2.0) -> float | None:
    """One echo request over an unprivileged ICMP socket (allowed by net.ipv4.ping_group_range).
    Done in-process because the ping binary can't start under the service's NoNewPrivileges + SELinux.
    Returns the round trip in ms, or None if there was no reply."""
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(loop.getaddrinfo(host, None, type=socket.SOCK_DGRAM), 3)
        fam, addr = infos[0][0], infos[0][4]
        proto, req, rep = ((socket.IPPROTO_ICMPV6, 128, 129) if fam == socket.AF_INET6
                           else (socket.IPPROTO_ICMP, 8, 0))
        sock = socket.socket(fam, socket.SOCK_DGRAM, proto)
    except (OSError, asyncio.TimeoutError):
        return None
    try:
        sock.setblocking(False)
        seq, payload = secrets.randbelow(0xFFFF), secrets.token_bytes(16)
        csum = _icmp_checksum(struct.pack("!BBHHH", req, 0, 0, 0, seq) + payload)
        t0 = time.monotonic()
        await loop.sock_sendto(sock, struct.pack("!BBHHH", req, 0, csum, 0, seq) + payload, addr)
        while (left := t0 + timeout - time.monotonic()) > 0:
            data = await asyncio.wait_for(loop.sock_recv(sock, 1024), left)
            # The kernel strips the IP header and routes only replies for this socket to it.
            if len(data) >= 8 and data[0] == rep and data[6:8] == struct.pack("!H", seq) and data[8:] == payload:
                return round((time.monotonic() - t0) * 1000, 1)
        return None
    except (OSError, asyncio.TimeoutError):
        return None
    finally:
        sock.close()


async def probe(host: str, port: int) -> tuple[bool, float | None, str | None]:
    """ICMP ping first. If that fails (some firewalls drop ICMP), an answering SSH port also counts as online."""
    rtt = await icmp_ping(host)
    if rtt is not None:
        return True, rtt, "ping"
    try:
        t0 = time.monotonic()
        _, w = await asyncio.wait_for(asyncio.open_connection(host, port), 3)
        w.close()
        return True, round((time.monotonic() - t0) * 1000, 1), "ssh"
    except (OSError, asyncio.TimeoutError):
        return False, None, None


async def check_server(s: dict, offline_after: int = 2) -> str | None:
    """Ping one server and record it. Returns "offline" / "online" when an alert is due, else None.
    An offline alert needs `offline_after` misses in a row, so one dropped ping doesn't email anyone."""
    async with PING_SEM:
        online, rtt, via = await probe(s["host"], s["port"])
    now = time.time()
    prev = STATUS.get(s["id"])
    if prev and prev["host"] != s["host"]:
        prev = None   # address changed: start fresh
    since = prev["since"] if prev and prev["online"] == online else now
    misses = 0 if online else (prev["misses"] if prev else 0) + 1
    alerted = prev["alerted"] if prev else False
    event = None
    if not online and not alerted and misses >= offline_after:
        alerted, event = True, "offline"
    elif online and alerted:
        alerted, event = False, "online"
    STATUS[s["id"]] = {"online": online, "rtt_ms": rtt, "via": via, "checked": now, "since": since,
                       "host": s["host"], "misses": misses, "alerted": alerted}
    return event


async def status_loop():
    while True:
        try:
            cfg = get_setting("alerts", ALERTS_DEFAULT)
            servers = rows("SELECT id, name, host, port FROM servers")
            events = await asyncio.gather(*(check_server(s, cfg["offline_after"]) for s in servers))
            for sid in set(STATUS) - {s["id"] for s in servers}:   # forget deleted servers
                STATUS.pop(sid, None)
            down = [s for s, e in zip(servers, events) if e == "offline"]
            up = [s for s, e in zip(servers, events) if e == "online"]
            if down and cfg["on_offline"]:
                alert_servers("offline", down, cfg["offline_after"])
            if up and cfg["on_online"]:
                alert_servers("online", up, 0)
        except Exception as e:   # never let one bad pass kill the loop
            print(f"status check failed: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(PING_INTERVAL)


def status_of(sid: int) -> dict | None:
    st = STATUS.get(sid)
    return {k: v for k, v in st.items() if k not in ("host", "alerted")} if st else None


def check_soon(sid: int):
    """Check one server right away (after add/edit) instead of waiting for the next pass."""
    s = row("SELECT id, name, host, port FROM servers WHERE id=?", sid)
    if not s:
        return

    async def go():
        cfg = get_setting("alerts", ALERTS_DEFAULT)
        event = await check_server(s, cfg["offline_after"])
        if event == "offline" and cfg["on_offline"]:      # this check may be the one that crosses the threshold
            alert_servers("offline", [s], cfg["offline_after"])
        elif event == "online" and cfg["on_online"]:
            alert_servers("online", [s], 0)
    t = asyncio.create_task(go())
    TASKS.add(t); t.add_done_callback(TASKS.discard)


async def run_on_host(jh_id: int, server: dict, script: str, use_sudo: bool, timeout: int):
    async with SEM:
        execute("UPDATE job_hosts SET status='running', started_at=? WHERE id=?", time.time(), jh_id)
        buf = LIVE[jh_id] = []
        status, code = "failed", None
        try:
            async with await connect(server) as conn:
                proc = await conn.create_process(f"sudo -n {RUNNER}" if use_sudo else RUNNER,
                                                 stderr=asyncssh.STDOUT)
                proc.stdin.write(PREAMBLE + script.replace("\r\n", "\n") + "\n")
                proc.stdin.write_eof()

                async def pump():
                    while True:
                        line = await proc.stdout.readline()
                        if not line:
                            break
                        buf.append(line)
                    await proc.wait()

                await asyncio.wait_for(pump(), timeout)
                code = proc.exit_status
                status = "ok" if code == 0 else "failed"
        except asyncio.TimeoutError:
            buf.append(f"\n[fleetctl] timed out after {timeout}s\n")
            status = "timeout"
        except asyncssh.HostKeyNotVerifiable:
            buf.append("\n[fleetctl] HOST KEY CHANGED - refusing to connect. If the server was rebuilt, "
                       "use 'Reset key' on the Servers tab.\n")
        except (OSError, asyncssh.Error, RuntimeError, ValueError) as e:
            buf.append(f"\n[fleetctl] {type(e).__name__}: {e}\n")
        finally:
            execute("UPDATE job_hosts SET status=?, exit_code=?, output=?, finished_at=? WHERE id=?",
                    status, code, "".join(buf), time.time(), jh_id)
            LIVE.pop(jh_id, None)


async def run_job(job_id: int, targets: list[tuple[int, dict]], script: str, use_sudo: bool, timeout: int):
    await asyncio.gather(*(run_on_host(jh, s, script, use_sudo, timeout) for jh, s in targets))
    bad = db.execute("SELECT COUNT(*) FROM job_hosts WHERE job_id=? AND status!='ok'", (job_id,)).fetchone()[0]
    execute("UPDATE jobs SET status=?, finished_at=? WHERE id=?", "failed" if bad else "ok", time.time(), job_id)
    if bad and get_setting("alerts", ALERTS_DEFAULT)["on_job_failed"]:
        alert_job_failed(job_id)


# ---------------------------------------------------------------- api

# ---- passwords: scrypt, stored as "scrypt$n$r$p$salt$hash"
def hash_password(pw: str, salt: bytes | None = None, n=2**14, r=8, p=1) -> str:
    salt = salt or secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${salt.hex()}${h.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, h = stored.split("$")
        calc = hash_password(pw, bytes.fromhex(salt), int(n), int(r), int(p)).split("$")[-1]
        return hmac.compare_digest(calc, h)
    except ValueError:
        return False


DUMMY_HASH = hash_password(secrets.token_hex(8))   # keeps timing equal for unknown usernames


# ---- sessions: random token in an HttpOnly cookie, only its SHA-256 stored server-side
def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(resp: Response, request: Request, user_id: int):
    token = secrets.token_urlsafe(32)
    now = time.time()
    execute("INSERT INTO sessions(token_hash,user_id,created_at,expires_at,ip) VALUES (?,?,?,?,?)",
            _token_hash(token), user_id, now, now + SESSION_TTL, client_ip(request))
    resp.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite="strict",
                    secure=request.url.scheme == "https", path="/")


def session_user(request: Request) -> dict | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    th = _token_hash(token)
    # Only accounts with two-factor set up count as signed in (older sessions from before 2FA don't).
    u = row("""SELECT u.id, u.username, s.expires_at FROM sessions s JOIN users u ON u.id = s.user_id
               WHERE s.token_hash = ? AND s.expires_at > ? AND u.totp_enabled = 1""", th, time.time())
    if u and u["expires_at"] - time.time() < SESSION_TTL / 2:      # sliding expiry while in use
        execute("UPDATE sessions SET expires_at=? WHERE token_hash=?", time.time() + SESSION_TTL, th)
    return u


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def same_origin(request: Request):
    # Cookie is SameSite=Strict; also reject state-changing requests whose Origin is another site.
    if request.method not in ("GET", "HEAD"):
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != request.headers.get("host"):
            raise HTTPException(403, "Cross-origin request refused")


def require_user(request: Request) -> dict:
    same_origin(request)
    u = session_user(request)
    if not u:
        raise HTTPException(401, "Not logged in")
    return u


LOGIN_FAILS: dict[str, deque] = defaultdict(deque)


# ---- two-factor sign-in (TOTP, RFC 6238: 6 digits, 30 s steps, SHA-1, the authenticator-app standard)
TOTP_STEP = 30
TICKET_TTL = 300          # seconds between the password step and the code step
TICKET_MAX_TRIES = 5
TICKETS: dict[str, dict] = {}   # ticket -> {user_id, expires, tries, secret (only while enrolling)}


def totp_code(secret: str, counter: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    h = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    return f"{(struct.unpack('>I', h[o:o + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def totp_match(secret: str, code: str, last: int | None) -> int | None:
    """Accept the current step or one either side (clock drift), never a step at or before `last`."""
    code = re.sub(r"\D", "", code or "")
    if len(code) != 6:
        return None
    now = int(time.time() // TOTP_STEP)
    for c in (now - 1, now, now + 1):
        if (last is None or c > last) and hmac.compare_digest(totp_code(secret, c), code):
            return c
    return None


def new_ticket(user_id: int, secret: str | None = None) -> str:
    now = time.time()
    for k in [k for k, t in TICKETS.items() if t["expires"] < now]:
        TICKETS.pop(k, None)
    t = secrets.token_urlsafe(32)
    TICKETS[t] = {"user_id": user_id, "expires": now + TICKET_TTL, "tries": 0, "secret": secret}
    return t


def enrollment(username: str, secret: str) -> dict:
    import segno   # imported here so a missing package can't stop the app from starting
    where = os.environ.get("FLEETCTL_DOMAIN") or socket.gethostname()
    uri = (f"otpauth://totp/{quote('fleetctl')}:{quote(f'{username}@{where}')}"
           f"?secret={secret}&issuer=fleetctl&algorithm=SHA1&digits=6&period={TOTP_STEP}")
    return {"secret": " ".join(secret[i:i + 4] for i in range(0, len(secret), 4)), "uri": uri,
            "qr": segno.make(uri, error="m").svg_data_uri(scale=5, border=2, dark="#000", light="#fff")}


app = FastAPI(title="fleetctl", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/vendor", StaticFiles(directory=BASE / "static" / "vendor"), name="vendor")
api = APIRouter(prefix="/api", dependencies=[Depends(require_user)])


@app.on_event("startup")
async def startup():
    global SEM
    SEM = asyncio.Semaphore(MAX_PARALLEL)
    init_db()
    t = asyncio.create_task(status_loop())
    TASKS.add(t); t.add_done_callback(TASKS.discard)


class ServerIn(BaseModel):
    name: str = Field(min_length=1)
    host: str = Field(min_length=1)
    port: int = 22
    username: str = "fleetctl"
    tags: str = ""
    notes: str = ""


class CommandIn(BaseModel):
    name: str = Field(min_length=1)
    script: str = Field(min_length=1)
    use_sudo: bool = True
    timeout: int = Field(1800, ge=5, le=86400)


class JobIn(BaseModel):
    server_ids: list[int] = Field(min_length=1)
    script: str = Field(min_length=1)
    label: str = "Ad-hoc command"
    use_sudo: bool = True
    timeout: int = Field(1800, ge=5, le=86400)


def norm_tags(t: str) -> str:
    return ",".join(sorted({x.strip().lower() for x in t.replace(" ", ",").split(",") if x.strip()}))


class LoginIn(BaseModel):
    username: str
    password: str


class LoginCodeIn(BaseModel):
    ticket: str
    code: str


class PasswordChangeIn(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8)


class UserIn(BaseModel):
    username: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9._@-]+$")
    password: str = Field(min_length=8)


class PasswordSetIn(BaseModel):
    password: str = Field(min_length=8)


class SmtpIn(BaseModel):
    host: str = ""
    port: int = Field(587, ge=1, le=65535)
    security: Literal["starttls", "ssl", "none"] = "starttls"
    username: str = ""
    password: str | None = None      # None = keep the saved password
    from_addr: str = ""
    from_name: str = "fleetctl"


class AlertsIn(BaseModel):
    recipients: str = ""
    on_offline: bool = True
    on_online: bool = True
    on_job_failed: bool = True
    offline_after: int = Field(2, ge=1, le=60)


class SettingsIn(BaseModel):
    smtp: SmtpIn
    alerts: AlertsIn
    app_url: str = ""


class TestEmailIn(BaseModel):
    to: str


class WebAccessIn(BaseModel):
    domain: str = ""      # "" = Tailscale only
    email: str = ""


class InviteIn(BaseModel):
    email: str


class InviteTokenIn(BaseModel):
    token: str


class InviteAcceptIn(BaseModel):
    token: str
    username: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9._@-]+$")
    password: str = Field(min_length=8)


NO_CACHE = {"Cache-Control": "no-store"}


# ---- pages
@app.get("/", include_in_schema=False)
async def index(request: Request):
    if not session_user(request):
        return RedirectResponse("/login", status_code=303)
    return FileResponse(BASE / "static" / "index.html", headers=NO_CACHE)


@app.get("/login", include_in_schema=False)
async def login_page(request: Request):
    if session_user(request):
        return RedirectResponse("/", status_code=303)
    return FileResponse(BASE / "static" / "login.html", headers=NO_CACHE)


@app.get("/invite", include_in_schema=False)
async def invite_page():
    # The token travels in the URL fragment (#...), so it never reaches server logs.
    return FileResponse(BASE / "static" / "invite.html", headers=NO_CACHE)


# ---- invite acceptance (public: the invitee has no account yet; the 256-bit token is the credential)
def valid_invite(token: str) -> dict:
    inv = row("SELECT * FROM invites WHERE token_hash=? AND accepted_at IS NULL AND expires_at > ?",
              _token_hash(token), time.time())
    if not inv:
        raise HTTPException(404, "This invite link is invalid, has expired, or was already used. "
                                 "Ask for a new invite.")
    return inv


@app.post("/api/invite/check")
async def invite_check(body: InviteTokenIn, request: Request):
    same_origin(request)
    inv = valid_invite(body.token)
    suggested = re.sub(r"[^A-Za-z0-9._-]", "", inv["email"].split("@")[0])[:64]
    return {"email": inv["email"], "invited_by": inv["invited_by"], "username": suggested}


@app.post("/api/invite/accept")
async def invite_accept(body: InviteAcceptIn, request: Request):
    """Creates the account but doesn't sign in: the invitee signs in next, which walks them through
    setting up two-factor sign-in like everyone else."""
    same_origin(request)
    inv = valid_invite(body.token)
    if row("SELECT id FROM users WHERE username=?", body.username):
        raise HTTPException(400, "That username is taken. Pick another one.")
    now = time.time()
    execute("INSERT INTO users(username, pw_hash, email, created_at) VALUES (?,?,?,?)",
            body.username, hash_password(body.password), inv["email"], now)
    execute("UPDATE invites SET accepted_at=? WHERE id=?", now, inv["id"])
    return {"ok": True, "username": body.username}


# ---- auth endpoints (public)
def login_fails(request: Request) -> deque:
    ip, now = client_ip(request), time.time()
    fails = LOGIN_FAILS[ip]
    while fails and fails[0] < now - LOGIN_FAIL_WINDOW:
        fails.popleft()
    if len(fails) >= LOGIN_MAX_FAILS:
        raise HTTPException(429, f"Too many failed attempts. Try again in {int(fails[0] + LOGIN_FAIL_WINDOW - now) + 1}s.")
    return fails


@app.post("/api/login")
async def login(body: LoginIn, request: Request):
    """Step 1: password. No session yet: returns a short-lived ticket for step 2 (the 2FA code),
    plus a QR code to scan if this account hasn't set up two-factor sign-in."""
    same_origin(request)
    fails = login_fails(request)
    u = row("SELECT id, username, pw_hash, totp_enabled FROM users WHERE username = ?", body.username.strip())
    if not verify_password(body.password, u["pw_hash"] if u else DUMMY_HASH) or not u:
        fails.append(time.time())
        await asyncio.sleep(0.5)
        raise HTTPException(401, "Wrong username or password")
    if u["totp_enabled"]:
        return {"step": "code", "ticket": new_ticket(u["id"])}
    secret = base64.b32encode(secrets.token_bytes(20)).decode()
    return {"step": "enroll", "ticket": new_ticket(u["id"], secret), **enrollment(u["username"], secret)}


@app.post("/api/login/code")
async def login_code(body: LoginCodeIn, request: Request, response: Response):
    """Step 2: the 6-digit code. While enrolling, the first correct code also turns two-factor on."""
    same_origin(request)
    fails = login_fails(request)
    t = TICKETS.get(body.ticket)
    if not t or t["expires"] < time.time():
        TICKETS.pop(body.ticket, None)
        raise HTTPException(401, "This sign-in has expired. Start again.")
    u = row("SELECT id, totp_secret, totp_last FROM users WHERE id=?", t["user_id"])
    secret = t["secret"] or (u and u["totp_secret"])
    step = totp_match(secret, body.code, None if t["secret"] else u["totp_last"]) if u and secret else None
    if step is None:
        fails.append(time.time())
        t["tries"] += 1
        if t["tries"] >= TICKET_MAX_TRIES:
            TICKETS.pop(body.ticket, None)
            raise HTTPException(401, "Too many wrong codes. Start again.")
        await asyncio.sleep(0.5)
        raise HTTPException(401, "That code isn't right. Check your authenticator app and try again.")
    TICKETS.pop(body.ticket, None)
    fails.clear()
    now = time.time()
    if t["secret"]:
        execute("UPDATE users SET totp_secret=?, totp_enabled=1, totp_last=? WHERE id=?", t["secret"], step, u["id"])
    else:
        execute("UPDATE users SET totp_last=? WHERE id=?", step, u["id"])
    execute("DELETE FROM sessions WHERE expires_at < ?", now)
    execute("UPDATE users SET last_login=? WHERE id=?", now, u["id"])
    create_session(response, request, u["id"])
    return {"ok": True}


@app.post("/api/logout")
async def logout(request: Request, response: Response):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        execute("DELETE FROM sessions WHERE token_hash=?", _token_hash(token))
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


# ---- current user / user management (any logged-in user is an admin)
@api.get("/me")
async def me(user: dict = Depends(require_user)):
    u = row("SELECT email FROM users WHERE id=?", user["id"]) or {}
    return {"id": user["id"], "username": user["username"], "email": u.get("email")}


@api.post("/me/password")
async def change_my_password(body: PasswordChangeIn, request: Request, response: Response,
                             user: dict = Depends(require_user)):
    u = row("SELECT pw_hash FROM users WHERE id=?", user["id"])
    if not verify_password(body.current_password, u["pw_hash"]):
        raise HTTPException(400, "Current password is wrong")
    execute("UPDATE users SET pw_hash=? WHERE id=?", hash_password(body.new_password), user["id"])
    execute("DELETE FROM sessions WHERE user_id=?", user["id"])     # log out everywhere ...
    create_session(response, request, user["id"])                    # ... except here
    return {"ok": True}


@api.get("/users")
async def list_users():
    return rows("""SELECT u.id, u.username, u.email, u.created_at, u.last_login, u.totp_enabled,
                   (SELECT COUNT(*) FROM sessions s WHERE s.user_id=u.id AND s.expires_at > ?) AS active_sessions
                   FROM users u ORDER BY u.username""", time.time())


@api.post("/users")
async def add_user(body: UserIn):
    if row("SELECT id FROM users WHERE username=?", body.username):
        raise HTTPException(400, "That username already exists")
    return {"id": execute("INSERT INTO users(username,pw_hash,created_at) VALUES (?,?,?)",
                          body.username, hash_password(body.password), time.time())}


@api.put("/users/{uid}/password")
async def set_user_password(uid: int, body: PasswordSetIn, user: dict = Depends(require_user)):
    if uid == user["id"]:
        raise HTTPException(400, "Use 'Change password' for your own account")
    execute("UPDATE users SET pw_hash=? WHERE id=?", hash_password(body.password), uid)
    execute("DELETE FROM sessions WHERE user_id=?", uid)
    return {"ok": True}


@api.post("/users/{uid}/reset-2fa")
async def reset_user_2fa(uid: int, user: dict = Depends(require_user)):
    """For a lost phone: they'll scan a new QR code at their next sign-in."""
    if uid == user["id"]:
        raise HTTPException(400, "Ask another user to reset your two-factor sign-in")
    execute("UPDATE users SET totp_secret=NULL, totp_enabled=0, totp_last=NULL WHERE id=?", uid)
    execute("DELETE FROM sessions WHERE user_id=?", uid)
    return {"ok": True}


@api.delete("/users/{uid}")
async def delete_user(uid: int, user: dict = Depends(require_user)):
    if uid == user["id"]:
        raise HTTPException(400, "You can't delete your own account")
    execute("DELETE FROM sessions WHERE user_id=?", uid)
    execute("DELETE FROM users WHERE id=?", uid)
    return {"ok": True}


# invites
async def email_invite(request: Request, inv_id: int, inviter: str) -> dict:
    """Give the invite a fresh token + expiry and email it. The link is always returned so it can be
    copied by hand when email isn't set up or sending fails."""
    token = secrets.token_urlsafe(32)
    execute("UPDATE invites SET token_hash=?, expires_at=?, invited_by=? WHERE id=?",
            _token_hash(token), time.time() + INVITE_TTL, inviter, inv_id)
    inv = row("SELECT email FROM invites WHERE id=?", inv_id)
    link = f"{app_url() or str(request.base_url).rstrip('/')}/invite#{token}"
    try:
        await send_email([inv["email"]], f"{inviter} invited you to fleetctl",
                         f"{inviter} invited you to fleetctl, the server update console.\n\n"
                         f"Set up your account here:\n{link}\n\n"
                         f"The link works once and expires in {INVITE_TTL // 3600} hours.\n"
                         "fleetctl is only reachable on the Tailscale network, so you need to be "
                         "connected to the tailnet to open it.\n")
        return {"id": inv_id, "link": link, "emailed": True}
    except Exception as e:
        return {"id": inv_id, "link": link, "emailed": False, "error": f"{type(e).__name__}: {e}"}


@api.get("/invites")
async def list_invites():
    return rows("SELECT id, email, invited_by, created_at, expires_at FROM invites "
                "WHERE accepted_at IS NULL ORDER BY created_at DESC")


@api.post("/invites")
async def create_invite(body: InviteIn, request: Request, user: dict = Depends(require_user)):
    email = body.email.strip()
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "That doesn't look like an email address")
    if row("SELECT id FROM users WHERE email=? COLLATE NOCASE", email):
        raise HTTPException(400, "A user with that email already exists")
    execute("DELETE FROM invites WHERE email=? COLLATE NOCASE AND accepted_at IS NULL", email)
    inv_id = execute("INSERT INTO invites(token_hash, email, invited_by, created_at, expires_at) VALUES (?,?,?,?,?)",
                     secrets.token_hex(32), email, user["username"], time.time(), 0)   # real token set below
    return await email_invite(request, inv_id, user["username"])


@api.post("/invites/{iid}/resend")
async def resend_invite(iid: int, request: Request, user: dict = Depends(require_user)):
    if not row("SELECT id FROM invites WHERE id=? AND accepted_at IS NULL", iid):
        raise HTTPException(404, "Invite not found")
    return await email_invite(request, iid, user["username"])


@api.delete("/invites/{iid}")
async def revoke_invite(iid: int):
    execute("DELETE FROM invites WHERE id=? AND accepted_at IS NULL", iid)
    return {"ok": True}


# settings
@api.get("/settings")
async def get_settings():
    smtp = get_setting("smtp", SMTP_DEFAULT)
    smtp["password_set"] = bool(smtp.pop("password"))     # never send the password back
    return {"smtp": smtp, "alerts": get_setting("alerts", ALERTS_DEFAULT), "app_url": app_url()}


@api.put("/settings")
async def save_settings(body: SettingsIn):
    smtp = body.smtp.model_dump()
    for k in ("host", "username", "from_addr", "from_name"):
        smtp[k] = smtp[k].strip()
    if smtp["from_addr"] and not EMAIL_RE.match(smtp["from_addr"]):
        raise HTTPException(400, "The From address doesn't look like an email address")
    if smtp["password"] is None:
        smtp["password"] = get_setting("smtp", SMTP_DEFAULT)["password"]
    bad = [e for e in parse_emails(body.alerts.recipients) if not EMAIL_RE.match(e)]
    if bad:
        raise HTTPException(400, f"Not a valid email address: {', '.join(bad)}")
    url = body.app_url.strip().rstrip("/")
    if url and urlsplit(url).scheme not in ("http", "https"):
        raise HTTPException(400, "The fleetctl address must start with http:// or https://")
    alerts = body.alerts.model_dump()
    alerts["recipients"] = ", ".join(parse_emails(alerts["recipients"]))
    set_setting("smtp", smtp)
    set_setting("alerts", alerts)
    set_setting("app_url", url)
    return {"ok": True}


@api.post("/settings/test-email")
async def test_email(body: TestEmailIn, user: dict = Depends(require_user)):
    to = body.to.strip()
    if not EMAIL_RE.match(to):
        raise HTTPException(400, "That doesn't look like an email address")
    try:
        await send_email([to], "fleetctl test email",
                         f"This is a test email from fleetctl, sent by {user['username']}.\n"
                         "If you're reading this, the SMTP settings work.\n")
    except Exception as e:
        raise HTTPException(400, f"Sending failed: {type(e).__name__}: {e}")
    return {"ok": True}


# web access (public HTTPS). fleetctl can't touch nginx/certbot/the firewall itself (it isn't root):
# it leaves a request file that a root systemd watcher (fleetctl-webaccess.path) picks up, and reads
# back the status that helper writes.
WEBACCESS_STATE = Path("/var/lib/fleetctl-webaccess")
WEBACCESS_REQ = DATA / "web-access-request.json"
DOMAIN_RE = re.compile(r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
LE_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,63}$")   # same as the helper's


def webaccess_status() -> dict | None:
    try:
        return json.loads((WEBACCESS_STATE / "status.json").read_text())
    except (OSError, ValueError):
        return None


@api.get("/web-access")
async def get_web_access():
    try:
        log = (WEBACCESS_STATE / "last-run.log").read_text(errors="replace")[-8000:]
    except OSError:
        log = ""
    busy = db.execute("SELECT COUNT(*) FROM jobs WHERE status='running'").fetchone()[0]
    return {"status": webaccess_status(), "pending": WEBACCESS_REQ.exists(), "log": log,
            "running_jobs": busy, "helper": (WEBACCESS_STATE / "status.json").exists()}


@api.post("/web-access")
async def set_web_access(body: WebAccessIn, user: dict = Depends(require_user)):
    domain, email = body.domain.strip().lower(), body.email.strip()
    if domain and not DOMAIN_RE.match(domain):
        raise HTTPException(400, "That isn't a valid domain name (for example fleet.example.com)")
    if email and not LE_EMAIL_RE.match(email):
        raise HTTPException(400, "That isn't a valid email address")
    st = webaccess_status() or {}
    if WEBACCESS_REQ.exists() or st.get("state") == "running":
        raise HTTPException(409, "A change is already being applied. Wait for it to finish.")
    if db.execute("SELECT COUNT(*) FROM jobs WHERE status='running'").fetchone()[0]:
        raise HTTPException(409, "fleetctl restarts while this is applied, which would interrupt the jobs "
                                 "that are running now. Try again when they've finished.")
    tmp = WEBACCESS_REQ.with_suffix(".tmp")
    tmp.write_text(json.dumps({"domain": domain, "email": email, "by": user["username"]}))
    os.replace(tmp, WEBACCESS_REQ)    # appears atomically, so the watcher never reads half a file
    return {"ok": True}


@api.get("/web-access/dns")
async def check_dns(domain: str):
    domain = domain.strip().lower()
    if not DOMAIN_RE.match(domain):
        raise HTTPException(400, "That isn't a valid domain name")
    try:
        infos = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(domain, None, family=socket.AF_INET), 5)
        return {"domain": domain, "addresses": sorted({i[4][0] for i in infos})}
    except (OSError, asyncio.TimeoutError):
        return {"domain": domain, "addresses": []}


@api.get("/pubkey", response_class=PlainTextResponse)
async def pubkey():
    p = KEY_PATH.with_suffix(".pub")
    return p.read_text().strip() if p.exists() else "(no key found - run the installer)"


# servers
@api.get("/servers")
async def list_servers():
    out = rows("SELECT id,name,host,port,username,tags,notes,fingerprint,os_info,last_seen FROM servers ORDER BY name")
    for s in out:
        s["status"] = status_of(s["id"])
    return out


@api.get("/servers/status")
async def servers_status():
    """Just the ping status, for the UI's once-a-minute refresh."""
    return {"interval": PING_INTERVAL, "servers": {sid: status_of(sid) for sid in STATUS}}


@api.post("/servers")
async def add_server(s: ServerIn):
    sid = execute("INSERT INTO servers(name,host,port,username,tags,notes,created_at) VALUES (?,?,?,?,?,?,?)",
                  s.name.strip(), s.host.strip(), s.port, s.username.strip(), norm_tags(s.tags), s.notes, time.time())
    check_soon(sid)
    return {"id": sid}


@api.put("/servers/{sid}")
async def edit_server(sid: int, s: ServerIn):
    old = row("SELECT host,port FROM servers WHERE id=?", sid) or {}
    execute("UPDATE servers SET name=?,host=?,port=?,username=?,tags=?,notes=? WHERE id=?",
            s.name.strip(), s.host.strip(), s.port, s.username.strip(), norm_tags(s.tags), s.notes, sid)
    if old and (old["host"], old["port"]) != (s.host.strip(), s.port):   # new address => re-trust
        execute("UPDATE servers SET host_key=NULL, fingerprint=NULL WHERE id=?", sid)
        STATUS.pop(sid, None)
        check_soon(sid)
    return {"ok": True}


@api.delete("/servers/{sid}")
async def delete_server(sid: int):
    execute("DELETE FROM servers WHERE id=?", sid)
    STATUS.pop(sid, None)
    return {"ok": True}


@api.post("/servers/{sid}/reset-key")
async def reset_key(sid: int):
    execute("UPDATE servers SET host_key=NULL, fingerprint=NULL WHERE id=?", sid)
    return {"ok": True}


@api.post("/servers/{sid}/test")
async def test_server(sid: int):
    s = row("SELECT * FROM servers WHERE id=?", sid)
    if not s:
        raise HTTPException(404)
    trusted_now = False
    try:
        if not s["host_key"]:
            # Trust on first use. Over a Tailscale IP the WireGuard tunnel already authenticates the node.
            key = await asyncio.wait_for(asyncssh.get_server_host_key(s["host"], s["port"]), CONNECT_TIMEOUT)
            if key is None:
                raise RuntimeError("Server did not present a host key")
            s["host_key"] = key.export_public_key().decode().strip()
            s["fingerprint"] = key.get_fingerprint()
            execute("UPDATE servers SET host_key=?, fingerprint=? WHERE id=?", s["host_key"], s["fingerprint"], sid)
            trusted_now = True
        async with await connect(s) as conn:
            r = await asyncio.wait_for(conn.run(
                ". /etc/os-release; echo \"$PRETTY_NAME\"; "
                "if sudo -n true 2>/dev/null; then echo sudo:ok; else echo sudo:NO; fi", check=False), 30)
        lines = (r.stdout or "").strip().splitlines()
        os_info = lines[0] if lines else "?"
        execute("UPDATE servers SET os_info=?, last_seen=? WHERE id=?", os_info, time.time(), sid)
        return {"ok": True, "os": os_info, "sudo": "sudo:ok" in lines,
                "fingerprint": s["fingerprint"], "trusted_now": trusted_now}
    except asyncssh.HostKeyNotVerifiable:
        return {"ok": False, "error": "Host key CHANGED since it was trusted. If you rebuilt this server, click Reset key."}
    except asyncssh.PermissionDenied:
        return {"ok": False, "error": f"Login refused for user '{s['username']}'. The onboarding step sets up the user "
                                      "'fleetctl' - edit the server and set SSH user to fleetctl (or check the key was added)."}
    except (OSError, asyncssh.Error, RuntimeError, asyncio.TimeoutError) as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


# commands
@api.get("/commands")
async def list_commands():
    return rows("SELECT * FROM commands ORDER BY name")


@api.post("/commands")
async def add_command(c: CommandIn):
    return {"id": execute("INSERT INTO commands(name,script,use_sudo,timeout) VALUES (?,?,?,?)",
                          c.name, c.script, int(c.use_sudo), c.timeout)}


@api.put("/commands/{cid}")
async def edit_command(cid: int, c: CommandIn):
    execute("UPDATE commands SET name=?,script=?,use_sudo=?,timeout=? WHERE id=?",
            c.name, c.script, int(c.use_sudo), c.timeout, cid)
    return {"ok": True}


@api.delete("/commands/{cid}")
async def delete_command(cid: int):
    execute("DELETE FROM commands WHERE id=?", cid)
    return {"ok": True}


# jobs
@api.post("/jobs")
async def create_job(j: JobIn, user: dict = Depends(require_user)):
    qs = ",".join("?" * len(j.server_ids))
    servers = rows(f"SELECT * FROM servers WHERE id IN ({qs})", *j.server_ids)
    if not servers:
        raise HTTPException(400, "No valid servers selected")
    job_id = execute("INSERT INTO jobs(label,script,use_sudo,timeout,status,created_at,created_by) "
                     "VALUES (?,?,?,?,?,?,?)",
                     j.label, j.script, int(j.use_sudo), j.timeout, "running", time.time(), user["username"])
    targets = []
    for s in servers:
        jh = execute("INSERT INTO job_hosts(job_id,server_id,server_name,host,status) VALUES (?,?,?,?,?)",
                     job_id, s["id"], s["name"], s["host"], "queued")
        targets.append((jh, s))
    t = asyncio.get_running_loop().create_task(run_job(job_id, targets, j.script, j.use_sudo, j.timeout))
    TASKS.add(t)
    t.add_done_callback(TASKS.discard)
    return {"id": job_id}


@api.get("/jobs")
async def list_jobs():
    return rows("""SELECT j.id, j.label, j.status, j.created_at, j.finished_at, j.created_by,
                   COUNT(h.id) AS hosts, SUM(h.status='ok') AS ok_count
                   FROM jobs j LEFT JOIN job_hosts h ON h.job_id=j.id
                   GROUP BY j.id ORDER BY j.id DESC LIMIT 200""")


@api.get("/jobs/{job_id}")
async def get_job(job_id: int):
    job = row("SELECT * FROM jobs WHERE id=?", job_id)
    if not job:
        raise HTTPException(404)
    job["hosts"] = rows("SELECT * FROM job_hosts WHERE job_id=? ORDER BY server_name", job_id)
    for h in job["hosts"]:
        if h["id"] in LIVE:
            h["output"] = "".join(LIVE[h["id"]])
    return job


app.include_router(api)   # after all @api routes are defined

if __name__ == "__main__":
    uvicorn.run(app, host=BIND, port=PORT, log_level="info", proxy_headers=True)
