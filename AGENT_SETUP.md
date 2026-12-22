# Setup steps for coding agents

You are setting up `dashlab` on the user's own device. It reserves DaSH cluster nodes and connects to them over SSH.

1. **Check the machine.** This must be the user's personal device. If it looks like a cluster node or another shared machine, stop and tell them. Check that `ssh -V` works and `python3 --version` is 3.9 or newer.

2. **Install.** Use whichever of these is available. If neither is, ask before installing `uv`.
   ```bash
   uv tool install git+https://github.com/DaSH-Lab-CSIS/cli
   pipx install git+https://github.com/DaSH-Lab-CSIS/cli
   ```
   Check that `dashlab --help` works. If the command isn't found, run `uv tool update-shell` or `pipx ensurepath` and have the user open a new terminal.

3. **Have the user log in.** Ask them to do this themselves, in a separate terminal:
   - run `/token` in Slack and copy the token
   - run `dashlab login <user>` and paste it at the hidden prompt. `<user>` is any cluster user they can SSH to colva1 as, and is only used to reach the scheduler

   Never ask for the token in chat, and never read `~/.config/dashlab/config.json`. Wait until they say it's done.

4. **Check it.** Run `dashlab status`. If it can't reach the scheduler, try `dashlab ssh <user>@colva1 hostname` to see whether SSH is the problem. The user's SSH key must be accepted by the jump hosts and by colva1.

5. **Offer plain SSH.** Ask whether they want `ssh <user>@<node>`, `scp`, `rsync` and VS Code to pick the route automatically. Explain that this adds an `Include` to the top of `~/.ssh/config`, after making a backup, and takes priority over any routes already there for cluster nodes. Only if they agree, run `dashlab ssh-setup`.

6. **Remember how to use it.** Add the text below to your global instructions file, such as `~/.claude/CLAUDE.md` for Claude Code or `~/.codex/AGENTS.md` for Codex. Keep what's already there, and don't add it twice.

   > Before using a DaSH cluster node, check it with `dashlab status --json` and reserve it with `dashlab reserve <node> --hours <n> --json`. Run commands on it with `dashlab ssh <user>@<node> <command>`, where `<user>` is the cluster user for the current project. If you don't know which one that is, ask me. Release it with `dashlab free <node>` when done. Never use `--paper-deadline`, or free a node you didn't reserve in this session, without asking me.

Finish by telling the user what you installed and which files you changed. Don't reserve a node as a test, because reservations are announced to the whole lab.
