# dashlab

Reserve DaSH cluster nodes and SSH to them, from your terminal or a coding agent.

**Run it on your own device, not on a cluster node.** Your token is personal, so keep it off shared machines.

## Install

Paste this into Claude Code, Codex or another coding agent on your device:

```text
Set up the dashlab CLI for me by following
https://raw.githubusercontent.com/DaSH-Lab-CSIS/cli/main/AGENT_SETUP.md
```

It installs the CLI, walks you through logging in, and learns how to reserve nodes for you. Paste your token only into the `dashlab login` prompt, never into the chat.

You need SSH key access to the cluster, including the `lab` and `campnet` jump hosts.

<details>
<summary>Install by hand</summary>

Needs Python 3.9+ and OpenSSH.

```bash
uv tool install git+https://github.com/DaSH-Lab-CSIS/cli     # or: pipx install ...
```

It's a single file with no dependencies, so copying `dashlab.py` to `~/.local/bin/dashlab` works too, but then it won't update itself.

Run `/token` in Slack, then:

```bash
dashlab login     # paste the token when prompted
```

To let your coding agent use it, copy the text from step 6 of [AGENT_SETUP.md](AGENT_SETUP.md) into its instructions file.

</details>

## Use

```bash
dashlab status --free
dashlab reserve vagator1 --hours 2
dashlab ssh <user>@vagator1
dashlab free vagator1
```

`<user>` is the cluster user for the project you're working on. If you leave it out, `ssh` uses the `User` from your `~/.ssh/config`.

Add `--json` to `status`, `reserve` or `free` for scripts. The exit code is 0 only if everything requested succeeded.

## SSH without `-J`

`dashlab ssh` picks the route for you. It tries these in order and remembers which one worked, so the next connection starts with that one:

1. `lab.dashlab.in`
2. `campnet.dashlab.in`, then `lab.dashlab.in`
3. direct

To get the same with plain `ssh <user>@vagator1`, `scp`, `rsync` and VS Code, run this once:

```bash
dashlab ssh-setup
```

It writes `~/.ssh/dashlab.conf` and includes it at the top of `~/.ssh/config`, after backing that up to `config.before-dashlab`. For node names it takes priority over routes you already had there. Settings it doesn't cover, such as `IdentityFile`, still apply.

If the route is ever wrong, force one with `DASHLAB_ROUTE=lab`, `campnet` or `direct`.

## Updates

Once a day, running `dashlab` also upgrades it to the latest `main` in the background, ready for the next run. This works for `uv` and `pipx` installs. The result is in `~/.config/dashlab/update.log`. Set `DASHLAB_NO_UPDATE=1` to turn it off, and run `uv tool upgrade dashlab-cli` to update right away.

So anything pushed to `main` runs on everyone's device within a day. Run the tests before pushing.

## Tests

```bash
python3 -m unittest discover tests
```
