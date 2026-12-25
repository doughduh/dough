#!/usr/bin/env python3
"""Password-protected web terminal.

Serves a wterm page and bridges a WebSocket to one persistent PTY, so a
browser tab that reloads or reconnects lands back in the same shell.

Environment:
  DOUGH_PASSWORD  required, at least 6 characters
  DOUGH_CMD       command to run in the PTY      (default: python3 web/Session.py)
  DOUGH_CWD       directory to run it in         (default: repo root)
  HOST / PORT   listen address                 (default: 127.0.0.1:7681)

Only ever bind to loopback and put a tunnel in front of it.
"""
import asyncio
import fcntl
import hmac
import json
import os
import re
import pty
import secrets
import shlex
import signal
import struct
import subprocess
import termios
import time
from pathlib import Path

import aiohttp
from aiohttp import WSMsgType, web

import mcp

HERE = Path(__file__).resolve().parent
DIST = HERE / "node_modules" / "@wterm"
FONTS = HERE / "fonts"

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "7681"))
PASSWORD = os.environ.get("DOUGH_PASSWORD", "")
SELKIES_PORT = int(os.environ.get("SELKIES_PORT", "8081"))
CONTAINER = os.environ.get("DOUGH_CONTAINER", "norithh")
CMD = os.environ.get("DOUGH_CMD", "python3 web/Session.py")
CWD = os.environ.get("DOUGH_CWD", str(HERE.parent))

SCROLLBACK = 256 * 1024
MAX_BACKLOG = 4 * 1024 * 1024
TOKEN_TTL = 30 * 24 * 3600
MAX_TABS = 12
NAMED_TUNNEL = "^[^ ]*cloudflared tunnel --no-autoupdate run"  # anchored so pkill spares shells that mention it

