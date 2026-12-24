#!/usr/bin/env python3
"""Dawg.py - build/start the Dough container and open a shell in it.

  Dawg.py             start (or resume) the container and attach
  Dawg.py --reset     delete the container (files outside ~/dev are lost), then start fresh
  Dawg.py --purge     pull the repo, delete the container and image (and ~/dev on a runner), rebuild
  Dawg.py --prebuild  build the image and start the container, but don't attach
"""
import fcntl, json, os, shutil, subprocess, sys, tempfile, urllib.request
from pathlib import Path

IMAGE = CONTAINER = "norithh"
USER = "norith"
HOME = f"/home/{USER}"
BIN = f"{HOME}/.local/bin"
HERE = Path(__file__).resolve().parent
READY = "/tmp/.dough-ready"

DOCKERFILE = r"""FROM archlinux:latest AS base

RUN pacman -Syu --noconfirm && \
    pacman -S --noconfirm base-devel git gcc python fish nushell eza sudo curl github-cli ouch zip \
        nodejs npm bun xdg-desktop-portal \
        jdk21-openjdk jdk25-openjdk \
        grim chromium mesa libglvnd wl-clipboard ttf-dejavu ttf-jetbrains-mono-nerd sway wtype \
        libxkbcommon-x11 libxcb \
        procps-ng croc  chafa ripgrep fd \
        zig clang unzip p7zip unrar xz bzip2 zstd lz4 libarchive zed vulkan-swrast && \
    pacman -Scc --noconfirm

RUN mkdir -p /opt/selkies && \
    curl -fsSL https://github.com/selkies-project/selkies/releases/download/2.3.1/selkies-2.3.1-x86_64-linux-gnu.tar.gz \
    | tar -xz -C /opt/selkies --strip-components=1

RUN mkdir -p /etc/chromium/policies/managed && \
    echo '{"ExtensionInstallForcelist":["ddkjiahejlhfcafbddmgiahcphecmpfh"],"RestoreOnStartup":4,"RestoreOnStartupURLs":["https://www.google.com"]}' \
    > /etc/chromium/policies/managed/dough.json

RUN archlinux-java set java-25-openjdk
ENV ZED_ALLOW_EMULATED_GPU=1
RUN ln -sf /usr/share/zoneinfo/Asia/Kathmandu /etc/localtime

ARG HOST_UID=1000
RUN useradd -m -u "$HOST_UID" -G wheel -s /usr/bin/fish norith && \
    echo "norith ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/norith && \
    chmod 440 /etc/sudoers.d/norith

USER norith
WORKDIR /home/norith

ENV NPM_CONFIG_PREFIX="/home/norith/.local"
ENV RIPGREP_CONFIG_PATH="/home/norith/.config/ripgreprc"
ENV PATH="/opt/selkies/bin:/home/norith/.opencode/bin:/home/norith/.local/bin:/home/norith/.cargo/bin:${PATH}"
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

FROM base AS rust
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --default-toolchain stable --no-modify-path

FROM base AS node
RUN npm install -g --ignore-scripts @earendil-works/pi-coding-agent freebuff  pnpm && \
    curl -fsSL https://opencode.ai/v2/install | bash -s -- --no-modify-path
RUN pi install npm:@maxpaulus/pi-cline && rm -rf ~/.npm
FROM base AS native
RUN git clone --depth 1 --recurse-submodules --shallow-submodules https://github.com/norithh/agents ~/.agents
RUN mkdir -p ~/.local/bin
RUN git clone --depth 1 https://github.com/norithh/oshi /tmp/oshi \
    && make -C /tmp/oshi install \
    && rm -rf /tmp/oshi
RUN git clone --depth 1 https://github.com/norithh/perch /tmp/perch \
    && make -C /tmp/perch install \
    && rm -rf /tmp/perch

FROM base
COPY --from=rust --chown=norith:norith /home/norith /home/norith
COPY --from=node --chown=norith:norith /home/norith /home/norith
COPY --from=native --chown=norith:norith /home/norith /home/norith

RUN curl -fsSL https://raw.githubusercontent.com/doughduh/dough/main/assets/container/bin/ocdough \
    -o /home/norith/.local/bin/ocdough && chmod +x /home/norith/.local/bin/ocdough

RUN mkdir -p /home/norith/.config/fish && \
    cat >> /home/norith/.config/fish/config.fish <<'FISHEOF'
set -g fish_greeting
fish_config prompt choose arrow >/dev/null

function fish_title
    if test "$PWD" = "$HOME"
        echo "~"
    else
        basename "$PWD"
    end
end
set -gx JAVA_HOME /usr/lib/jvm/default
alias ls 'eza --color=always --icons=always --group-directories-first'
FISHEOF

RUN mkdir -p /home/norith/.config/nushell /home/norith/.local/bin && \
    cat >> /home/norith/.config/nushell/env.nu <<'NUENVEOF'

$env.PATH = ($env.PATH | prepend $"($env.HOME)/.local/bin")
$env.JAVA_HOME = "/usr/lib/jvm/default"
NUENVEOF

RUN cat >> /home/norith/.config/nushell/config.nu <<'NUEOF'

alias ls = eza --color=always --icons=always --group-directories-first

$env.config.keybindings = ($env.config.keybindings | append [
  {
    name: delete_word_backward_backspace
    modifier: control
    keycode: backspace
    mode: [emacs, vi_normal, vi_insert]
    event: { edit: BackspaceWord }
  }
  {
    name: delete_word_backward_char_h
    modifier: control
    keycode: char_h
    mode: [emacs, vi_normal, vi_insert]
    event: { edit: BackspaceWord }
  }
])
NUEOF

RUN curl -fsSL https://x.ai/cli/install.sh | bash

RUN curl -fsSL https://t3.codes/install.sh | sh

RUN curl -fsSL https://raw.githubusercontent.com/norithh/dpath/main/install.sh | sh -s -- both

RUN curl -fsSL https://raw.githubusercontent.com/norithh/lantern/main/install.sh | sh

RUN curl -fsSL https://raw.githubusercontent.com/norithh/yoink/cli/install.sh | sh

RUN curl -fsSL https://raw.githubusercontent.com/norithh/unn/main/install.sh | sh

RUN mkdir -p /home/norith/.local/share/applications && \
    for n in zed zeditor; do \
      printf '#!/bin/sh\nZED_ALLOW_EMULATED_GPU=1 exec /usr/bin/%s "$@"\n' $n > /home/norith/.local/bin/$n; \
      chmod +x /home/norith/.local/bin/$n; \
    done && \
    sed 's|^Exec=.*|Exec=env ZED_ALLOW_EMULATED_GPU=1 /usr/bin/zeditor %U|' /usr/share/applications/dev.zed.Zed.desktop \
      > /home/norith/.local/share/applications/dev.zed.Zed.desktop

RUN mkdir -p /home/norith/.local/bin \
    && curl -fsSL https://github.com/0CYBER/horizon-free/releases/latest/download/horizon-launcher-linux-x86_64.tar.gz \
       | tar xz -C /home/norith/.local/bin \
    && chmod +x /home/norith/.local/bin/horizon-launcher \
    && /home/norith/.local/bin/horizon-launcher account offline Norith

RUN curl -fsSL https://github.com/mindstorm38/portablemc/releases/download/v5.0.6/portablemc-5.0.6-linux-x86_64-gnu.tar.gz \
    | tar xz -C /home/norith/.local/bin --strip-components=1 portablemc-5.0.6-linux-x86_64-gnu/portablemc

RUN curl -fsSL https://github.com/norithh/rib/releases/latest/download/rib -o /home/norith/.local/bin/rib \
    && chmod +x /home/norith/.local/bin/rib

RUN curl -fsSL https://github.com/yappologistic/Maia/releases/latest/download/maia-linux-x86_64 -o /tmp/maia \
    && chmod +x /tmp/maia && /tmp/maia --install && rm /tmp/maia \
    && /home/norith/.local/bin/maia --set-default && /home/norith/.local/bin/maia --set-picker

RUN mkdir -p /home/norith/dev /home/norith/Downloads
WORKDIR /home/norith/dev

CMD ["sleep", "infinity"]
"""

