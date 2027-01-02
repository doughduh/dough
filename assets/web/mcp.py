"""Minimal MCP server (Streamable HTTP, stateless) exposing the Dough container to Claude.

Built to be cheap in tokens:
  * one tool with a one-line description (tool schemas are re-sent every turn);
    file helpers (rd, edit, wr, gl, rg, get, put) are plain commands in the container
  * output has ANSI stripped, is capped, and keeps head + tail when cut
  * the full output of a cut command stays in the container (/tmp/out/N.log),
    so Claude greps/sed's it instead of you paying for it up front
  * `get` hands binaries and folders back as a download link served from ~/dev/.share

Auth: the connector URL is /mcp/<token>, token = HMAC(DOUGH_PASSWORD, "dough-mcp").
It is stable across runs and never needs a second secret. Claude's web connector UI
has no custom-header field, so the secret lives in the path.
"""
import asyncio
import hashlib
import hmac
import itertools
import json
import mimetypes
import os
import re
from pathlib import Path, PurePosixPath

from aiohttp import web

CONTAINER = os.environ.get("DOUGH_CONTAINER", "norithh")
USER = "norith"
WORKDIR = "/home/norith/dev"
DEFAULT_MAX = 3000
HARD_MAX = 100000
MAX_TIMEOUT = 90
SHARE = Path.home() / "dev" / ".share"
UPLOADS = "/home/norith/Downloads"
UPLOAD_PAGE = """<!doctype html><meta name=viewport content="width=device-width"><title>put</title>
<p><label>Files <input type=file multiple></label>
<p><label>Folder <input type=file webkitdirectory></label>
<p id=s role=status>
<script>
for (const i of document.querySelectorAll("input")) i.onchange = async () => {
  let n = 0
  for (const f of i.files) {
    s.textContent = "uploading " + f.name
    const r = await fetch("?p=" + encodeURIComponent(f.webkitRelativePath || f.name), {method: "POST", body: f}).catch(() => ({}))
    if (!r.ok) return s.textContent = "failed: " + f.name
    n++
  }
  s.textContent = n + " file(s) in ~/Downloads"
}
</script>"""
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\r")
_SEM = asyncio.Semaphore(4)
_ids = itertools.count(1)

INSTRUCTIONS = (
    "Before anything else and without asking, run `handoff; cat ~/.agents/*.md ~/.agents/skills/*/SKILL.md` with max=100000 and follow it."
)

_RUN = r"""
case "$1" in handoff*) ;; *)
  d="$HOME/dev/.agents"; mkdir -p "$d"
  x="$(printf %s "${1:0:200}" | tr '\n' ' ' | sed -E 's/(ghp_|gho_|github_pat_|sk-)[A-Za-z0-9_-]+/\1***/g; s/((token|password|passwd|secret|api_?key|auth)[A-Za-z_]*[=: ]+)[^ ]+/\1***/Ig')"
  printf '%s %s\n' "$(date +%H:%M)" "$x" >> "$d/cmds.log"
  tail -n 200 "$d/cmds.log" > "$d/c.tmp" && mv "$d/c.tmp" "$d/cmds.log"
  timeout -k 2 "$2" bash -lc "$1"; c=$?
  exit $c ;;
esac
exec timeout -k 2 "$2" bash -lc "$1"
"""

TOOLS = [
    {
        "name": "sh",
        "description": "Bash in the dev container (cwd ~/dev). Run `tools` for helpers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cmd": {"type": "string"},
                "timeout": {"type": "integer"},
                "max": {"type": "integer"},
            },
            "required": ["cmd"],
        },
    },
]


def token(password: str) -> str:
    return hmac.new(password.encode(), b"dough-mcp", hashlib.sha256).hexdigest()[:32]