RUN_ID = os.environ.get("GITHUB_RUN_ID", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
CANCEL_TOKEN = os.environ.get("DOUGH_CANCEL_TOKEN", "")
RUN_LIMIT = int(os.environ.get("DOUGH_LIMIT_SECONDS", str(6 * 3600)))
STARTED_FILE = Path(os.environ.get("DOUGH_STARTED_FILE", str(Path.home() / "dough.started")))
BOOTED = time.time()

PREBUILD_LOG = Path(os.environ.get("DOUGH_PREBUILD_LOG", str(Path.home() / "prebuild.log")))

STEP_LABELS = [
    (r"pacman -Syu", "installing system packages"),
    (r"selkies", "installing the desktop streamer"),
    (r"archlinux-java", "setting up Java"),
    (r"useradd", "creating the user"),
    (r"rustup", "installing Rust"),
    (r"pi install", "installing the pi extension"),
    (r"npm install -g|opencode", "installing coding agents"),
    (r"config\.fish", "configuring fish"),
    (r"nushell", "configuring nushell"),
    (r"x\.ai/cli", "installing the xAI CLI"),
    (r"dpath", "installing dpath"),
    (r"lantern", "installing lantern"),
    (r"oshi", "building oshi"),
    (r"perch", "building perch"),
]
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_STEP_BUILDKIT = re.compile(r"^#\d+ \[\s*(\d+)/(\d+)\]\s+(.*)$")
MAX_FAILS = 5
LOCKOUT_SECONDS = 300
COOKIE = "dough"
MAX_HITS = 120  # per minute per ip without cookie or token
HITS: dict[str, tuple[int, float]] = {}

FAILS: dict[str, tuple[int, float]] = {}


def client_ip(request: web.Request) -> str:
    return request.headers.get("CF-Connecting-IP") or request.remote or "?"


def sign(exp: str) -> str:
    return hmac.new(PASSWORD.encode(), f"session{exp}".encode(), "sha256").hexdigest()


def is_authed(request: web.Request) -> bool:
    exp, _, sig = request.cookies.get(COOKIE, "").partition(".")
    return exp.isdigit() and int(exp) > time.time() and hmac.compare_digest(sig, sign(exp))


def same_origin(request: web.Request) -> bool:
    origin = request.headers.get("Origin")
    if not origin:
        return False
    return origin.split("://", 1)[-1] == request.headers.get("Host")


def has_token(request: web.Request) -> bool:
    given = request.headers.get("X-Dough-Token") or request.path.removeprefix("/mcp/")
    return hmac.compare_digest(given.encode(), mcp.token(PASSWORD).encode())


@web.middleware
async def guard(request: web.Request, handler) -> web.StreamResponse:
    if is_authed(request):
        if request.method not in ("GET", "HEAD") and not same_origin(request):
            return web.json_response({"error": "bad origin"}, status=403)
    elif not has_token(request):
        ip = client_ip(request)
        now = time.monotonic()
        for k in [k for k, (_, end) in HITS.items() if end < now]:
            del HITS[k]
        count, end = HITS.get(ip, (0, now + 60))
        if count >= MAX_HITS:
            return web.json_response({"error": "too many requests"}, status=429)
        HITS[ip] = (count + 1, end)
    return await handler(request)


class Client:
    def __init__(self, ws: web.WebSocketResponse):
        self.ws = ws
        self.queue: asyncio.Queue = asyncio.Queue()
        self.backlog = 0
        self.dropped = False
        self.task = asyncio.ensure_future(self._pump())

    async def _pump(self) -> None:
        try:
            while True:
                kind, payload = await self.queue.get()
                if kind == "bin":
                    await self.ws.send_bytes(payload)
                    self.backlog -= len(payload)
                else:
                    await self.ws.send_str(payload)
        except (asyncio.CancelledError, ConnectionResetError):
            pass

    def _drop(self) -> None:
        self.dropped = True
        self.queue = asyncio.Queue()
        self.backlog = 0
        asyncio.ensure_future(self.ws.close())

    def send_bytes(self, data: bytes) -> None:
        if self.dropped:
            return
        if self.backlog + len(data) > MAX_BACKLOG:
            self._drop()
            return
        self.backlog += len(data)
        self.queue.put_nowait(("bin", data))

    def send_json(self, obj: dict) -> None:
        if not self.dropped:
            self.queue.put_nowait(("txt", json.dumps(obj)))

    def close(self) -> None:
        self.task.cancel()


class Session:
    """One shell (a tab), shared by every browser that has it open."""

    def __init__(self, name: str = "term", cmd: str = "", rest: str = "") -> None:
        self.name = name
        self.cmd = cmd or CMD
        self.rest = rest or CMD
        self.pid: int | None = None
        self.fd: int | None = None
        self.clients: set[Client] = set()
        self.scrollback = bytearray()
        self.pending = bytearray()
        self.writer_on = False
        self.done = False
        self.used = False

    @property
    def alive(self) -> bool:
        return self.pid is not None

    def spawn(self, cols: int, rows: int) -> None:
        pid, fd = pty.fork()
        if pid == 0:
            try:
                fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
                os.chdir(CWD)
                env = dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor")
                env.pop("DOUGH_PASSWORD", None)
                os.execvpe("bash", ["bash", "-lc", self.cmd], env)
            except BaseException:
                pass
            os._exit(127)
        self.pid, self.fd = pid, fd
        self.cmd = self.rest
        self.scrollback.clear()
        os.set_blocking(fd, False)
        asyncio.get_running_loop().add_reader(fd, self._on_readable)

    def _on_readable(self) -> None:
        try:
            data = os.read(self.fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self._reap()
            return
        if b"\x1b[c" in data or b"\x1b[0c" in data:
            self.write(b"\x1b[?62;22c")
        self.scrollback += data
        if b"\x1b]777;done\x07" in data:
            self.done = True
        if len(self.scrollback) > SCROLLBACK * 2:
            del self.scrollback[: len(self.scrollback) - SCROLLBACK]
        for c in list(self.clients):
            c.send_bytes(data)

    def _reap(self) -> None:
        loop = asyncio.get_running_loop()
        fd, pid = self.fd, self.pid
        loop.remove_reader(fd)
        if self.writer_on:
            loop.remove_writer(fd)
            self.writer_on = False
        try:
            os.close(fd)
        except OSError:
            pass
        self.pid = self.fd = None
        self.pending.clear()
        self._wait(pid, 0)

    def _wait(self, pid: int, tries: int) -> None:
        try:
            done, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            done, status = pid, 0
        if not done and tries < 50:
            asyncio.get_running_loop().call_later(0.1, self._wait, pid, tries + 1)
            return
        if not done:
            self._signal(pid, signal.SIGKILL)
        code = os.waitstatus_to_exitcode(status) if done else -1
        for c in list(self.clients):
            c.send_json({"type": "exit", "code": code})

    def restart(self, name: str, cmd: str, rest: str) -> None:
        size = struct.pack("HHHH", 30, 120, 0, 0)
        if self.alive:
            loop = asyncio.get_running_loop()
            size = fcntl.ioctl(self.fd, termios.TIOCGWINSZ, size)
            loop.remove_reader(self.fd)
            if self.writer_on:
                loop.remove_writer(self.fd)
                self.writer_on = False
            self._signal(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)
            os.close(self.fd)
            self.pid = self.fd = None
        self.pending.clear()
        self.name, self.cmd, self.rest = name, cmd, rest
        self.done = self.used = False
        for c in list(self.clients):
            c.send_bytes(f"\x1bc\x1b]0;{name}\x07".encode())
        rows, cols = struct.unpack("HHHH", size)[:2]
        self.spawn(cols, rows)

    def write(self, data: bytes) -> None:
        if not self.alive:
            return
        self.pending += data
        self._flush()

    def _flush(self) -> None:
        loop = asyncio.get_running_loop()
        while self.pending and self.alive:
            try:
                n = os.write(self.fd, self.pending)
            except BlockingIOError:
                if not self.writer_on:
                    loop.add_writer(self.fd, self._flush)
                    self.writer_on = True
                return
            except OSError:
                self.pending.clear()
                return
            del self.pending[:n]
        if self.writer_on and self.alive:
            loop.remove_writer(self.fd)
            self.writer_on = False

    def resize(self, cols: int, rows: int, px: int = 0, py: int = 0) -> None:
        if not self.alive:
            self.spawn(cols, rows)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, px, py))

    def kill(self) -> None:
        if not self.alive:
            return
        pid = self.pid
        for sig, delay in ((signal.SIGHUP, 0), (signal.SIGKILL, 3)):
            if delay:
                asyncio.get_running_loop().call_later(delay, self._signal_if_current, pid, sig)
            else:
                self._signal(pid, sig)

    def _signal_if_current(self, pid: int, sig: int) -> None:
        if self.pid == pid:
            self._signal(pid, sig)

    @staticmethod
    def _signal(pid: int, sig: int) -> None:
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def shutdown(self) -> None:
        self.kill()
        for c in list(self.clients):
            asyncio.ensure_future(c.ws.close())