GIT_SETUP = r'''      mkdir -p ~/.config/git/hooks && cp ~/.local/bin/commit-msg ~/.config/git/hooks/commit-msg
      chmod +x ~/.config/git/hooks/commit-msg
      git config --global core.hooksPath ~/.config/git/hooks
      i="$(gh api user --jq "[.id,.login,(.name // .login)]|@tsv" 2>/dev/null)"
      [ -n "$i" ] || exit 0
      IFS="	" read -r id login name <<<"$i"
      git config --global user.name "$name"
      git config --global user.email "$id+$login@users.noreply.github.com"'''

CHROMIUM_FLAGS = f"""--no-sandbox
--disable-gpu
--disable-dev-shm-usage
--ozone-platform=wayland
--start-maximized
--test-type
--force-dark-mode
--no-first-run
--no-default-browser-check
--disable-search-engine-choice-screen
--password-store=basic
--user-data-dir={HOME}/.cache/chromium-wayland
"""


def docker(*args, quiet=True, **kw):
    out = subprocess.DEVNULL if quiet else None
    return subprocess.run(["docker", *args], stdout=out, stderr=out, **kw).returncode == 0


def inside(*args, **kw):
    return docker("exec", "-u", USER, CONTAINER, *args, **kw)


def login():
    f = Path.home() / ".token"
    tokens = (os.environ.get("TOKEN") or (f.read_text() if f.is_file() else "")).split()
    if not tokens:
        print("WARNING: no TOKEN or ~/.token, gh/git will be unauthenticated.", file=sys.stderr)
        return
    for i, token in reversed(list(enumerate(tokens, 1))):
        if not docker("exec", "-i", "-u", USER, CONTAINER, "gh", "auth", "login", "--with-token", input=token.encode()):
            print(f"WARNING: token {i} was rejected", file=sys.stderr)
    inside("gh", "auth", "setup-git", "--hostname", "github.com")


