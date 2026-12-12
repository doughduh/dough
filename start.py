#!/usr/bin/env python3
"""start.py - open a shell on the Dough runner, in your browser.

  ./start.py          start a runner, wait until its container is built, then print
                        the link to its web terminal. If a runner is already up you
                        get a menu: reuse it, or start another one
  ./start.py --open   same, and open the link in your browser
  ./start.py stop     stop a runner (a menu when more than one is up)
  ./start.py -a NAME  use that gh account (asked from a menu when several are logged in)

Needs: gh (logged in). Log in on the page with the pass repo secret.
The link is a Cloudflare quick tunnel (changes every run) unless the cf_token secret
and OIR_URL variable are set: then it is that fixed address. 6h at most.
"""
import atexit, json, os, select, shutil, subprocess, sys, tempfile, termios, time, tty, webbrowser
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO = "doughduh/dough"
WORKFLOW = "Release.yml"
WAIT_LINK = 1200
GH_POLL = 3
LIMIT = 21600
PHASES = ["waiting for a runner", "starting the runner", "opening the tunnel", "building the container"]
STEPS = {
    1: ("Record start time", "Check secrets", "Clone repo", "Store GitHub token"),
    2: ("Pre-build dev container", "Fetch JetBrainsMono", "Start web terminal", "Open a Cloudflare", "Publish the link"),
    3: ("Wait for the container",),
    4: ("Keep runner alive", "Diagnostics", "Upload logs"),
}
FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

TTY = sys.stderr.isatty()
DIM, BOLD, ACC, RST = ("\033[2m", "\033[1m", "\033[38;2;227;123;102m", "\033[0m") if TTY else ("",) * 4
BLOCK = 46


