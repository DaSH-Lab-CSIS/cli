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
   - run `/info token` in Slack and copy the token
   - run `dashlab login` and paste it at the hidden prompt

   Never ask for the token in chat, and never read `~/.config/dashlab/config.json`. Wait until they say it's done.

4. **Check it.** Run `dashlab status --json`. If it can't reach the scheduler, find out whether SSH is the problem. Depending on the user's location, `lab.dashlab.in` may only be reachable through `campnet.dashlab.in`, so try both:
   ```bash
   ssh dashlab@lab.dashlab.in hostname
   ssh -J dashlab@campnet.dashlab.in dashlab@lab.dashlab.in hostname
   ```
   The user's SSH key must be on both jump hosts.

5. **Offer to link the nodes.** Skip this if the user has already said they don't want cluster routes in their SSH config, because that's what linking adds. Otherwise explain this to the user in your own words, then ask whether they want it:
   - **Why:** cluster nodes can only be reached through jump hosts, which differ by location. `dashlab ssh` handles that, but other tools don't know about it. Linking makes plain `ssh <user>@<node>`, `scp`, `git`, VS Code, Cursor and JetBrains work too, from anywhere, without `-J`.
   - **What it changes:** it adds an `Include` line to the top of `~/.ssh/config`, after saving a backup. It replaces any routes they already have there for cluster nodes. Check for those first and mention them.
   - **Undo:** `dashlab unlink`.

   Only if they agree, run `dashlab link --json`. If they don't, everything else still works.

6. **Remember how to use it.** Add the text below to your global instructions file, such as `~/.claude/CLAUDE.md` for Claude Code or `~/.codex/AGENTS.md` for Codex. Keep what's already there, and don't add it twice.

   > Before using a DaSH cluster node, check it with `dashlab status --json` and reserve it with `dashlab reserve <node> --hours <n> --json`. Run commands on it with `dashlab ssh <user>@<node> <command>`, where `<user>` is the cluster user for the current project. If you don't know which one that is, ask me. Copy files with `rsync -e "dashlab ssh"`. If the nodes are linked (`~/.ssh/dashlab.conf` exists), plain `ssh`, `scp` and `rsync` work too. Don't work out `-J` jump hosts yourself, because dashlab picks the route. Don't open more than a few connections at the same time, because the jump hosts drop them. If a node isn't found after linking, run `dashlab link` again. Release the node with `dashlab free <node> --json` when done. Never use `--paper-deadline`, or free a node you didn't reserve in this session, without asking me. If the JSON output has a non-null `update`, or `dashlab ssh` prints that a new version is available, finish what you're doing, then suggest the update to me and run its `command` if I agree.

Finish by telling the user what you installed and which files you changed. Don't reserve a node as a test, because reservations are announced to the whole lab.
