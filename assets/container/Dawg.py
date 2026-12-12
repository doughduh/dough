#!/usr/bin/env python3
"""Dawg.py - build/start the Dough container and open a shell in it.

  Dawg.py             start (or resume) the container and attach
  Dawg.py --reset     delete the container (files outside ~/dev are lost), then start fresh
  Dawg.py --rebuild   delete the container AND the image, then rebuild everything
  Dawg.py --prebuild  build the image and start the container, but don't attach
"""
import fcntl, os, subprocess, sys, tempfile
from pathlib import Path

IMAGE = CONTAINER = "norithh"
USER = "norith"
HOME = f"/home/{USER}"
BIN = f"{HOME}/.local/bin"
HERE = Path(__file__).resolve().parent
# once present inside the container, every later tab is a single `docker exec`
READY = "/tmp/.dough-ready"

DOCKERFILE = r"""FROM archlinux:latest AS base

RUN pacman -Syu --noconfirm && \
    pacman -S --noconfirm base-devel git gcc python fish nushell eza sudo curl github-cli ouch zip \
        nodejs npm \
        jdk21-openjdk jdk25-openjdk \
        grim chromium mesa libglvnd wl-clipboard ttf-dejavu \
        libxkbcommon-x11 libxcb \
        procps-ng croc  chafa ripgrep fd \
        zig clang unzip p7zip unrar xz bzip2 zstd lz4 libarchive && \
    pacman -Scc --noconfirm

# self-contained build: bundles its own compositor, so no sway/window manager is needed
RUN mkdir -p /opt/selkies && \
    curl -fsSL https://github.com/selkies-project/selkies/releases/download/2.3.0/selkies-2.3.0-x86_64-linux-gnu.tar.gz \
    | tar -xz -C /opt/selkies --strip-components=1

# uBlock Origin Lite (the MV2 original no longer runs on Chromium), and google as the start page
RUN mkdir -p /etc/chromium/policies/managed && \
    echo '{"ExtensionInstallForcelist":["ddkjiahejlhfcafbddmgiahcphecmpfh"],"RestoreOnStartup":4,"RestoreOnStartupURLs":["https://www.google.com"]}' \
    > /etc/chromium/policies/managed/dough.json

RUN archlinux-java set java-25-openjdk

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

# separate stages so buildkit runs the slow independent installs in parallel
FROM base AS rust
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --default-toolchain stable --no-modify-path

FROM base AS node
RUN npm install -g --ignore-scripts @earendil-works/pi-coding-agent freebuff  pnpm && \
    curl -fsSL https://opencode.ai/v2/install | bash -s -- --no-modify-path
RUN pi install npm:@maxpaulus/pi-cline && rm -rf ~/.npm

FROM base AS native
RUN mkdir -p ~/.local/bin
RUN git clone --depth 1 https://github.com/norithh/oshi /tmp/oshi \
    && make -C /tmp/oshi install \
    && rm -rf /tmp/oshi
RUN git clone --depth 1 https://github.com/norithh/flint /tmp/flint \
    && make -C /tmp/flint install \
    && rm -rf /tmp/flint

FROM base
COPY --from=rust --chown=norith:norith /home/norith /home/norith
COPY --from=node --chown=norith:norith /home/norith /home/norith
COPY --from=native --chown=norith:norith /home/norith /home/norith

RUN mkdir -p /home/norith/.config/fish && \
    cat >> /home/norith/.config/fish/config.fish <<'FISHEOF'
set -g fish_greeting
fish_config prompt choose arrow >/dev/null

# The web terminal names each tab after the shell's title: show just the directory.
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

# dpath: there is no TTY during a build, so name the shells explicitly instead
# of letting the installer try to show its picker.
RUN curl -fsSL https://raw.githubusercontent.com/norithh/dpath/main/install.sh | sh -s -- both

RUN curl -fsSL https://raw.githubusercontent.com/norithh/lantern/main/install.sh | sh

RUN curl -fsSL https://raw.githubusercontent.com/norithh/yoink/cli/install.sh | sh

# horizon-free: the latest release tarball is a single binary at its root.
RUN mkdir -p /home/norith/.local/bin \
    && curl -fsSL https://github.com/0CYBER/horizon-free/releases/latest/download/horizon-launcher-linux-x86_64.tar.gz \
       | tar xz -C /home/norith/.local/bin \
    && chmod +x /home/norith/.local/bin/horizon-launcher \
    && /home/norith/.local/bin/horizon-launcher account offline Norith

RUN mkdir -p /home/norith/dev
WORKDIR /home/norith/dev

CMD ["sleep", "infinity"]
"""

# git identity, and strip attribution from commits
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
    # gh makes the latest login active, so the first token goes last
    for i, token in reversed(list(enumerate(tokens, 1))):
        if not docker("exec", "-i", "-u", USER, CONTAINER, "gh", "auth", "login", "--with-token", input=token.encode()):
            print(f"WARNING: token {i} was rejected", file=sys.stderr)
    inside("gh", "auth", "setup-git", "--hostname", "github.com")


def build_image():
    # ~/dev is bind-mounted, so the container user needs the runner's uid
    uid = os.getuid() or 1000
    docker("build", "-t", IMAGE, "--build-arg", f"HOST_UID={uid}", "-",
           quiet=False, input=DOCKERFILE.encode(), check=True)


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

        # notes for the agents inside: any *.md at the repo root
        for md in HERE.parents[1].glob("*.md"):
            docker("exec", "-i", "-u", USER, CONTAINER, "sh", "-c",
                   f'cat > "{HOME}/.agents/$1"', "_", md.name, input=md.read_bytes())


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
    if option not in ("", "--reset", "--rebuild", "--prebuild"):
        sys.exit(f"Unknown option: {option} (try --help)")
    if option in ("--reset", "--rebuild"):
        docker("rm", "-f", CONTAINER)
    if option == "--rebuild":
        docker("rmi", "-f", IMAGE)

    if not inside("test", "-f", READY):
        ensure_container()
        inside("touch", READY)

    if option == "--prebuild":
        return print("Dough container is ready.")
    attach()


main()
