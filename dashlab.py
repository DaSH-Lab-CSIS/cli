#!/usr/bin/env python3
"""dashlab - reserve and reach DaSH cluster nodes from your own device.

No dependencies beyond Python 3.9+ and OpenSSH.

The scheduler bot's API listens only on colva1's localhost, so requests go
through a small relay command over SSH. SSH routes are picked automatically, see pick_route().
"""

import argparse
import getpass
import http.client
import io
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

DOMAIN = "dashlab.in"
API_PORT = int(os.environ.get("DASHLAB_API_PORT", "4680"))
API_TIMEOUT = 60

LAB_HOST = f"lab.{DOMAIN}"
LAB_JUMP = f"dashlab@{LAB_HOST}"  # this is colva1, where the bot runs
COLVA1_HOST = f"colva1.{DOMAIN}"  # the same machine from inside the lab network
CAMPNET_HOST = f"campnet.{DOMAIN}"
CAMPNET_JUMP = f"dashlab@{CAMPNET_HOST}"
ROUTES = {  # in the order they are tried
    "lab": [LAB_JUMP],
    "campnet": [CAMPNET_JUMP, LAB_JUMP],
    "direct": [],
}
PROBE_TIMEOUT = 3

CONFIG_FILE = Path.home() / ".config" / "dashlab" / "config.json"
ROUTE_FILE = CONFIG_FILE.with_name("last-route")
UPDATE_STAMP = CONFIG_FILE.with_name("last-update")
UPDATE_LOG = CONFIG_FILE.with_name("update.log")
UPDATE_INTERVAL = 24 * 3600
PACKAGE = "dashlab-cli"
SSH_DIR = Path.home() / ".ssh"
SSH_INCLUDE = "dashlab.conf"

NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
REASONS = {
    "already_reserved": "already reserved",
    "disabled": "disabled",
    "not_reserved": "not reserved",
    "not_owner": "reserved by someone else",
}


class DashlabError(Exception):
    pass


def check_name(value, what):
    # Also keeps a value starting with "-" from being read as an ssh option.
    if not NAME_RE.fullmatch(value):
        raise DashlabError(f"Invalid {what}: {value!r}")
    return value


# --- Config ------------------------------------------------------------------

def load_config():
    try:
        return json.loads(CONFIG_FILE.read_text())
    except FileNotFoundError:
        raise DashlabError("Not logged in. Run /token in Slack, then `dashlab login`.")
    except ValueError:
        raise DashlabError(f"{CONFIG_FILE} is damaged. Run `dashlab login` again.")


def save_config(config):
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(config, f, indent=2)
    os.replace(tmp, CONFIG_FILE)


# --- Updates -----------------------------------------------------------------

def update_command():
    """Return the command that upgrades this install, or None if it can't be."""
    prefix = Path(sys.prefix)
    for marker, command in {
        "uv-receipt.toml": ["uv", "tool", "upgrade", PACKAGE],
        "pipx_metadata.json": ["pipx", "upgrade", PACKAGE],
    }.items():
        if (prefix / marker).exists():
            return command if shutil.which(command[0]) else None
    return None  # a copied file or a development checkout


def start_update():
    """Once a day, upgrade in the background. Takes effect on the next run."""
    if os.environ.get("DASHLAB_NO_UPDATE"):
        return
    try:
        if time.time() - UPDATE_STAMP.stat().st_mtime < UPDATE_INTERVAL:
            return
    except OSError:
        pass
    command = update_command()
    if not command:
        return
    try:
        UPDATE_STAMP.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        UPDATE_STAMP.touch()
        with open(UPDATE_LOG, "w") as log:
            subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    except OSError:
        pass  # never let updating get in the way of the actual command


# --- Routing -----------------------------------------------------------------

def ssh_answers(host, port=22):
    try:
        with socket.create_connection((host, port), timeout=PROBE_TIMEOUT) as s:
            s.settimeout(PROBE_TIMEOUT)
            return s.recv(4) == b"SSH-"
    except OSError:
        return False


