import io
import json
import ntpath
import os
import posixpath
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import dashlab  # noqa: E402

FAKE_SSH = """#!{python}
import os, socket, sys
with open(os.environ["SSH_LOG"], "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
if "/dev/tcp/" in sys.argv[-1]:
    print("noise from .bashrc", flush=True)
    s = socket.create_connection(("127.0.0.1", int(os.environ["FAKE_PORT"])))
    s.sendall(sys.stdin.buffer.read())
    while data := s.recv(65536):
        os.write(1, data)
"""

NODES = [
    {"id": "vagator1", "status": "free", "mine": False, "reservedBy": None, "expiresAt": None, "description": "Orin"},
    {"id": "colva1", "status": "reserved", "mine": True, "reservedBy": "Me", "expiresAt": "2099-01-01T00:00:00.000Z", "description": "Storage"},
]


class FakeApi(BaseHTTPRequestHandler):
    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.headers["Authorization"] != "Bearer dash_good":
            return self.reply(401, {"error": "Invalid or expired token."})
        self.reply(200, {"name": "Me", "userId": "U1"} if self.path == "/v1/me" else {"nodes": NODES})

    def do_POST(self):
        nodes = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["nodes"]
        self.reply(200, {
            "succeeded": [n for n in nodes if n != "colva1"],
            "failed": [{"id": n, "reason": "already_reserved"} for n in nodes if n == "colva1"],
        })

    def log_message(self, *_args):
        pass


class RouteTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(dashlab, "ROUTE_FILE", Path(tmp.name) / "dashlab" / "last-route")
        patch.start()
        self.addCleanup(patch.stop)

    def route(self, *answering, fresh=False):
        """Return the chosen route and the hosts probed to find it."""
        probed = []
        if not fresh and dashlab.ROUTE_FILE.exists():
            os.utime(dashlab.ROUTE_FILE, (0, 0))

        def answers(host, port=22):
            probed.append(host.split(".")[0])
            return probed[-1] in answering

        env = {k: v for k, v in os.environ.items() if k != "DASHLAB_ROUTE"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(dashlab, "ssh_answers", answers):
            return dashlab.pick_route("vagator1.dashlab.in"), probed

    def test_order(self):
        lab, campnet = dashlab.LAB_JUMP, dashlab.CAMPNET_JUMP
        self.assertEqual(self.route("lab", "campnet", "vagator1"), ([lab], ["lab"]))
        dashlab.ROUTE_FILE.unlink()
        self.assertEqual(self.route("campnet", "vagator1"), ([campnet, lab], ["lab", "campnet"]))
        dashlab.ROUTE_FILE.unlink()
        self.assertEqual(self.route("vagator1"), ([], ["lab", "campnet", "vagator1"]))

    def test_starts_with_last_working_route(self):
        self.route("campnet")
        self.assertEqual(self.route("lab", "campnet")[1], ["campnet"])
        self.assertEqual(self.route("lab")[1], ["campnet", "lab"])
        self.assertEqual(self.route("lab", "campnet")[1], ["lab"])

    def test_fresh_route_is_not_checked_again(self):
        self.route("campnet")
        self.assertEqual(self.route("lab", fresh=True), ([dashlab.CAMPNET_JUMP, dashlab.LAB_JUMP], []))

    def test_nothing_answers_still_lets_ssh_try(self):
        self.assertEqual(self.route()[0], [dashlab.CAMPNET_JUMP, dashlab.LAB_JUMP])
        self.assertIsNone(dashlab.last_route())
        self.route("lab")
        self.assertEqual(self.route()[0], [dashlab.LAB_JUMP])

    def test_ignores_damaged_route_file(self):
        self.route("campnet")
        dashlab.ROUTE_FILE.write_text("junk")
        self.assertEqual(self.route("lab")[1], ["lab"])

    def test_rejects_ssh_options_as_names(self):
        with self.assertRaises(dashlab.DashlabError):
            dashlab.ssh_command(["--", "-oProxyCommand=x"])


class UpdateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patch in [
            mock.patch.object(dashlab, "UPDATE_FILE", Path(tmp.name) / "dashlab" / "latest-version"),
            mock.patch.object(dashlab, "VERSION", "0.9.0"),
        ]:
            patch.start()
            self.addCleanup(patch.stop)

    def check(self, reply):
        """Return the latest version if it's newer, and whether GitHub was asked."""
        kwargs = {"side_effect": reply} if isinstance(reply, Exception) else {"return_value": io.BytesIO(reply)}
        with mock.patch.object(dashlab.urllib.request, "urlopen", **kwargs) as urlopen:
            update = dashlab.available_update()
        return update and update["latest"], urlopen.called

    def test_reported_every_run_but_checked_once_a_day(self):
        self.assertEqual(self.check(b'x = 1\nVERSION = "0.10.0"  # note\n'), ("0.10.0", True))
        self.assertEqual(self.check(b""), ("0.10.0", False))
        old = dashlab.time.time() - dashlab.UPDATE_INTERVAL - 1
        os.utime(dashlab.UPDATE_FILE, (old, old))
        self.assertEqual(self.check(b'VERSION = "0.9.0"\n'), (None, True))

    def test_silent_when_offline_or_unreadable(self):
        self.assertEqual(self.check(OSError("offline")), (None, True))
        self.assertEqual(self.check(b""), (None, False))
        dashlab.UPDATE_FILE.write_text("junk")
        self.assertEqual(self.check(b""), (None, False))


class ProxyProgramTest(unittest.TestCase):
    def quoted(self, argv0, os_name, path_module):
        real = os.name, os.path
        with mock.patch.object(sys, "argv", [argv0]), mock.patch.object(dashlab.shutil, "which", lambda _p: None):
            # Restored right away, because pathlib and others look at these too.
            os.name, os.path = os_name, path_module
            try:
                return dashlab.proxy_program()
            finally:
                os.name, os.path = real

    def test_windows(self):
        # Windows' ssh gives this to CreateProcess, which only understands double quotes.
        self.assertEqual(self.quoted(r"C:\Users\Jo Smith\bin\dashlab", "nt", ntpath), '"C:/Users/Jo Smith/bin/dashlab.exe"')
        self.assertEqual(self.quoted(r"C:\bin\dashlab.exe", "nt", ntpath), '"C:/bin/dashlab.exe"')

    def test_unix(self):
        self.assertEqual(self.quoted("/home/me/bin/dashlab", "posix", posixpath), "/home/me/bin/dashlab")
        self.assertEqual(self.quoted("/my dir/100%/dashlab", "posix", posixpath), "'/my dir/100%%/dashlab'")


class CliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / "bin").mkdir()
        ssh = self.home / "bin" / "ssh"
        ssh.write_text(FAKE_SSH.format(python=sys.executable))
        ssh.chmod(0o755)
        server = HTTPServer(("127.0.0.1", 0), FakeApi)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        # Already checked today, so tests never contact GitHub.
        (self.home / ".config" / "dashlab").mkdir(parents=True)
        (self.home / ".config" / "dashlab" / "latest-version").write_text(dashlab.VERSION)
        self.log = self.home / "ssh.log"
        self.env = {**os.environ, "HOME": tmp.name, "PATH": f"{self.home / 'bin'}:{os.environ['PATH']}",
                    "DASHLAB_ROUTE": "campnet", "SSH_LOG": str(self.log), "FAKE_PORT": str(server.server_port)}

    def run_cli(self, *args, stdin="", code=0):
        r = subprocess.run([sys.executable, str(ROOT / "dashlab.py"), *args], input=stdin, env=self.env,
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def login(self):
        return self.run_cli("login", stdin="dash_good\n")

    def test_login(self):
        self.assertIn("Not logged in", self.run_cli("status", code=1))
        self.assertIn("Invalid or expired", self.run_cli("login", stdin="dash_bad\n", code=1))
        self.assertFalse((self.home / ".config/dashlab/config.json").exists())
        self.assertIn("Logged in as Me", self.login())
        self.assertEqual((self.home / ".config/dashlab/config.json").stat().st_mode & 0o777, 0o600)
        self.run_cli("logout")
        self.run_cli("status", code=1)

    def test_status_reserve_free(self):
        self.login()
        self.assertEqual([n["id"] for n in json.loads(self.run_cli("status", "--free", "--json"))["nodes"]], ["vagator1"])
        self.assertIn("you, ", self.run_cli("status", "--mine"))
        self.assertIn("Reserved for 2h: vagator1", self.run_cli("reserve", "vagator1", "--hours", "2"))
        self.assertIn("Failed: colva1 (already reserved)", self.run_cli("reserve", "vagator1", "colva1", "--hours", "1", code=1))
        self.assertIn("Released: vagator1", self.run_cli("free", "vagator1"))
        self.assertNotIn("dash_good", self.log.read_text())
        self.assertIn("-T -o ProxyJump=dashlab@campnet.dashlab.in dashlab@lab.dashlab.in bash -c", self.log.read_text())

    def test_api_target_per_route(self):
        self.login()
        for route, expected in {
            "lab": "ProxyJump=none dashlab@lab.dashlab.in bash",
            "direct": "ProxyJump=none dashlab@colva1.dashlab.in bash",
        }.items():
            self.env["DASHLAB_ROUTE"] = route
            self.run_cli("status")
            self.assertIn(expected, self.log.read_text().splitlines()[-1])

    def test_ssh_takes_the_same_arguments_as_ssh(self):
        route = "-o HostName=vagator1.dashlab.in -o ProxyJump=dashlab@campnet.dashlab.in,dashlab@lab.dashlab.in "
        for args, expected in {
            "proj@vagator1 ls -la --json": "proj@vagator1 ls -la --json",
            "vagator1": "vagator1",
            "proj@vagator1.dashlab.in": "proj@vagator1",
            "-l proj vagator1 hostname": "-l proj vagator1 hostname",
            "-tt -NL 1:localhost:1 -p22 proj@vagator1": "-tt -NL 1:localhost:1 -p22 proj@vagator1",
            "proj@vagator1 -t htop": "proj@vagator1 -t htop",
            "-- proj@vagator1 ls": "proj@vagator1 ls",
        }.items():
            self.run_cli("ssh", *args.split())
            self.assertEqual(self.log.read_text().splitlines()[-1], route + expected)
        for bad, code in {"-- @vagator1": 1, "-- -x@vagator1": 1, "a@b@vagator1": 1, "-t": 2, "": 2}.items():
            self.run_cli("ssh", *bad.split(), code=code)

    def test_link_and_unlink(self):
        ssh_dir = self.home / ".ssh"
        config, original = ssh_dir / "config", "Host other\n    User x\n"
        self.login()
        self.run_cli("link")
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        self.run_cli("unlink")
        self.assertEqual(config.read_text(), "")

        config.write_text(original)
        out = json.loads(self.run_cli("link", "--json"))
        self.assertEqual(out["linked"], ["vagator1", "colva1"])
        self.assertEqual(Path(out["backup"]).read_text(), original)
        self.assertEqual(config.read_text(), "Include dashlab.conf\n\n" + original)
        self.assertIsNone(json.loads(self.run_cli("link", "--json"))["backup"])
        self.assertEqual(config.read_text(), "Include dashlab.conf\n\n" + original)
        self.assertNotIn("User ", (ssh_dir / "dashlab.conf").read_text())
        for _ in range(2):
            self.run_cli("unlink")
            self.assertEqual(config.read_text(), original)
        self.assertFalse((ssh_dir / "dashlab.conf").exists())

        unusual = b"Host other\r\n    User ren\xe9\r\n"  # Windows line endings, not UTF-8
        config.write_bytes(unusual)
        self.run_cli("link")
        self.run_cli("unlink")
        self.assertEqual(config.read_bytes(), unusual)

    def test_json_everywhere(self):
        self.assertIn("Not logged in", json.loads(self.run_cli("status", "--json", code=1))["error"])
        self.assertIn("--hours", json.loads(self.run_cli("reserve", "vagator1", "--json", code=2))["error"])
        self.assertIn("--hours", self.run_cli("reserve", "vagator1", code=2))
        self.assertEqual(json.loads(self.run_cli("login", "--json", stdin="dash_good\n"))["name"], "Me")
        failed = json.loads(self.run_cli("reserve", "colva1", "--hours", "1", "--json", code=1))["failed"]
        self.assertEqual(failed, [{"id": "colva1", "reason": "already_reserved"}])
        self.assertEqual(json.loads(self.run_cli("logout", "--json")), {"loggedOut": True, "update": None})

    def test_update_is_in_json_or_on_stderr(self):
        self.login()
        (self.home / ".config" / "dashlab" / "latest-version").write_text("99.0.0")
        for args, code in [(["status"], 0), (["free", "vagator1"], 0), (["reserve", "colva1", "--hours", "1"], 1),
                           (["reserve"], 2), (["logout"], 0), (["status"], 1)]:
            out = json.loads(self.run_cli(*args, "--json", code=code))  # also fails if stderr isn't empty
            self.assertEqual(out["update"]["latest"], "99.0.0")
            self.assertIn("uv tool install", out["update"]["message"])
        self.assertIn("99.0.0 is available", self.run_cli("ssh", "proj@vagator1", "true"))


if __name__ == "__main__":
    unittest.main()