def build_image():
    uid = os.getuid() or 1000
    docker("build", "-t", IMAGE, "--build-arg", f"HOST_UID={uid}", "-",
           quiet=False, input=DOCKERFILE.encode(), check=True)
    if os.environ.get("GITHUB_ACTIONS"):
        docker("builder", "prune", "-af")


KILO_MERGE = """
import json, os, sys
p = os.path.expanduser("~/.config/opencode/opencode.json")
try:
    c = json.load(open(p))
    c["provider"]["kilo-free"]["models"] = json.loads(sys.argv[1])
except (OSError, ValueError, KeyError):
    sys.exit()
json.dump(c, open(p, "w"), indent=2)
"""


def refresh_kilo():
    req = urllib.request.Request("https://api.kilo.ai/api/gateway/models", headers={"User-Agent": "dough"})
    models = {}
    try:
        for m in json.load(urllib.request.urlopen(req, timeout=10))["data"]:
            if not m["id"].endswith(":free") and m["id"] != "kilo-auto/free":
                continue
            inputs = (m.get("architecture") or {}).get("input_modalities") or ["text"]
            e = {"name": m.get("name", m["id"]), "attachment": "image" in inputs,
                 "modalities": {"input": [i for i in inputs if i in ("text", "image", "pdf", "audio", "video")], "output": ["text"]},
                 "tool_call": "tools" in (m.get("supported_parameters") or [])}
            if m.get("context_length"):
                out = (m.get("top_provider") or {}).get("max_completion_tokens") or 8192
                e["limit"] = {"context": m["context_length"], "output": out}
            models[m["id"]] = e
    except (OSError, ValueError, KeyError):
        return
    if models:
        inside("python3", "-c", KILO_MERGE, json.dumps(models))


