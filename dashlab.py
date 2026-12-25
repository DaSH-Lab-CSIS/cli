#!/usr/bin/env python3
"""dashlab - reserve and reach DaSH cluster nodes. Made for coding agents.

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
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

VERSION = "0.6.3"  # bump this to tell people to upgrade
LATEST_URL = "https://raw.githubusercontent.com/DaSH-Lab-CSIS/cli/main/dashlab.py"
UPGRADE_COMMAND = "uv tool install --force git+https://github.com/DaSH-Lab-CSIS/cli"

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
PROBE_TIMEOUT = 3  # to connect
BANNER_TIMEOUT = 8  # to say hello once connected, which a busy server can be slow to do
ROUTE_FRESH = 60  # seconds

CONFIG_FILE = Path.home() / ".config" / "dashlab" / "config.json"
ROUTE_FILE = CONFIG_FILE.with_name("last-route")
UPDATE_FILE = CONFIG_FILE.with_name("latest-version")
UPDATE_INTERVAL = 24 * 3600
UPDATE_TIMEOUT = 3

SSH_DIR = Path.home() / ".ssh"
LINK_FILE = SSH_DIR / "dashlab.conf"
LINK_INCLUDE = f"Include {LINK_FILE.name}"
# ssh options that take a value, from `man ssh`. Needed to find the node in a command line.
SSH_VALUE_OPTIONS = "BbcDEeFIiJLlmOoPpQRSWw"

NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
REASONS = {
    "already_reserved": "already reserved",
    "disabled": "disabled",
    "not_reserved": "not reserved",
    "not_owner": "reserved by someone else",
}


class DashlabError(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise UsageError(f"{message}\n{self.format_usage().strip()}")


class UsageError(DashlabError):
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
        raise DashlabError("Not logged in. Run `/info token` in Slack, then `dashlab login`.")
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

def parse_version(text):
    return tuple(int(n) for n in text.split("."))


def latest_version():
    """Return the version on main, asking GitHub at most once a day."""
    try:
        if time.time() - UPDATE_FILE.stat().st_mtime < UPDATE_INTERVAL:
            return UPDATE_FILE.read_text().strip()
    except OSError:
        pass
    try:
        with urllib.request.urlopen(LATEST_URL, timeout=UPDATE_TIMEOUT) as response:
            found = re.search(rb'^VERSION = "([\d.]+)"', response.read(), re.MULTILINE)
        version = found.group(1).decode() if found else VERSION
    except (OSError, http.client.HTTPException):
        version = VERSION  # offline: try again tomorrow rather than slowing down every command
    UPDATE_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    UPDATE_FILE.write_text(version)
    return version


def available_update():
    """Return details of a newer version, or None."""
    try:
        latest = latest_version()
        if parse_version(latest) <= parse_version(VERSION):
            return None
    except (OSError, ValueError):
        return None  # never let this get in the way of the actual command
    return {
        "current": VERSION,
        "latest": latest,
        "command": UPGRADE_COMMAND,
        "message": f"dashlab {latest} is available (this is {VERSION}). "
                   f"Agents: tell the user and offer to upgrade with `{UPGRADE_COMMAND}`.",
    }


def print_json(data):
    print(json.dumps({**data, "update": available_update()}, indent=2))


# --- Routing -----------------------------------------------------------------

def ssh_answers(host, port=22):
    try:
        with socket.create_connection((host, port), timeout=PROBE_TIMEOUT) as s:
            s.settimeout(BANNER_TIMEOUT)
            return s.recv(4) == b"SSH-"
    except OSError:
        return False


def last_route():
    try:
        name = ROUTE_FILE.read_text().strip()
    except OSError:
        return None
    return name if name in ROUTES else None


def route_is_fresh():
    try:
        return time.time() - ROUTE_FILE.stat().st_mtime < ROUTE_FRESH
    except OSError:
        return False


def remember_route(name):
    try:
        ROUTE_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        ROUTE_FILE.write_text(name)
    except OSError:
        pass  # only costs a few seconds next time


def pick_route(host, port=22):
    """Return the jump hosts to use for `host`.

    Tries the route that worked last time, then the rest in ROUTES order. A
    route works if its first hop answers. A route confirmed in the last minute is
    used without asking again, because the jump hosts drop connections when many
    are opened at once.
    """
    forced = os.environ.get("DASHLAB_ROUTE")
    if forced:
        if forced not in ROUTES:
            raise DashlabError(f"DASHLAB_ROUTE must be one of: {', '.join(ROUTES)}")
        return ROUTES[forced]

    first_hops = {"lab": (LAB_HOST, 22), "campnet": (CAMPNET_HOST, 22), "direct": (host, port)}
    last = last_route()
    if last and route_is_fresh():
        return ROUTES[last]
    for name in sorted(ROUTES, key=lambda n: n != last):  # stable, so the rest stay in order
        if ssh_answers(*first_hops[name]):
            remember_route(name)
            return ROUTES[name]
    # The check can fail by chance, so let ssh try anyway. If it's a real problem,
    # ssh explains it better than we could.
    return ROUTES[last or "campnet"]


def ssh_command(args):
    """Turn ordinary ssh arguments into an ssh command that uses the right route.

    Keeps the node's short name so that any `Host <node>` settings in
    ~/.ssh/config, such as IdentityFile, still apply.
    """
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] != "--":
        # "-L value" uses up the next argument too, "-Lvalue" and "-tt" don't.
        letters = args[i][1:]
        value_at = next((n for n, c in enumerate(letters) if c in SSH_VALUE_OPTIONS), None)
        i += 2 if value_at == len(letters) - 1 else 1
    options, rest = args[:i], args[i:]
    if rest[:1] == ["--"]:
        rest = rest[1:]
    if not rest:
        raise UsageError("Usage: dashlab ssh [ssh options] [user@]node [command]")

    target, *command = rest
    user, at, node = target.rpartition("@")
    if at:
        check_name(user, "username")
    if node.endswith(f".{DOMAIN}"):
        node = node[:-len(DOMAIN) - 1]
    check_name(node, "node name")
    host = f"{node}.{DOMAIN}"
    jumps = ",".join(pick_route(host)) or "none"
    return ["ssh", "-o", f"HostName={host}", "-o", f"ProxyJump={jumps}", *options, f"{user}{at}{node}", *command]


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

def cmd_login(args):
    if sys.stdin.isatty():
        token = getpass.getpass("Token from /info token in Slack (hidden): ").strip()
    else:
        token = sys.stdin.readline().strip()
    if not re.fullmatch(r"dash_[\w-]+", token, re.ASCII):
        raise DashlabError('That doesn\'t look like a token. It should start with "dash_".')
    me = request(token, "GET", "/v1/me")
    save_config({"token": token})
    if args.json:
        print_json({"name": me["name"], "userId": me["userId"]})
    else:
        print(f"Logged in as {me['name']}.")


def cmd_logout(args):
    CONFIG_FILE.unlink(missing_ok=True)
    if args.json:
        print_json({"loggedOut": True})
        return
    print("Token removed from this device. Use `/info token revoke` in Slack to cancel it everywhere.")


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
        print_json({"nodes": nodes})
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
        print_json(result)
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
    # Cluster users are per project, so there is no default. Without one, ssh
    # falls back to ~/.ssh/config as usual.
    run_replacing_process(ssh_command(args.args))


def proxy_program():
    """Return this program's path, quoted for ProxyCommand."""
    program = os.path.abspath(shutil.which(sys.argv[0]) or sys.argv[0])
    if os.name == "nt":
        if not program.lower().endswith(".exe"):
            program += ".exe"  # launchers strip it from argv[0]
        # Windows' own ssh doesn't understand single quotes, and Git's ssh runs
        # this through a Unix shell. Both accept double quotes and forward slashes.
        quoted = '"' + program.replace("\\", "/") + '"'
    else:
        quoted = shlex.quote(program)
    return quoted.replace("%", "%%")


