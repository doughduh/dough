#!/usr/bin/env python3
"""wayland-browser start|stop|restart|status|shot [url|out.png]

Selkies (its own Wayland compositor) + Chromium, streamed to the browser over WebSockets.
No X11 or /dev/dri needed.
"""
import glob, os, shlex, shutil, socket, subprocess, sys, time

LOG = "/tmp/wayland-remote"
PORT = 8081
SUBFOLDER = "display"
START = "https://www.google.com"
# 0.0.0.0 so docker's published port reaches it; the host side only publishes on 127.0.0.1
ADDR = os.environ.get("WB_ADDR", "0.0.0.0")


def alive(name):
    # nothing reaps orphans in this container, so skip zombies
    out = subprocess.check_output(["ps", "-eo", "stat=,comm="], text=True)
    return any(not l.startswith("Z") and l.split()[1] == name for l in out.splitlines())


def listening():
    try:
        socket.create_connection(("127.0.0.1", PORT), 1).close()
        return True
    except OSError:
        return False


def session():
    """env for talking to the running desktop (the newest selkies session)"""
    socks = [p for p in glob.glob("/tmp/selkies-session-*/wayland-*") if not p.endswith(".lock")]
    if not socks:
        sys.exit("error: no desktop running: wayland-browser start")
    sock = max(socks, key=os.path.getmtime)
    return {**os.environ, "XDG_RUNTIME_DIR": os.path.dirname(sock), "WAYLAND_DISPLAY": os.path.basename(sock)}


def spawn(args, log, env=None):
    with open(f"{LOG}/{log}", "a") as f:
        subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=f, stderr=f, env=env, start_new_session=True)


def start(url=None):
    url = url or START
    if alive("selkies"):
        if alive("chromium") and url == START:
            return print(f"already running (:{PORT}/{SUBFOLDER}/)")
        spawn(["chromium", url], "chromium.log", session())
        return print(f"opened {url}")

    # a clean environment: the desktop and every app in it would otherwise inherit tokens
    env = {k: os.environ[k] for k in ("HOME", "PATH", "LANG") if k in os.environ}
    env["SELKIES_WAYLAND"] = "true"
    spawn(["selkies", "session", "--wayland-session", shlex.join(["chromium", url]),
           "--port", str(PORT), "--addr", ADDR, f"--subfolder={SUBFOLDER}",
           "--enable-basic-auth=false", "--allowed-origins=*", "--wm=true",
           # quality: the defaults cap the stream near 4 Mbps and cut it further on a slow-looking path,
           # which turns motion into blocks. Software x264 on 4 cores is also easier at 30 fps.
           "--framerate=30,8-60", "--video-crf=22,5-40", "--video-bitrate=12000,500-30000",
           "--congestion-control=false"], "selkies.log", env)
    for _ in range(80):
        if listening():
            return print(f"started on :{PORT}/{SUBFOLDER}/ (log: {LOG}/selkies.log)")
        time.sleep(0.5)
    sys.exit(f"error: selkies never bound :{PORT} (see {LOG}/selkies.log)")


def stop():
    for name in ("selkies", "chromium"):
        subprocess.run(["pkill", "-x", name])
    time.sleep(1)
    print("stopped")


def status():
    if not alive("selkies"):
        sys.exit("not running")
    print("selkies up,", "chromium up," if alive("chromium") else "no browser,",
          f"on :{PORT}" if listening() else "not listening")


def shot(out=f"{LOG}/shot.png"):
    if not shutil.which("grim"):
        sys.exit("error: grim not installed")
    subprocess.run(["grim", out], check=True, env=session())
    print(out)


os.makedirs(LOG, exist_ok=True)
cmd, *args = sys.argv[1:] or ["status"]
if cmd == "restart":
    stop()
    cmd = "start"
commands = {"start": start, "stop": stop, "status": status, "shot": shot}
if cmd not in commands:
    sys.exit(__doc__.splitlines()[0])
commands[cmd](*args[:1] if cmd in ("start", "shot") else [])