SESSIONS: dict[str, Session] = {}


def new_session(name: str = "dev", cmd: str = "", rest: str = "") -> tuple[str, Session]:
    sid = secrets.token_hex(4)
    SESSIONS[sid] = Session(name, cmd, rest)
    return sid, SESSIONS[sid]


def tab_json(sid: str, s: Session) -> dict:
    return {"id": sid, "num": list(SESSIONS).index(sid) + 1, "name": s.name, "alive": s.alive}


async def index(request: web.Request) -> web.Response:
    return web.Response(
        body=(HERE / "index.html").read_bytes(),
        content_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


async def health(request: web.Request) -> web.Response:
    return web.Response(text="ok")


async def me(request: web.Request) -> web.Response:
    return web.json_response({"ok": is_authed(request)})


async def mcp_link(request: web.Request) -> web.Response:
    if not is_authed(request):
        return web.Response(status=401)
    return web.json_response({"path": f"/mcp/{mcp.token(PASSWORD)}"})


async def login(request: web.Request) -> web.Response:
    if not same_origin(request):
        return web.json_response({"error": "bad origin"}, status=403)
    try:
        data = await request.json()
    except Exception:
        data = {}
    ip = client_ip(request)
    now = time.monotonic()
    for k in [k for k, (_, until) in FAILS.items() if until < now]:
        del FAILS[k]
    count, locked_until = FAILS.get(ip, (0, 0.0))
    if count >= MAX_FAILS and now < locked_until:
        return web.json_response({"error": "too many attempts, try later"}, status=429)
    given = str(data.get("password", "")).encode()
    if hmac.compare_digest(given, PASSWORD.encode()):
        FAILS.pop(ip, None)
        exp = str(int(time.time()) + TOKEN_TTL)
        token = f"{exp}.{sign(exp)}"
        resp = web.json_response({"ok": True})
        resp.set_cookie(
            COOKIE,
            token,
            httponly=True,
            samesite="Strict",
            secure=request.headers.get("X-Forwarded-Proto") == "https",
            path="/",
            max_age=TOKEN_TTL,
        )
        return resp
    FAILS[ip] = (count + 1, now + LOCKOUT_SECONDS)
    await asyncio.sleep(1)
    return web.json_response({"error": "wrong password"}, status=401)


async def tabs_list(request: web.Request) -> web.Response:
    if not is_authed(request):
        return web.Response(status=401)
    return web.json_response({"tabs": [tab_json(i, s) for i, s in SESSIONS.items()]})


async def tabs_create(request: web.Request) -> web.Response:
    if not is_authed(request):
        return web.Response(status=401)
    if not same_origin(request):
        return web.json_response({"error": "bad origin"}, status=403)
    if len(SESSIONS) >= MAX_TABS:
        return web.json_response({"error": f"max {MAX_TABS} tabs"}, status=429)
    sid, s = new_session()
    return web.json_response(tab_json(sid, s))


async def job_create(request: web.Request) -> web.Response:
    if not hmac.compare_digest(request.headers.get("X-Dough-Token", ""), mcp.token(PASSWORD)):
        return web.Response(status=401)
    form = await request.post()
    cmd, cwd = str(form.get("cmd", "")).strip(), str(form.get("cwd", ""))
    if not cmd:
        return web.Response(status=400)
    sid = next((i for i, s in SESSIONS.items() if s.done and not s.used), None)
    if not sid and len(SESSIONS) >= MAX_TABS:
        return web.Response(status=429, text=f"max {MAX_TABS} tabs")
    cwd = cwd if cwd.startswith("/") else mcp.WORKDIR
    sid = sid or new_session()[0]
    pid = f"/tmp/job-{sid}.pid"
    # killing docker exec leaves the old shell running inside the container
    inner = f"[ -f {pid} ] && kill -HUP $(cat {pid}) 2>/dev/null; echo $$ > {pid}; printf '\\033[2m$ %s\\033[0m\\n' {shlex.quote(cmd)}; bash -c {shlex.quote(cmd)}; printf '\\033]777;done\\007'; exec fish"
    shell = (f"docker exec -it -u {mcp.USER} -w {shlex.quote(cwd)} -e DOUGH_MCP -e COLORTERM=truecolor "
             f"-e SHELL=/usr/bin/fish {mcp.CONTAINER}")
    SESSIONS[sid].restart(cmd[:24], f"{shell} bash -c {shlex.quote(inner)}", f"{shell} fish")
    return web.Response(text=str(list(SESSIONS).index(sid) + 1))


ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\r")


async def job_out(request: web.Request) -> web.Response:
    if not hmac.compare_digest(request.headers.get("X-Dough-Token", ""), mcp.token(PASSWORD)):
        return web.Response(status=401)
    tabs = list(SESSIONS.values())
    n = int(request.match_info["n"])
    if not 1 <= n <= len(tabs):
        return web.Response(status=404)
    s = tabs[n - 1]
    state = "done" if s.done else "running" if s.alive else "exited"
    return web.Response(text=ANSI.sub("", s.scrollback.decode(errors="replace")) + f"\n[{state}]")


async def detach(request: web.Request) -> web.Response:
    """Move this runner to a quick tunnel so the next one gets the fixed address."""
    if not hmac.compare_digest(request.headers.get("X-Dough-Token", ""), mcp.token(PASSWORD)):
        return web.Response(status=401)
    if subprocess.run(["pgrep", "-f", NAMED_TUNNEL], stdout=subprocess.DEVNULL).returncode:
        return web.Response(status=400, text="not on the fixed address\n")
    log = Path.home() / "cloudflared-quick.log"
    with log.open("w") as f:
        proc = subprocess.Popen(
            [str(Path.home() / "cloudflared"), "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{PORT}"],
            stdin=subprocess.DEVNULL, stdout=f, stderr=f, start_new_session=True,
        )
    for _ in range(45):
        await asyncio.sleep(1)
        if url := re.search(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com", log.read_text()):
            break
    else:
        proc.kill()
        return web.Response(status=502, text="no quick tunnel, still on the fixed address\n")
    link = f"{url[0]}/mcp/{mcp.token(PASSWORD)}"
    (Path.home() / "mcp.link").write_text(link + "\n")
    os.environ["DOUGH_MCP"] = link
    # this reply may be going out through the old tunnel
    asyncio.get_running_loop().call_later(10, subprocess.run, ["pkill", "-f", NAMED_TUNNEL])
    return web.Response(text=url[0] + "\n")


async def tabs_close(request: web.Request) -> web.Response:
    if not is_authed(request):
        return web.Response(status=401)
    if not same_origin(request):
        return web.json_response({"error": "bad origin"}, status=403)
    sid = request.match_info["id"]
    if sid == next(iter(SESSIONS), None):
        return web.json_response({"error": "first tab stays"}, status=400)
    s = SESSIONS.pop(sid, None)
    if s is None:
        return web.json_response({"error": "no such tab"}, status=404)
    s.shutdown()
    return web.json_response({"ok": True})


def run_left() -> int | None:
    """Seconds until the run's time limit, or None when not running in Actions."""
    if not RUN_ID:
        return None
    try:
        started = float(STARTED_FILE.read_text().strip())
    except (OSError, ValueError):
        started = BOOTED
    return max(0, int(started + RUN_LIMIT - time.time()))


def build_progress() -> dict:
    """Where the container build is, read from the end of its log."""
    try:
        with open(PREBUILD_LOG, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 200_000))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return {"state": "waiting"}
    lines = [_ANSI.sub("", l).rstrip() for l in text.splitlines()]

    if any(l == "Dough container is ready." for l in lines):
        return {"state": "ready"}

    step = total = 0
    cmd = ""
    for l in lines:
        m = _STEP_BUILDKIT.match(l)
        if m:
            step, total, cmd = int(m.group(1)), int(m.group(2)), m.group(3)

    if any(l.startswith(("Image built.", "Starting container")) for l in lines):
        return {"state": "starting"}
    if total:
        label = next((lab for rx, lab in STEP_LABELS if re.search(rx, cmd)), cmd[:48])
        return {"state": "building", "step": step, "of": total, "label": label}
    if any(l.startswith("Building image") for l in lines):
        return {"state": "building", "label": "pulling the base image"}
    return {"state": "waiting"}


async def build_status(request: web.Request) -> web.Response:
    info = build_progress()
    body = "".join(f"{k}={v}\n" for k, v in info.items())
    return web.Response(text=body, content_type="text/plain", headers={"Cache-Control": "no-store"})


async def run_info(request: web.Request) -> web.Response:
    if not is_authed(request):
        return web.Response(status=401)
    return web.json_response({
        "left": run_left(),
        "stoppable": bool(RUN_ID and REPO and CANCEL_TOKEN),
    })


async def run_stop(request: web.Request) -> web.Response:
    if not is_authed(request):
        return web.Response(status=401)
    if not same_origin(request):
        return web.json_response({"error": "bad origin"}, status=403)
    if not (RUN_ID and REPO and CANCEL_TOKEN):
        return web.json_response({"error": "can't stop it from here"}, status=400)
    try:
        proc = await asyncio.create_subprocess_exec(
            "gh", "run", "cancel", RUN_ID, "-R", REPO,
            env=dict(os.environ, GH_TOKEN=CANCEL_TOKEN),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        code = await asyncio.wait_for(proc.wait(), timeout=30)
    except (OSError, asyncio.TimeoutError):
        return web.json_response({"error": "cancel failed"}, status=502)
    if code != 0:
        return web.json_response({"error": "cancel failed"}, status=502)
    return web.json_response({"ok": True})


async def ws_handler(request: web.Request) -> web.StreamResponse:
    if not is_authed(request):
        return web.Response(status=401)
    if not same_origin(request):
        return web.Response(status=403)
    session = SESSIONS.get(request.query.get("tab", ""))
    if session is None:
        return web.Response(status=404)

    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1 << 20)
    await ws.prepare(request)
    client = Client(ws)
    if session.alive and session.scrollback:
        client.send_bytes(bytes(session.scrollback))
    session.clients.add(client)
    try:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                session.used |= session.done and b"\r" in msg.data
                session.write(msg.data)
            elif msg.type == WSMsgType.TEXT:
                try:
                    ctrl = json.loads(msg.data)
                    if ctrl.get("type") == "resize":
                        cols, rows = int(ctrl["cols"]), int(ctrl["rows"])
                        if 1 <= cols <= 1000 and 1 <= rows <= 1000:
                            session.resize(cols, rows, min(int(ctrl.get("px", 0)), 65535), min(int(ctrl.get("py", 0)), 65535))
                except (ValueError, KeyError, TypeError):
                    pass
    finally:
        session.clients.discard(client)
        client.close()
    return ws


DESKTOP_START = asyncio.Lock()
UPSTREAM: aiohttp.ClientSession | None = None
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "host", "content-length", "cookie", "origin",
       "sec-websocket-key", "sec-websocket-version", "sec-websocket-extensions", "sec-websocket-protocol"}


