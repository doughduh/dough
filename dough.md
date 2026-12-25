# dough.md

Dough-container specifics. Read this when working inside the Dough container.

## Tokens in the container
- Read line ranges (`rd FILE 40 80`), not files. Edit with small replacements, never rewrite whole files.
- Long jobs (over 60s): `job CMD`, never pipe its output through `tail`. Give the user the link it prints, then ask Done or Not done with the question buttons. No polling. Long output is saved in `/tmp/out/`; search it instead of re-running.

## Tools (in the container, run via `sh`)
`rd FILE [s] [e]` read lines · `edit FILE` replace one exact match (stdin: old, `=====`, new) · `wr FILE` write stdin · `put` print upload link (lands in `~/Downloads`) · `put FILE` same as wr · `get PATH` print text, or a download link for binaries and folders · `gl 'GLOB'` find files · `rg` search · `handoff` resume notes (run first; `handoff add "doing: X"` before a step and `"done: X"` after, so a cut-off shows as interrupted). Success prints `.`. `tools` lists them.

## Container
- Arch Linux x86_64, user `norith`, fish shell, 4 cpu, 15 GB ram, about 65 GB disk. Cwd `~/dev`. Max 90s per `sh` call.
- Installed: zig, cargo/rustc, node/npm/pnpm, python3, gcc, java, git, gh, rg, fd, chromium, fish, nu, bun, maia (file manager and picker), portablemc, rib, opencode, grok, pi. Not installed: go, jq, hostname.
- Desktop: selkies at `/display` on the tunnel URL (`wayland-browser start|shot`, chromium runs `--no-sandbox`), `minecraft`.
- `gh` has two accounts: `norithh` (default; unn, cswap, lantern, yoink) and `doughduh` (doughduh/dough). `gh auth switch --user NAME`, and switch back to `norithh` when done.
- `detachcf` moves this runner to a new trycloudflare link so the next workflow gets the fixed address.
- Jobs: `job CMD` reuses a finished job tab you have not typed in, else opens a new one (tab 1 is the main shell and can't be closed; jobs start at 2) in the same directory and prints its link. Tab links are `/<n>`, the tab's position: closing a tab renumbers the ones after it. After the command the tab drops into fish in that directory, named after it. Read it with `jobout N [LINES]` (last 256 KB, ANSI stripped).
- `get PATH` links open in the browser for images, pdf and text; everything else downloads.
- A restart wipes `~/dev`, `/tmp`, handoff notes and jobs. Push anything worth keeping first. Tools and skills are rebuilt from `assets/container/Dawg.py`.
- Restart only works from the owner's machine: `./start.py stop && ./start.py`. Tell them, don't try it here.
- doughduh/dough is a single commit: amend, then `git push --force-with-lease`.