def read_config(path):
    # Keeps line endings and any non-UTF-8 bytes exactly as they are.
    return path.read_bytes().decode("utf-8", "surrogateescape")


def write_config(path, text):
    path.write_bytes(text.encode("utf-8", "surrogateescape"))


def without_include(text):
    kept = [line for line in text.splitlines(keepends=True) if line.strip() != LINK_INCLUDE]
    return "".join(kept).lstrip("\r\n") if len(kept) < len(text.splitlines()) else text


def cmd_link(args):
    names = [check_name(n["id"], "node name") for n in request(load_config()["token"], "GET", "/v1/nodes")["nodes"]]

    SSH_DIR.mkdir(mode=0o700, exist_ok=True)
    write_config(
        LINK_FILE,
        "# Written by `dashlab link`. Run it again when nodes are added.\n"
        f"Host {' '.join(names)}\n"
        f"    HostName %h.{DOMAIN}\n"
        f"Host {' '.join(f'{n} {n}.{DOMAIN}' for n in names)}\n"
        f"    ProxyCommand {proxy_program()} _proxy %h %p\n"
    )

    main_config = SSH_DIR / "config"
    backup = None
    if not main_config.exists():
        main_config.touch(mode=0o600)
    existing = read_config(main_config)
    if LINK_INCLUDE not in existing.splitlines():
        if existing:
            backup = SSH_DIR / "config.before-dashlab"
            shutil.copy2(main_config, backup)
        # Must come first: ssh uses the first value it finds, and an Include
        # placed after a Host line would only apply to that host.
        write_config(main_config, f"{LINK_INCLUDE}\n\n{existing}")

    if args.json:
        print_json({"linked": names, "backup": str(backup) if backup else None})
        return
    print(f"Linked {len(names)} nodes. Anything that uses ssh can now reach them, e.g. `ssh <user>@{names[0]}`.")
    if backup:
        print(f"Your previous SSH config is saved in {backup}.")