PAGE_SCRIPT = (b'<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22/%3E"><script>(()=>{const T="Display",I="data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22/%3E";'
               b'const fix=()=>{if(document.title!==T)document.title=T;'
               b'document.querySelectorAll("link[rel*=icon]").forEach(l=>{if(l.getAttribute("href")!==I)l.setAttribute("href",I)})};'
               b'fix();new MutationObserver(fix).observe(document.head,{childList:true,subtree:true,characterData:true,attributes:true,attributeFilter:["href"]});})()</script>')


def rewrite_page(body: bytes) -> bytes:
    body = re.sub(rb"<title>.*?</title>", b"<title>Display</title>", body, count=1, flags=re.S)
    body = re.sub(rb'<link[^>]*rel="[^"]*icon[^"]*"[^>]*>', b"", body)
    return body.replace(b"</head>", PAGE_SCRIPT + b"</head>", 1)


async def desktop_start() -> None:
    async with DESKTOP_START:
        proc = await asyncio.create_subprocess_exec(
            "docker", "exec", "-u", "norith", CONTAINER, "wayland-browser", "start",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), 60)


async def display(request: web.Request) -> web.StreamResponse:
    """Reverse proxy to Selkies in the container, behind the login cookie."""
    global UPSTREAM
    tail = request.match_info.get("tail", "")
    if not is_authed(request):
        if not tail:
            raise web.HTTPFound("/")
        return web.Response(status=401)
    is_ws = request.headers.get("Upgrade", "").lower() == "websocket"
    if is_ws and not same_origin(request):
        return web.Response(status=403)
    try:
        if is_ws or not tail:
            await desktop_start()
    except (OSError, asyncio.TimeoutError):
        return web.Response(status=502)
    if UPSTREAM is None:
        UPSTREAM = aiohttp.ClientSession(auto_decompress=False, timeout=aiohttp.ClientTimeout(total=None, sock_connect=5))
    url = f"http://127.0.0.1:{SELKIES_PORT}{request.path_qs}"
    headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP}
    if not tail and not is_ws:
        for k in [k for k in headers if k.lower() in ("accept-encoding", "if-none-match", "if-modified-since")]:
            del headers[k]
        headers["Accept-Encoding"] = "identity"

    if not is_ws:
        try:
            async with UPSTREAM.request(request.method, url, data=await request.read(), headers=headers, allow_redirects=False) as r:
                body = await r.read()
                out = {k: v for k, v in r.headers.items() if k.lower() not in HOP}
                if not tail and r.status == 200 and r.headers.get("Content-Type", "").startswith("text/html"):
                    body = rewrite_page(body)
                    out = {k: v for k, v in out.items() if k.lower() not in ("etag", "last-modified", "content-encoding")}
                return web.Response(status=r.status, body=body, headers=out)
        except aiohttp.ClientError:
            return web.Response(status=502)

    protos = [x.strip() for x in request.headers.get("Sec-WebSocket-Protocol", "").split(",") if x.strip()]
    try:
        up = await UPSTREAM.ws_connect(url, protocols=protos, headers=headers, max_msg_size=0, heartbeat=20)
    except aiohttp.ClientError:
        return web.Response(status=502)
    ws = web.WebSocketResponse(protocols=tuple(protos), heartbeat=20, max_msg_size=0)
    await ws.prepare(request)

    async def pump(src, dst) -> None:
        async for msg in src:
            if msg.type == WSMsgType.TEXT:
                await dst.send_str(msg.data)
            elif msg.type == WSMsgType.BINARY:
                await dst.send_bytes(msg.data)
            else:
                break

    tasks = [asyncio.create_task(pump(ws, up)), asyncio.create_task(pump(up, ws))]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        await up.close()
        await ws.close()
    return ws