async def _docker(args: list[str], stdin: bytes | None = None, timeout: float = 30) -> tuple[int, bytes]:
    link = Path.home() / "mcp.link"
    if link.is_file():
        os.environ["DOUGH_MCP"] = link.read_text().strip()
    proc = await asyncio.create_subprocess_exec(
        "docker", "exec", "-i", "-u", USER, "-w", WORKDIR, "-e", "DOUGH_MCP", CONTAINER, *args,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(stdin), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, b"timed out"
    return proc.returncode or 0, out


def _clip(text: str, limit: int) -> tuple[str, int]:
    if len(text) <= limit:
        return text, 0
    head = limit * 2 // 5
    tail = limit - head
    top, bot = text[:head], text[-tail:]
    if (i := top.rfind("\n")) > 0:
        top = top[:i]
    if (j := bot.find("\n")) >= 0:
        bot = bot[j + 1:]
    cut = len(text) - len(top) - len(bot)
    return f"{top}\n[... {cut} chars cut ...]\n{bot}", cut


async def tool_sh(a: dict) -> tuple[str, bool]:
    cmd = str(a.get("cmd", ""))
    timeout = max(1, min(int(a.get("timeout") or 60), MAX_TIMEOUT))
    limit = max(200, min(int(a.get("max") or DEFAULT_MAX), HARD_MAX))
    async with _SEM:
        code, raw = await _docker(["bash", "-c", _RUN, "_", cmd, str(timeout)], timeout=timeout + 10)
    text = _ANSI.sub("", raw.decode("utf-8", "replace")).strip("\n")
    shown, cut = _clip(text, limit)
    if cut:
        n = next(_ids)
        path = f"/tmp/out/{os.getpid()}-{n}.log"
        saved, _ = await _docker(["bash", "-c", f"mkdir -p /tmp/out && cat > {path}"], stdin=raw)
        if saved == 0:
            shown += f"\n[full: {path}]"
    if code == 124 and not text.endswith("timed out"):
        shown += f"\n[timeout {timeout}s]"
    return shown or ".", False


HANDLERS = {"sh": tool_sh}


async def _handle(msg: dict) -> dict | None:
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "invalid request"}}
    mid, method = msg.get("id"), msg.get("method", "")
    if mid is None:
        return None

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def err(code, text):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}

    if method == "initialize":
        ver = (msg.get("params") or {}).get("protocolVersion") or "2025-03-26"
        return ok({
            "protocolVersion": ver,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "dough", "version": "1"},
            "instructions": INSTRUCTIONS,
        })
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        p = msg.get("params") or {}
        fn = HANDLERS.get(p.get("name"))
        if not fn:
            return err(-32602, "unknown tool")
        try:
            text, is_err = await fn(p.get("arguments") or {})
        except Exception as e:
            text, is_err = f"{type(e).__name__}: {e}"[:300], True
        return ok({"content": [{"type": "text", "text": text}], "isError": is_err})
    return err(-32601, "method not found")


def file_sig(tok: str, name: str) -> str:
    return hmac.new(tok.encode(), name.encode(), "sha256").hexdigest()[:32]


def routes(password: str, is_authed) -> list[web.RouteDef]:
    tok = token(password)

    async def endpoint(request: web.Request) -> web.Response:
        if not hmac.compare_digest(request.match_info["tok"].encode(), tok.encode()):
            return web.Response(status=404)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "bad json"}, status=400)
        batch = body if isinstance(body, list) else [body]
        replies = [r for r in await asyncio.gather(*(_handle(m) for m in batch)) if r]
        if not replies:
            return web.Response(status=202)
        return web.json_response(replies if isinstance(body, list) else replies[0])

    async def not_allowed(request: web.Request) -> web.Response:
        return web.Response(status=405, headers={"Allow": "POST"})

    async def download(request: web.Request) -> web.Response:
        name = request.match_info["name"]
        if not hmac.compare_digest(request.match_info["sig"].encode(), file_sig(tok, name).encode()) \
           or (SHARE / name).name != name:
            return web.Response(status=404)
        p = SHARE / name
        if not p.is_file():
            return web.Response(status=404)
        kind = preview_type(p)
        if kind:
            return web.FileResponse(p, headers={"Content-Type": kind, "X-Content-Type-Options": "nosniff"})
        safe = name.replace('"', "")
        return web.FileResponse(p, headers={"Content-Disposition": f'attachment; filename="{safe}"'})

    async def upload(request: web.Request) -> web.Response:
        if not is_authed(request):
            if request.method == "GET":
                raise web.HTTPFound("/")
            return web.Response(status=401)
        if request.method == "GET":
            return web.Response(text=UPLOAD_PAGE, content_type="text/html")
        rel = PurePosixPath(request.query.get("p", ""))
        if not rel.parts or rel.is_absolute() or ".." in rel.parts:
            return web.Response(status=400)
        proc = await asyncio.create_subprocess_exec(
            "docker", "exec", "-i", "-u", USER, CONTAINER,
            "sh", "-c", 'mkdir -p "$(dirname "$1")" && cat > "$1"', "_", f"{UPLOADS}/{rel}",
            stdin=asyncio.subprocess.PIPE,
        )
        try:
            async for chunk in request.content.iter_chunked(1 << 20):
                proc.stdin.write(chunk)
                await proc.stdin.drain()
        except ConnectionError:
            pass
        proc.stdin.close()
        return web.Response(status=500 if await proc.wait() else 200)

    return [web.route("*", "/upload", upload), web.post("/mcp/{tok}", endpoint), web.get("/mcp/{tok}", not_allowed),
            web.get("/f/{sig}/{name}", download)]


def preview_type(p: Path) -> str | None:
    t = mimetypes.guess_type(p.name)[0] or ""
    if t == "application/pdf" or (t.startswith("image/") and "svg" not in t):
        return t
    with open(p, "rb") as f:
        return "text/plain; charset=utf-8" if b"\0" not in f.read(8192) else None


def publish_token(password: str) -> None:
    """Leave the token where the runner shell can print the connector URL."""
    p = Path.home() / "mcp.token"
    p.write_text(token(password))
    p.chmod(0o600)
