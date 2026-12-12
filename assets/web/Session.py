#!/usr/bin/env python3
"""What the web terminal runs: container shell -> runner shell -> stop prompt."""
import os, signal, subprocess, sys, tempfile, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DAWG = ROOT / "container" / "Dawg.py"
DIM, BOLD, RED, RST = "\033[2m", "\033[1m", "\033[38;2;227;123;102m", "\033[0m"

RC = rf"""alias dough='python3 {DAWG}'
export PS1='\[\e[2m\]runner\[\e[0m\] \[\e[38;2;227;123;102m\]\$\[\e[0m\] '
# the web terminal names the tab after the directory
PROMPT_COMMAND='if [ "$PWD" = "$HOME" ]; then t="~"; else t="${{PWD##*/}}"; fi; printf "\033]0;%s\007" "$t"'
alias ll='ls -lah --color=auto'
alias ls='ls --color=auto'
"""


def stop_workflow():
    token, run = os.environ.get("DOUGH_CANCEL_TOKEN"), os.environ.get("GITHUB_RUN_ID")
    if not token or not run:
        print(f"{RED}can't stop it from here{RST} (no token or run id). Use ./start.py stop on your machine.")
        return False
    print(f"{DIM}stopping run #{run}...{RST}", flush=True)
    cancel = subprocess.run(
        ["gh", "run", "cancel", run, "-R", os.environ["GITHUB_REPOSITORY"]],
        env={**os.environ, "GH_TOKEN": token}, capture_output=True,
    )
    if cancel.returncode:
        print(f"{RED}cancel failed{RST}")
        return False
    # the runner takes a few seconds to go down; don't flicker back to the prompt
    time.sleep(60)
    return True


os.chdir(ROOT)
# a handler, not SIG_IGN, so child shells still get ctrl-c
signal.signal(signal.SIGINT, lambda *_: None)

subprocess.run([sys.executable, DAWG])

print(f"\n{DIM}left the container. you are on the runner now.{RST}")
print(f"{DIM}{BOLD}dough{RST}{DIM} goes back in, {BOLD}exit{RST}{DIM} stops the workflow.{RST}\n", flush=True)

with tempfile.NamedTemporaryFile("w") as rc:
    rc.write(RC)
    rc.flush()
    while True:
        subprocess.run(["bash", "--noprofile", "--rcfile", rc.name, "-i"])
        print()
        try:
            answer = input(f"{BOLD}Stop the workflow?{RST} [y/N] ")
        except EOFError:
            answer = "y"
        if answer[:1].lower() == "y" and stop_workflow():
            break
