# dashlab

Reserve DaSH cluster nodes and SSH to them, from your terminal or a coding agent.

**Run it on your own device, not on a cluster node.** Your token is personal, so keep it off shared machines.

## Install

Needs Python 3.9+, OpenSSH, and SSH key access to the cluster, including the `lab` and `campnet` jump hosts. Install straight from GitHub:

```bash
uv tool install git+https://github.com/DaSH-Lab-CSIS/cli     # or: pipx install ...
```

It's a single file with no dependencies, so copying `dashlab.py` to `~/.local/bin/dashlab` works too.

Run `/token` in Slack, then:

```bash
dashlab login <your cluster username>     # paste the token when prompted
```

## Use

```bash
dashlab status --free
dashlab reserve vagator1 --hours 2
dashlab ssh vagator1
dashlab free vagator1
```

Add `--json` to `status`, `reserve` or `free` for scripts. The exit code is 0 only if everything requested succeeded.

## SSH without `-J`

`dashlab ssh` picks the route for you. It tries these in order and remembers which one worked, so the next connection starts with that one:

1. `lab.dashlab.in`
2. `campnet.dashlab.in`, then `lab.dashlab.in`
3. direct

To get the same with plain `ssh vagator1`, `scp`, `rsync` and VS Code, run this once:

```bash
dashlab ssh-setup
```

It writes `~/.ssh/dashlab.conf` and includes it at the top of `~/.ssh/config`, after backing that up to `config.before-dashlab`. For node names it takes priority over routes you already had there. Settings it doesn't cover, such as `IdentityFile`, still apply.

If the route is ever wrong, force one with `DASHLAB_ROUTE=lab`, `campnet` or `direct`.

## Claude Code

Add this to `~/.claude/CLAUDE.md` on your device:

> Before using a DaSH cluster node, check it with `dashlab status --json` and reserve it with `dashlab reserve <node> --hours <n> --json`. Run commands on it with `dashlab ssh <node> <command>`. Release it with `dashlab free <node>` when done. Never use `--paper-deadline`, or free a node you didn't reserve in this session, without asking me.

## Tests

```bash
python3 -m unittest discover tests
```