def cmd_unlink(args):
    main_config = SSH_DIR / "config"
    if main_config.exists():
        existing = read_config(main_config)
        if without_include(existing) != existing:
            write_config(main_config, without_include(existing))
    LINK_FILE.unlink(missing_ok=True)
    if args.json:
        print_json({"unlinked": True})
    else:
        print("Unlinked. `dashlab ssh` still works.")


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
    """ProxyCommand used by the config that `dashlab link` writes."""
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
    parser = Parser(prog="dashlab", description="Reserve and reach DaSH cluster nodes.",
                    epilog="Exit code: 0 if everything requested succeeded, 1 if not, 2 for wrong usage.")
    parser.add_argument("--version", action="version", version=VERSION)
    commands = parser.add_subparsers(dest="name", required=True, metavar="command")

    def add(name, func, help_text):
        p = commands.add_parser(name, help=help_text, description=help_text)
        p.set_defaults(func=func, json=False)
        if name != "ssh":
            p.add_argument("--json", action="store_true", help="print JSON, including for errors")
        return p

    p = add("status", cmd_status, "Show nodes and who has them")
    p.add_argument("--free", action="store_true", help="only free nodes")
    p.add_argument("--mine", action="store_true", help="only nodes you reserved")

    p = add("reserve", cmd_reserve, "Reserve nodes")
    p.add_argument("nodes", nargs="+", metavar="node")
    p.add_argument("--hours", type=float, required=True, help="up to 6, or 24 with --paper-deadline")
    p.add_argument("--paper-deadline", action="store_true", help="the user has a paper deadline this week")

    p = add("free", cmd_free, "Release nodes you reserved")
    p.add_argument("nodes", nargs="+", metavar="node")

    p = add("ssh", cmd_ssh, "SSH to a node, picking the route automatically. Takes the same arguments as ssh")
    p.add_argument("args", nargs=argparse.REMAINDER, metavar="[ssh options] [user@]node [command]")

    add("link", cmd_link, "Make plain ssh, scp, VS Code etc. reach nodes, by editing ~/.ssh/config")
    add("unlink", cmd_unlink, "Undo `dashlab link`")

    add("login", cmd_login, "Save your token (get one with /info token in Slack)")
    add("logout", cmd_logout, "Delete the saved token from this device")
    return parser


def main():
    argv = sys.argv[1:]
    # Decided before parsing so that usage errors are JSON too. After `ssh`,
    # --json belongs to the remote command.
    as_json = "--json" in argv and argv[0] != "ssh"
    try:
        if argv[:1] == ["_proxy"]:  # internal, so it is left out of --help
            p = Parser(prog="dashlab _proxy")
            p.add_argument("host")
            p.add_argument("port", type=int)
            return cmd_proxy(p.parse_args(argv[1:])) or 0
        if argv[:1] == ["ssh"] and argv[1:2] not in (["-h"], ["--help"]):
            # argparse would reject ssh's own options.
            args = argparse.Namespace(func=cmd_ssh, args=argv[1:], json=False)
        else:
            args = build_parser().parse_args(argv)
        if not as_json:
            update = available_update()
            if update:
                print(update["message"], file=sys.stderr)
        return args.func(args) or 0
    except DashlabError as err:
        if as_json:
            print_json({"error": str(err)})
        else:
            print(f"dashlab: {err}", file=sys.stderr)
        return 2 if isinstance(err, UsageError) else 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
