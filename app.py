"""
fleetctl - a small web UI for running update commands on your servers over Tailscale (SSH).

Runs on the control box (Rocky Linux). Targets (any common Linux distro) need only an SSH user + this app's public key.
"""
import asyncio
import hashlib
import hmac
import os
import secrets
import shlex
import socket
import sqlite3
import struct
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import urlsplit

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
    """)
    if "created_by" not in [r[1] for r in db.execute("PRAGMA table_info(jobs)")]:
        db.execute("ALTER TABLE jobs ADD COLUMN created_by TEXT")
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


async def check_server(s: dict):
    async with PING_SEM:
        online, rtt, via = await probe(s["host"], s["port"])
    now = time.time()
    prev = STATUS.get(s["id"])
    since = prev["since"] if prev and prev["online"] == online and prev.get("host") == s["host"] else now
    STATUS[s["id"]] = {"online": online, "rtt_ms": rtt, "via": via, "checked": now, "since": since, "host": s["host"]}


async def status_loop():
    while True:
        try:
            servers = rows("SELECT id, host, port FROM servers")
            await asyncio.gather(*(check_server(s) for s in servers))
            for sid in set(STATUS) - {s["id"] for s in servers}:   # forget deleted servers
                STATUS.pop(sid, None)
        except Exception as e:   # never let one bad pass kill the loop
            print(f"status check failed: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(PING_INTERVAL)


def status_of(sid: int) -> dict | None:
    st = STATUS.get(sid)
    return {k: v for k, v in st.items() if k != "host"} if st else None


def check_soon(sid: int):
    """Check one server right away (after add/edit) instead of waiting for the next pass."""
    s = row("SELECT id, host, port FROM servers WHERE id=?", sid)
    if s:
        t = asyncio.create_task(check_server(s))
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
    u = row("""SELECT u.id, u.username, s.expires_at FROM sessions s JOIN users u ON u.id = s.user_id
               WHERE s.token_hash = ? AND s.expires_at > ?""", th, time.time())
    if u and u["expires_at"] - time.time() < SESSION_TTL / 2:      # sliding expiry while in use
        execute("UPDATE sessions SET expires_at=? WHERE token_hash=?", time.time() + SESSION_TTL, th)
    return u


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def require_user(request: Request) -> dict:
    # Cookie is SameSite=Strict; also reject state-changing requests whose Origin is another site.
    if request.method not in ("GET", "HEAD"):
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != request.headers.get("host"):
            raise HTTPException(403, "Cross-origin request refused")
    u = session_user(request)
    if not u:
        raise HTTPException(401, "Not logged in")
    return u


LOGIN_FAILS: dict[str, deque] = defaultdict(deque)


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


class PasswordChangeIn(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8)


class UserIn(BaseModel):
    username: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9._@-]+$")
    password: str = Field(min_length=8)


class PasswordSetIn(BaseModel):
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


# ---- auth endpoints (public)
@app.post("/api/login")
async def login(body: LoginIn, request: Request, response: Response):
    ip, now = client_ip(request), time.time()
    fails = LOGIN_FAILS[ip]
    while fails and fails[0] < now - LOGIN_FAIL_WINDOW:
        fails.popleft()
    if len(fails) >= LOGIN_MAX_FAILS:
        raise HTTPException(429, f"Too many failed attempts. Try again in {int(fails[0] + LOGIN_FAIL_WINDOW - now) + 1}s.")
    u = row("SELECT id, pw_hash FROM users WHERE username = ?", body.username.strip())
    if not verify_password(body.password, u["pw_hash"] if u else DUMMY_HASH) or not u:
        fails.append(now)
        await asyncio.sleep(0.5)
        raise HTTPException(401, "Wrong username or password")
    fails.clear()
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
    return {"id": user["id"], "username": user["username"]}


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
    return rows("""SELECT u.id, u.username, u.created_at, u.last_login,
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


@api.delete("/users/{uid}")
async def delete_user(uid: int, user: dict = Depends(require_user)):
    if uid == user["id"]:
        raise HTTPException(400, "You can't delete your own account")
    execute("DELETE FROM sessions WHERE user_id=?", uid)
    execute("DELETE FROM users WHERE id=?", uid)
    return {"ok": True}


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
