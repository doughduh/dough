// Sits in front of the tunnel. While the runner is up it is a pass-through; while it is down,
// a page asks for the password and starts the GitHub workflow, then waits and opens the terminal.
const BUSY = ["queued", "in_progress", "waiting", "requested", "pending"];
const enc = new TextEncoder();

const json = (body, status = 200) => Response.json(body, { status, headers: { "Cache-Control": "no-store" } });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// compared as digests so the length of the password doesn't leak
async function same(a, b) {
  const key = await crypto.subtle.importKey("raw", enc.encode("cmp"), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const [x, y] = await Promise.all([a, b].map(async (v) => new Uint8Array(await crypto.subtle.sign("HMAC", key, enc.encode(v)))));
  return x.reduce((acc, v, i) => acc | (v ^ y[i]), 0) === 0;
}

const gh = (env, path, init = {}) =>
  fetch(`https://api.github.com/repos/${env.REPO}${path}`, {
    ...init,
    headers: {
      Authorization: `Bearer ${env.GH_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "dough-gate",
    },
  });

async function latestRun(env) {
  const r = await gh(env, `/actions/workflows/${env.WORKFLOW}/runs?per_page=5&event=workflow_dispatch`);
  if (!r.ok) return null;
  const runs = (await r.json()).workflow_runs ?? [];
  return runs.find((x) => BUSY.includes(x.status)) ?? runs[0] ?? null;
}

async function isUp(url) {
  try {
    const r = await fetch(new URL("/healthz", url), { signal: AbortSignal.timeout(4000) });
    return r.ok;
  } catch {
    return false;
  }
}

async function status(url, env) {
  const [up, run] = await Promise.all([isUp(url), latestRun(env)]);
  return json({ up, run: run && { status: run.status, conclusion: run.conclusion } });
}

async function go(request, env, url) {
  const origin = request.headers.get("Origin");
  if (!origin || new URL(origin).host !== url.host) return json({ error: "bad origin" }, 403);
  const { password = "" } = await request.json().catch(() => ({}));
  if (!(await same(String(password), env.START_PASSWORD))) {
    await sleep(1000);
    return json({ error: "wrong password" }, 401);
  }
  const run = await latestRun(env);
  if (run && BUSY.includes(run.status)) return json({ ok: true, started: false });
  const r = await gh(env, `/actions/workflows/${env.WORKFLOW}/dispatches`, {
    method: "POST",
    body: JSON.stringify({ ref: env.REF }),
  });
  if (!r.ok) return json({ error: `github said ${r.status}` }, 502);
  return json({ ok: true, started: true });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/__start") return new Response(PAGE, { headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" } });
    if (url.pathname === "/__start/status") return status(url, env);
    if (url.pathname === "/__start/go" && request.method === "POST") return go(request, env, url);

    const res = await fetch(request);
    // 530 is what Cloudflare answers when no tunnel is connected
    if (res.status === 530 && request.method === "GET" && (request.headers.get("Accept") || "").includes("text/html")) {
      return Response.redirect(new URL("/__start", url), 302);
    }
    return res;
  },
};

const PAGE = `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Dough</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  :root { color-scheme: dark; --bg: #101318; --fg: #EAEFF5; --dim: #8b95a5; --accent: #E37B66; }
  html, body { height: 100%; margin: 0; }
  body { background: var(--bg); color: var(--fg); font: 14px/1.5 ui-monospace, "JetBrains Mono", Menlo, monospace;
         display: flex; align-items: center; justify-content: center; }
  main { width: min(320px, 86vw); }
  h1 { font-size: 14px; font-weight: 700; margin: 0 0 14px; letter-spacing: .08em; }
  form { display: flex; gap: 8px; }
  input { flex: 1; min-width: 0; background: transparent; color: inherit; border: 1px solid #2c3342; border-radius: 4px;
          padding: 8px 10px; font: inherit; outline: none; }
  input:focus { border-color: var(--accent); }
  button { background: transparent; color: var(--dim); border: 1px solid #2c3342; border-radius: 4px; padding: 8px 12px; font: inherit; cursor: pointer; }
  button:hover { color: var(--fg); }
  #msg { margin-top: 12px; color: var(--dim); min-height: 1.5em; }
  #msg.err { color: var(--accent); }
</style></head>
<body><main>
  <h1>dough</h1>
  <form id="f"><input id="pw" type="password" placeholder="password" autocomplete="current-password" autofocus><button>start</button></form>
  <div id="msg"></div>
</main>
<script>
const $ = (id) => document.getElementById(id);
const msg = (t, err) => { $('msg').textContent = t; $('msg').className = err ? 'err' : ''; };
let t0 = 0, timer = 0;

async function poll() {
  let s;
  try { s = await (await fetch('/__start/status', { cache: 'no-store' })).json(); } catch { return; }
  if (s.up) { clearInterval(timer); msg('ready'); location.replace('/'); return; }
  const r = s.run;
  if (r && r.status !== 'completed') {
    $('f').hidden = true;
    msg((r.status === 'queued' ? 'waiting for a runner' : 'starting') + ' ' + Math.round((Date.now() - t0) / 1000) + 's');
  } else if (t0) {
    clearInterval(timer); t0 = 0; $('f').hidden = false;
    msg('the runner stopped before it came up (' + ((r && r.conclusion) || 'no run') + ')', true);
  }
}
const watch = () => { t0 = t0 || Date.now(); clearInterval(timer); timer = setInterval(poll, 3000); poll(); };

$('f').addEventListener('submit', async (e) => {
  e.preventDefault();
  if (!$('pw').value) return;
  msg('starting');
  const r = await fetch('/__start/go', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ password: $('pw').value }) });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) return msg(j.error || 'failed', true);
  $('pw').value = '';
  watch();
});

// opened while a run is already going, or the runner is already up
fetch('/__start/status', { cache: 'no-store' }).then((r) => r.json()).then((s) => {
  if (s.up || (s.run && s.run.status !== 'completed')) watch();
}).catch(() => {});
</script></body></html>`;