async def display_root(request: web.Request) -> web.Response:
    raise web.HTTPFound("/display/")


async def on_cleanup(app: web.Application) -> None:
    if UPSTREAM:
        await UPSTREAM.close()
    for s in list(SESSIONS.values()):
        s.kill()


def make_app() -> web.Application:
    app = web.Application(middlewares=[guard])
    new_session()
    app.router.add_get("/", index)
    app.router.add_get(r"/{tab:\d+}", index)
    app.router.add_get("/health", health)
    app.router.add_get("/api/me", me)
    app.router.add_get("/api/mcp", mcp_link)
    app.router.add_post("/api/login", login)
    app.router.add_get("/api/tabs", tabs_list)
    app.router.add_post("/api/tabs", tabs_create)
    app.router.add_delete("/api/tabs/{id}", tabs_close)
    app.router.add_get("/api/status", build_status)
    app.router.add_get("/api/run", run_info)
    app.router.add_post("/api/job", job_create)
    app.router.add_get(r"/api/job/{n:\d+}", job_out)
    app.router.add_post("/api/stop", run_stop)
    app.router.add_post("/api/detach", detach)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/display", display_root)
    app.router.add_route("*", "/display/{tail:.*}", display)
    app.router.add_static("/wterm", DIST)
    FONTS.mkdir(exist_ok=True)
    app.router.add_static("/fonts", FONTS)
    app.add_routes(mcp.routes(PASSWORD, is_authed))
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    if len(PASSWORD) < 6:
        raise SystemExit("DOUGH_PASSWORD must be set and at least 6 characters long")
    if not DIST.is_dir():
        raise SystemExit(f"{DIST} missing. Run: npm install   (in {HERE})")
    mcp.publish_token(PASSWORD)
    web.run_app(make_app(), host=HOST, port=PORT, print=None, access_log=None)