def last_route():
    try:
        name = ROUTE_FILE.read_text().strip()
    except OSError:
        return None
    return name if name in ROUTES else None


def remember_route(name):
    try:
        ROUTE_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        ROUTE_FILE.write_text(name)
    except OSError:
        pass  # only costs a few seconds next time


def pick_route(host, port=22):
    """Return the jump hosts to use for `host`.

    Tries the route that worked last time, then the rest in ROUTES order. A
    route works if its first hop answers.
    """
    forced = os.environ.get("DASHLAB_ROUTE")
    if forced:
        if forced not in ROUTES:
            raise DashlabError(f"DASHLAB_ROUTE must be one of: {', '.join(ROUTES)}")
        return ROUTES[forced]

    first_hops = {"lab": (LAB_HOST, 22), "campnet": (CAMPNET_HOST, 22), "direct": (host, port)}
    last = last_route()
    for name in sorted(ROUTES, key=lambda n: n != last):  # stable, so the rest stay in order
        if ssh_answers(*first_hops[name]):
            if name != last:
                remember_route(name)
            return ROUTES[name]
    raise DashlabError(f"Could not reach {LAB_HOST}, {CAMPNET_HOST} or {host}. Check your network connection.")


def ssh_command(node, user=None, options=()):
    """Build an ssh command for a node. Uses its short name so that any
    `Host <node>` settings in ~/.ssh/config, such as IdentityFile, still apply."""
    check_name(node, "node name")
    host = f"{node}.{DOMAIN}"
    jumps = ",".join(pick_route(host)) or "none"
    cmd = ["ssh", "-o", f"HostName={host}", "-o", f"ProxyJump={jumps}"]
    if user:
        cmd += ["-l", check_name(user, "username")]
    return [*cmd, *options, node]


def run_replacing_process(cmd):
    try:
        if os.name == "nt":  # exec on Windows returns to the shell immediately
            sys.exit(subprocess.call(cmd))
        os.execvp(cmd[0], cmd)
    except FileNotFoundError:
        raise DashlabError("ssh is not installed.")


# --- API over SSH ------------------------------------------------------------

class _Response:
    def __init__(self, data):
        self._data = data

    def makefile(self, *_args, **_kwargs):
        return io.BytesIO(self._data)


def request(token, method, path, body=None):
    payload = b"" if body is None else json.dumps(body).encode()
    head = (
        f"{method} {path} HTTP/1.1\r\n"
        "Host: localhost\r\n"
        f"Authorization: Bearer {token}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(payload)}\r\n"
        "Connection: close\r\n\r\n"
    )
    # Not `ssh -W`, which keys with forwarding disabled can't use. The token goes
    # through stdin so that it doesn't show up in process lists.
    relay_command = f"bash -c 'exec 3<>/dev/tcp/127.0.0.1/{API_PORT} && cat >&3 && cat <&3'"
    # The last jump host is colva1 itself, so there is no need to go any further.
    *jumps, target = pick_route(COLVA1_HOST) or [f"dashlab@{COLVA1_HOST}"]
    cmd = ["ssh", "-T", "-o", f"ProxyJump={','.join(jumps) or 'none'}", target, relay_command]
    try:
        # stderr is inherited so ssh can explain its own failures.
        raw = subprocess.run(cmd, input=head.encode() + payload, stdout=subprocess.PIPE, timeout=API_TIMEOUT).stdout
    except FileNotFoundError:
        raise DashlabError("ssh is not installed.")
    except subprocess.TimeoutExpired:
        raise DashlabError(f"No response after {API_TIMEOUT}s. Run `dashlab status --mine` to see whether anything changed.")
    raw = raw[max(raw.find(b"HTTP/1."), 0):]  # skip anything the remote shell's startup files print
    if not raw:
        raise DashlabError(f"Could not reach the scheduler. Check that your SSH key works for {target} and that the bot is running.")

    try:
        response = http.client.HTTPResponse(_Response(raw))
        response.begin()
        data = json.loads(response.read())
    except (http.client.HTTPException, ValueError):
        raise DashlabError("Unexpected response from the scheduler.")
    if response.status != 200:
        raise DashlabError(data.get("error", f"HTTP {response.status}"))
    return data