def _margins():
    cols, rows = shutil.get_terminal_size()
    return " " * max(0, (cols - BLOCK) // 2), max(0, (rows - 8) // 2)


PAD, TOP = _margins() if TTY else ("", 0)
live = False
done_lines = 0


def out(s):
    sys.stderr.write(s)
    sys.stderr.flush()


def say(s=""):
    if s.startswith("\r\033[2K"):
        s = "\r\033[2K" + PAD + s[5:]
    elif s:
        s = PAD + s
    out(s + "\n")


def warn(s):
    say(f"{DIM}! {s}{RST}")


def cursor(show):
    if TTY:
        out("\033[?25h" if show else "\033[?25l")


def clear():
    global live
    if live:
        out("\r\033[2K\n\033[2K\n\033[2K\033[2A\r")
        live = False


def die(s):
    clear()
    say(f"x {s}")
    sys.exit(1)


def draw(*lines):
    global live
    if TTY:
        cursor(False)
        out("\r\033[2K%s\n\033[2K%s\n\033[2K%s\033[2A\r" % tuple(PAD + l for l in lines))
        live = True


def clock(s):
    return f"{s}s" if s < 60 else f"{s // 60}m{s % 60:02d}s"


def span(s):
    if s >= 3600:
        return f"{s // 3600}h {s % 3600 // 60:02d}m"
    return f"{s // 60}m" if s >= 60 else f"{s}s"


def trunc(s, n):
    return s if len(s) <= n else s[:n - 1] + "…"


def bar(i, n, w=10):
    return "▰" * (i * w // n) + "▱" * (w - i * w // n) if n > 0 else ""


def gh(*args):
    return subprocess.run(["gh", *args], capture_output=True, text=True)


def runs(limit, fields):
    r = gh("run", "list", "-R", REPO, "-w", WORKFLOW, "-e", "workflow_dispatch", "-L", str(limit), "--json", fields)
    return json.loads(r.stdout) if r.returncode == 0 else []


def accounts():
    """(login, active) for every account gh knows on github.com"""
    r = gh("auth", "status", "--json", "hosts")
    try:
        return [(a["login"], a["active"]) for a in json.loads(r.stdout)["hosts"]["github.com"]]
    except (ValueError, KeyError):
        return []


def use_account(want):
    found = accounts()
    names = [n for n, _ in found]
    if want:
        if want not in names:
            die(f"gh has no account '{want}' (have: {', '.join(names) or 'none'})")
        name = want
    elif len(found) > 1:
        c = pick("Which GitHub account?", [n + ("  (active)" if a else "") for n, a in found])
        if c is not None and c < 0:
            sys.exit(130)
        name = names[c] if c is not None else next(n for n, a in found if a)
    else:
        return
    tok = gh("auth", "token", "-u", name).stdout.strip()
    if tok:
        os.environ["GH_TOKEN"] = tok


def active():
    now = datetime.now(timezone.utc)
    found = [
        {"id": str(r["databaseId"]), "status": r["status"],
         "age": int((now - datetime.fromisoformat(r["createdAt"].replace("Z", "+00:00"))).total_seconds())}
        for r in runs(30, "databaseId,status,createdAt") if r["status"] != "completed"
    ]
    return sorted(found, key=lambda r: r["status"] != "in_progress")


def latest():
    found = runs(1, "databaseId")
    return str(found[0]["databaseId"]) if found else None


def run_state(rid):
    r = gh("run", "view", rid, "-R", REPO, "--json", "status,conclusion,jobs")
    if r.returncode:
        return "", "", ""
    d = json.loads(r.stdout)
    steps = (d["jobs"] or [{}])[0].get("steps") or []
    now = next((s["name"] for s in steps if s["status"] == "in_progress"), "")
    return d["status"], d.get("conclusion") or "", now


def failed_step(rid):
    r = gh("run", "view", rid, "-R", REPO, "--json", "jobs")
    if r.returncode:
        return ""
    steps = [s for j in json.loads(r.stdout)["jobs"] for s in j.get("steps") or []]
    return next((s["name"] for s in steps if s.get("conclusion") == "failure"), "")


def cancel(rid):
    return gh("run", "cancel", rid, "-R", REPO).returncode == 0


def describe(r):
    if r["status"] == "in_progress":
        return f"#{r['id']}  running · up {span(r['age'])} · {span(max(LIMIT - r['age'], 0))} left"
    return f"#{r['id']}  queued · waiting {span(r['age'])}"


def pick(title, items):
    """0-based choice, -1 when cancelled, None when there is no terminal to ask on."""
    if not (sys.stdin.isatty() and TTY):
        return None
    n, sel, choice = len(items), 0, -1
    say(title)
    cursor(False)
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        while True:
            for i, item in enumerate(items):
                if i == sel:
                    say(f"\r\033[2K  {ACC}❯{RST} {BOLD}{item}{RST}")
                else:
                    say(f"\r\033[2K    {DIM}{item}{RST}")
            key = os.read(fd, 1)
            if key == b"\033":
                if not select.select([fd], [], [], 1)[0]:
                    break
                rest = os.read(fd, 2)
                sel = (sel - 1) % n if rest == b"[A" else (sel + 1) % n if rest == b"[B" else sel
            elif key == b"k":
                sel = (sel - 1) % n
            elif key == b"j":
                sel = (sel + 1) % n
            elif key in (b"\r", b"\n"):
                choice = sel
                break
            elif key in (b"q", b""):
                break
            elif key.isdigit() and 1 <= int(key) <= n:
                choice = int(key) - 1
                break
            out(f"\033[{n}A")
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    out(f"\033[{n + 1}A\033[J")
    return choice


def stop():
    found = active()
    n = len(found)
    if not n:
        say(f"{DIM}nothing running{RST}")
        return True
    targets = found
    if n > 1:
        items = [f"stop  {describe(r)}" for r in found] + [f"stop  all {n}", "cancel"]
        c = pick("Stop which runner?", items)
        if c is not None and (c < 0 or c == n + 1):
            say(f"{DIM}nothing stopped{RST}")
            return True
        if c is not None and c < n:
            targets = [found[c]]
    ok = 0
    for r in targets:
        if cancel(r["id"]):
            say(f"stopped run #{r['id']}")
            ok += 1
        else:
            warn(f"couldn't stop run #{r['id']} (already finished?)")
    return ok == len(targets)


def dispatch():
    before = latest()
    r = gh("workflow", "run", WORKFLOW, "-R", REPO)
    if r.returncode:
        die(r.stderr.strip() or "couldn't start the workflow")
    start = time.monotonic()
    while True:
        rid = latest()
        if rid and rid != before:
            return rid
        if time.monotonic() - start >= 60:
            die(f"dispatched, but the new run didn't show up. Check: gh run list -R {REPO} -w {WORKFLOW}")
        time.sleep(2)


def choose_run():
    """(run id, whether we joined one that was already up)"""
    found = active()
    n = len(found)
    if not n:
        return dispatch(), False
    items = [f"reuse  {describe(r)}" for r in found] + ["new    start another runner"]
    c = pick("A runner is already up." if n == 1 else f"{n} runners are already up.", items)
    if c is None:
        return found[0]["id"], True
    if c < 0:
        sys.exit(130)
    return (dispatch(), False) if c == n else (found[c]["id"], True)


def phase_of(step):
    return next((p for p, names in STEPS.items() if step.startswith(names)), None)


def phase_done(p, took):
    global done_lines
    clear()
    say(f"  {PHASES[p]}" + (f"  {DIM}{clock(took)}{RST}" if took is not None else ""))
    done_lines += 1


def build_status(url):
    req = urllib.request.Request(url + "/api/status", headers={"User-Agent": "Mozilla/5.0 (dough start.py)"})
    try:
        body = urllib.request.urlopen(req, timeout=4).read().decode()
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code}"}
    except (OSError, ValueError) as e:
        return {"error": type(e).__name__}
    return dict(l.split("=", 1) for l in body.splitlines() if "=" in l)


def fail(rid, conclusion):
    step = failed_step(rid)
    clear()
    say(f"x run #{rid} {conclusion or 'ended'}" + (f" at {BOLD}{step}{RST}" if step else ""))
    if step == "Check secrets":
        say(f"  {DIM}set it with: gh secret set pass -R {REPO}{RST}")
    else:
        say(f"  {DIM}gh run view {rid} -R {REPO} --log-failed{RST}")
    sys.exit(1)


def fixed_url():
    """the OIR_URL repo variable: with the named tunnel the address never changes"""
    r = gh("variable", "get", "OIR_URL", "-R", REPO)
    return r.stdout.strip().rstrip("/") if r.returncode == 0 else ""


def wait_for_link(rid, joined):
    """Follow the run phase by phase until the container is built. Returns (link, seconds).

    With OIR_URL set the address is that variable. Otherwise the workflow publishes the quick
    tunnel address as an artifact, which can be downloaded while the run is still going."""
    fixed = fixed_url()
    tmp = Path(tempfile.mkdtemp())
    t0 = time.monotonic()
    cur, phase_start, time_ok, first = -1, 0, True, True
    last_gh = last_st = -99
    url, step, st, spin, finish = "", "", {}, 0, False
    width = shutil.get_terminal_size().columns - 8 - len(PAD)
    try:
        while True:
            now = int(time.monotonic() - t0)
            if now - last_gh >= GH_POLL:
                last_gh = now
                status, conclusion, step = run_state(rid)
                if status == "completed":
                    fail(rid, conclusion)
                if status in ("queued", "waiting", "pending"):
                    p = 0
                elif status == "in_progress":
                    p = phase_of(step)
                    if p is None:
                        p = max(cur, 1)
                else:
                    p = max(cur, 0)

                if p != cur:
                    if cur >= 0:
                        phase_done(cur, now - phase_start if time_ok else None)
                    cur, phase_start, time_ok = p, now, True
                    if first and joined:
                        time_ok = False
                    first = False

                if not url and fixed and cur >= 3:
                    url = fixed
                elif not url and not fixed and cur >= 1:
                    gh("run", "download", rid, "-R", REPO, "-n", f"dough-link-{rid}", "-D", str(tmp))
                    f = tmp / "url.txt"
                    if f.is_file() and f.stat().st_size:
                        url = f.read_text().split()[0]
                if url and cur < 3:
                    cur = 3
                if cur >= 4 and url:
                    finish = True

            if url and cur == 3 and now - last_st >= 2:
                last_st = now
                got = build_status(url)
                st = {**st, "error": got["error"]} if "error" in got else got
                finish = finish or st.get("state") == "ready"

            if finish:
                clear()
                if TTY and done_lines:
                    out(f"\033[{done_lines}A\033[J")
                return url, now
            if now >= WAIT_LINK:
                die(f"gave up after {clock(now)}. gh run view {rid} -R {REPO} --web")

            l2 = l3 = ""
            if cur == 0:
                l2 = "queued on GitHub, waiting for a free runner"
            elif cur in (1, 2):
                l2 = step
            elif cur == 3:
                state = st.get("state")
                if state == "building":
                    l2 = st.get("label") or "building the image"
                    if st.get("of"):
                        i, n = int(st.get("step") or 0), int(st["of"])
                        l2 += f"   {bar(i, n)} {i}/{n}"
                    l3 = st.get("line", "")
                elif state == "starting":
                    l2 = "starting the container"
                elif st.get("error"):
                    l2 = f"can't read build progress ({st['error']})"
                else:
                    l2 = "waiting for the container to finish building"
            label = "contacting github" if cur < 0 else PHASES[cur]
            draw(f"  {ACC}{FRAMES[spin % len(FRAMES)]}{RST} {label}  {DIM}{clock(now)}{RST}",
                 f"    {DIM}{trunc(l2, width)}{RST}", f"    {DIM}{trunc(l3, width)}{RST}")
            spin += 1
            time.sleep(0.08)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def interrupted(rid):
    clear()
    cursor(True)
    say()
    if sys.stdin.isatty():
        try:
            answer = input("Stop the runner now? [y/N] ")
        except EOFError:
            answer = "n"
        if answer[:1].lower() == "y":
            if cancel(rid):
                say("stopped")
            else:
                warn("couldn't cancel (already finished?)")
            sys.exit(130)
    say(f"{DIM}runner left up: ./start.py to get the link, ./start.py stop to end it{RST}")
    sys.exit(130)


def main():
    args = sys.argv[1:]
    if "-h" in args or "--help" in args:
        return print(__doc__)
    account = None
    if "-a" in args or "--account" in args:
        i = [x in ("-a", "--account") for x in args].index(True)
        if i + 1 >= len(args):
            die("-a needs an account name")
        account = args[i + 1]
        del args[i:i + 2]
    for a in args:
        if a not in ("stop", "-o", "--open"):
            die(f"unknown argument: {a} (try --help)")
    if not shutil.which("gh"):
        die("'gh' not found. Install: https://cli.github.com")
    if gh("auth", "status", "--active").returncode:
        die("gh isn't logged in. Run: gh auth login")
    use_account(account)
    if "stop" in args:
        sys.exit(not stop())

    atexit.register(cursor, True)
    cursor(False)
    out("\n" * TOP)
    say(f"{BOLD}dough{RST} {DIM}{REPO}{RST}")
    rid, joined = choose_run()
    try:
        url, took = wait_for_link(rid, joined)
    except KeyboardInterrupt:
        interrupted(rid)

    say(f"ready {DIM}{'reused · ' if joined else ''}run #{rid} · {clock(took)}{RST}")
    say()
    say(f"  {ACC}{BOLD}{url}{RST}")
    say(f"  {DIM}run{RST}  https://github.com/{REPO}/actions/runs/{rid}")
    if ("-o" in args or "--open" in args) and not webbrowser.open(url):
        warn("no browser opener found; open the link yourself")


try:
    main()
except KeyboardInterrupt:
    sys.exit(130)