def ensure_container():
    with open(Path(tempfile.gettempdir()) / "dough.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not docker("image", "inspect", IMAGE):
            print(f"Building image '{IMAGE}' (first run takes a few minutes)...", flush=True)
            build_image()
            print("Image built.", flush=True)

        if not docker("container", "inspect", CONTAINER):
            share = Path.home() / "dev"
            share.mkdir(parents=True, exist_ok=True)
            print("Starting container...", flush=True)
            docker("run", "-d", "--name", CONTAINER, "--hostname", "dough", "--init",
                   "-p", "127.0.0.1:8081:8081", "-u", USER, "-v", f"{share}:{HOME}/dev", IMAGE,
                   check=True)
        docker("start", CONTAINER, check=True)

        inside("mkdir", "-p", f"{HOME}/.config", BIN, f"{HOME}/.agents")
        docker("cp", str(HERE / "Browser.py"), f"{CONTAINER}:{BIN}/wayland-browser")
        docker("cp", str(HERE / "bin" / "ripgreprc"), f"{CONTAINER}:{HOME}/.config/ripgreprc")
        helpers = sorted(f for f in (HERE / "bin").iterdir() if f.name != "ripgreprc")
        for f in helpers:
            docker("cp", str(f), f"{CONTAINER}:{BIN}/{f.name}")
        inside("chmod", "+x", f"{BIN}/wayland-browser", *(f"{BIN}/{f.name}" for f in helpers))
        login()
        inside("bash", "-c", GIT_SETUP)
        inside("bash", "-c", 'printf %s "$1" > ~/.config/chromium-flags.conf', "_", CHROMIUM_FLAGS)
        inside("bash", "-c", 'mkdir -p ~/.config/maia && printf %s "$1" > ~/.config/maia/config.json', "_",
               (HERE / "maia.json").read_text())
        inside("bash", "-c", 'mkdir -p ~/.config/unn && printf %s "$1" > ~/.config/unn/unn.ini', "_",
               (HERE / "unn.ini").read_text())
        for name, path in (("zed.json", "~/.config/zed/settings.json"), ("opencode.json", "~/.config/opencode/opencode.json"), ("t3.json", "~/.t3/userdata/settings.json")):
            inside("bash", "-c", f'[ -e {path} ] || {{ mkdir -p "$(dirname {path})" && printf %s "$1" > {path}; }}', "_",
                   (HERE / name).read_text())
        refresh_kilo()



def attach():
    tty = "-it" if sys.stdin.isatty() and sys.stdout.isatty() else "-i"
    link = Path.home() / "mcp.link"
    if link.is_file():
        os.environ["DOUGH_MCP"] = link.read_text().strip()
    os.execvp("docker", [
        "docker", "exec", tty, "-u", USER, "-w", f"{HOME}/dev",
        "-e", "DOUGH_MCP", "-e", "COLORTERM=truecolor", "-e", "SHELL=/usr/bin/fish",
        CONTAINER, "/usr/bin/fish",
    ])


def main():
    option = sys.argv[1] if len(sys.argv) > 1 else ""
    if option in ("-h", "--help"):
        return print(__doc__)
    if option not in ("", "--reset", "--purge", "--prebuild"):
        sys.exit(f"Unknown option: {option} (try --help)")
    if option == "--purge" and not os.environ.get("DOUGH_PULLED"):
        for args in (["fetch", "-q"], ["reset", "-q", "--keep", "@{u}"]):
            subprocess.run(["git", "-C", str(HERE), *args], check=True)
        os.environ["DOUGH_PULLED"] = "1"
        os.execv(sys.executable, [sys.executable, __file__, "--purge"])
    if option in ("--reset", "--purge"):
        docker("rm", "-f", CONTAINER)
    if option == "--purge":
        docker("rmi", "-f", IMAGE)
        # runner only, ~/dev elsewhere holds real projects
        if os.environ.get("GITHUB_ACTIONS"):
            for f in (Path.home() / "dev").glob("*"):
                shutil.rmtree(f) if f.is_dir() and not f.is_symlink() else f.unlink()

    if not inside("test", "-f", READY):
        ensure_container()
        inside("touch", READY)

    if option == "--prebuild":
        return print("Dough container is ready.")
    attach()


main()
