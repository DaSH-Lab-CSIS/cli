# dashlab

Lets coding agents reserve DaSH cluster nodes and SSH to them. Reservations are made under your Slack name.

**Run it on your own device, not on a cluster node.** Your token is personal, so keep it off shared machines.

## Install

Paste this into Claude Code, Codex or another coding agent on your device:

```text
Set up the dashlab CLI for me by following
https://raw.githubusercontent.com/DaSH-Lab-CSIS/cli/main/AGENT_SETUP.md
```

It installs the CLI and learns how to use it. You log in yourself: run `/info token` in Slack, then `dashlab login` in a terminal. Never paste the token into the chat.

You need Python 3.9+, OpenSSH, and an SSH key that works on the `lab` and `campnet` jump hosts.

## Commands

```bash
dashlab status --free --json
dashlab reserve vagator1 --hours 2 --json
dashlab ssh <user>@vagator1 nvidia-smi
dashlab free vagator1 --json
```

`<user>` is the cluster user of the project you're working on. If you leave it out, `ssh` uses the `User` from `~/.ssh/config`.

`dashlab ssh` takes the same arguments as `ssh`, for example `-L 8888:localhost:8888`. To copy files with it, use `rsync -e "dashlab ssh" file <user>@vagator1:path/`.

## Use plain ssh, scp and VS Code

```bash
dashlab link
```

After this, `ssh <user>@vagator1` does the same as `dashlab ssh <user>@vagator1`. So does everything else that uses SSH: `scp`, `sftp`, `rsync`, `git`, VS Code, Cursor and JetBrains.

It writes `~/.ssh/dashlab.conf` and includes it at the top of `~/.ssh/config`, saving your previous config as `config.before-dashlab`. It replaces any routes you had there for cluster nodes. Other settings, such as `User` and `IdentityFile`, still apply.

Run it again when nodes are added. To undo it, run `dashlab unlink`, and do that before uninstalling the CLI.

## Output

Every command except `ssh` takes `--json`:

| Command | Output |
|---|---|
| `status` | `{"nodes": [{"id", "description", "tags", "status", "reservedBy", "mine", "expiresAt"}]}`, where `status` is `free`, `reserved` or `disabled` |
| `reserve`, `free` | `{"succeeded": ["vagator1"], "failed": [{"id", "reason"}]}` |
| `link` | `{"linked": ["vagator1"], "backup"}`, where `backup` is a path or `null` |
| `unlink` | `{"unlinked": true}` |
| `login` | `{"name", "userId"}` |
| `logout` | `{"loggedOut": true}` |
| any error | `{"error": "message"}` |

All of these also have `update`. It is `null`, or `{"current", "latest", "command", "message"}` when there is a newer version. Agents should then suggest upgrading with `command`.

Failure reasons are `already_reserved`, `disabled`, `not_reserved` and `not_owner`.

The exit code is 0 if everything requested succeeded, 1 if not, and 2 for wrong usage. `ssh` returns the remote command's exit code.

## Routes

Depending on where you are, `lab.dashlab.in` may only be reachable through `campnet.dashlab.in`. The CLI handles this for every command, and for linked nodes. It tries these in order, and starts with the one that worked last time:

1. `lab.dashlab.in`
2. `campnet.dashlab.in`, then `lab.dashlab.in`
3. direct

It checks again if the last check was over a minute ago. If you've just changed networks and a connection fails, wait a minute and retry.

The jump hosts may drop connections if you open many at once, so avoid starting more than a few at the same time.

To force a route, set `DASHLAB_ROUTE` to `lab`, `campnet` or `direct`.

## Updates

The CLI checks GitHub once a day for a newer version. It reports one in `update` with `--json`, and on stderr otherwise. It never updates itself. To upgrade:

```bash
uv tool install --force git+https://github.com/DaSH-Lab-CSIS/cli
```

## Development

```bash
python3 -m unittest discover tests
```

To release a version, bump `VERSION` in `dashlab.py` and push to `main`.