# --- Commands ----------------------------------------------------------------

def cmd_login(_args):
    if sys.stdin.isatty():
        token = getpass.getpass("Token from /token in Slack (hidden): ").strip()
    else:
        token = sys.stdin.readline().strip()
    if not re.fullmatch(r"dash_[\w-]+", token, re.ASCII):
        raise DashlabError('That doesn\'t look like a token. It should start with "dash_".')
    me = request(token, "GET", "/v1/me")
    save_config({"token": token})
    print(f"Logged in as {me['name']}.")


def cmd_logout(_args):
    CONFIG_FILE.unlink(missing_ok=True)
    print("Token removed from this device. Use `/token revoke` in Slack to cancel it everywhere.")


def time_left(expires_at):
    expires = datetime.strptime(expires_at, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    minutes = max(0, round((expires - datetime.now(timezone.utc)).total_seconds() / 60))
    return f"{minutes // 60}h {minutes % 60}m left"


def cmd_status(args):
    nodes = request(load_config()["token"], "GET", "/v1/nodes")["nodes"]
    if args.free:
        nodes = [n for n in nodes if n["status"] == "free"]
    if args.mine:
        nodes = [n for n in nodes if n["mine"]]
    if args.json:
        print(json.dumps(nodes, indent=2))
        return
    if not nodes:
        print("No matching nodes.")
    for n in nodes:
        holder = ""
        if n["reservedBy"]:
            holder = f"{'you' if n['mine'] else n['reservedBy']}, {time_left(n['expiresAt'])}"
        print(f"{n['id']:<12} {n['status']:<9} {holder:<30} {n['description']}")


def report(result, verb, as_json):
    if as_json:
        print(json.dumps(result, indent=2))
    else:
        if result["succeeded"]:
            print(f"{verb}: {', '.join(result['succeeded'])}")
        for f in result["failed"]:
            print(f"Failed: {f['id']} ({REASONS.get(f['reason'], f['reason'])})", file=sys.stderr)
    return 1 if result["failed"] else 0


def cmd_reserve(args):
    body = {"nodes": args.nodes, "hours": args.hours, "paperDeadline": args.paper_deadline}
    return report(request(load_config()["token"], "POST", "/v1/reserve", body), f"Reserved for {args.hours:g}h", args.json)


def cmd_free(args):
    return report(request(load_config()["token"], "POST", "/v1/free", {"nodes": args.nodes}), "Released", args.json)


def cmd_ssh(args):
    # Cluster users are per project, so there is no default. Without one, ssh falls back to ~/.ssh/config as usual.
    user, at, node = args.target.rpartition("@")
    if at:
        check_name(user, "username")
    run_replacing_process([*ssh_command(node, user or args.login), *args.command])


def cmd_ssh_setup(_args):
    names = [check_name(n["id"], "node name") for n in request(load_config()["token"], "GET", "/v1/nodes")["nodes"]]
    program = os.path.abspath(shutil.which(sys.argv[0]) or sys.argv[0])
    proxy = shlex.quote(program).replace("%", "%%")

    SSH_DIR.mkdir(mode=0o700, exist_ok=True)
    (SSH_DIR / SSH_INCLUDE).write_text(
        "# Written by `dashlab ssh-setup`. Run it again when nodes are added.\n"
        f"Host {' '.join(names)}\n"
        f"    HostName %h.{DOMAIN}\n"
        f"    ProxyCommand {proxy} _proxy %h %p\n"
    )

    main_config = SSH_DIR / "config"
    existing = main_config.read_text() if main_config.exists() else ""
    include = f"Include {SSH_INCLUDE}"
    if include not in existing.splitlines():
        if existing:
            shutil.copy2(main_config, SSH_DIR / "config.before-dashlab")
        # Must come first: ssh uses the first value it finds, and an Include
        # placed after a Host line would only apply to that host.
        main_config.write_text(f"{include}\n\n{existing}")
        main_config.chmod(0o600)
        print(f"Added `{include}` to {main_config}.")
    print(f"Done. ssh, scp, rsync and VS Code now work with plain node names, e.g. `ssh <user>@{names[0]}`.")


def relay(sock):
    """Copy stdin to the socket and the socket to stdout, until the socket closes."""
    def upload():
        try:
            while data := os.read(0, 65536):
                sock.sendall(data)
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    threading.Thread(target=upload, daemon=True).start()
    try:
        while data := sock.recv(65536):
            view = memoryview(data)
            while view:
                view = view[os.write(1, view):]
    except OSError:
        pass


def cmd_proxy(args):
    """ProxyCommand used by the config that `dashlab ssh-setup` writes."""
    check_name(args.host, "host")
    jumps = pick_route(args.host, args.port)
    if jumps:
        *earlier, last = jumps
        via = ["-J", ",".join(earlier)] if earlier else []
        run_replacing_process(["ssh", *via, "-W", f"{args.host}:{args.port}", last])
    try:
        sock = socket.create_connection((args.host, args.port), timeout=15)
    except OSError as err:
        raise DashlabError(f"Could not connect to {args.host}: {err}")
    sock.settimeout(None)
    relay(sock)
    # Skip normal shutdown, which can hang on the thread still reading stdin.
    os._exit(0)


def build_parser():
    parser = argparse.ArgumentParser(prog="dashlab", description="Reserve and reach DaSH cluster nodes.",
                                     epilog="Exit code is 0 only if everything requested succeeded.")
    commands = parser.add_subparsers(dest="name", required=True, metavar="command")

    def add(name, func, help_text, json_flag=False):
        p = commands.add_parser(name, help=help_text, description=help_text)
        p.set_defaults(func=func)
        if json_flag:
            p.add_argument("--json", action="store_true", help="machine-readable output")
        return p

    p = add("status", cmd_status, "Show nodes and who has them", json_flag=True)
    p.add_argument("--free", action="store_true", help="only free nodes")
    p.add_argument("--mine", action="store_true", help="only nodes you reserved")

    p = add("reserve", cmd_reserve, "Reserve nodes", json_flag=True)
    p.add_argument("nodes", nargs="+", metavar="node")
    p.add_argument("--hours", type=float, required=True, help="up to 6, or 24 with --paper-deadline")
    p.add_argument("--paper-deadline", action="store_true", help="you have a paper deadline this week")

    p = add("free", cmd_free, "Release nodes you reserved", json_flag=True)
    p.add_argument("nodes", nargs="+", metavar="node")

    p = add("ssh", cmd_ssh, "SSH to a node, picking the route automatically")
    p.add_argument("-l", "--login", metavar="user", help="same as <user>@<node>")
    p.add_argument("target", metavar="[user@]node", help="user is the cluster user of the project you're working on")
    p.add_argument("command", nargs=argparse.REMAINDER, help="command to run on the node")

    add("ssh-setup", cmd_ssh_setup, "Make plain `ssh <user>@<node>`, scp, rsync and VS Code pick the route too")

    add("login", cmd_login, "Save your token (get one with /token in Slack)")
    add("logout", cmd_logout, "Delete the saved token from this device")
    return parser


def main():
    # Internal, so it is left out of --help.
    if sys.argv[1:2] == ["_proxy"]:
        p = argparse.ArgumentParser(prog="dashlab _proxy")
        p.add_argument("host")
        p.add_argument("port", type=int)
        args, func = p.parse_args(sys.argv[2:]), cmd_proxy
    else:
        args = build_parser().parse_args()
        func = args.func
        start_update()
    try:
        return func(args) or 0
    except DashlabError as err:
        print(f"dashlab: {err}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
