import json
import os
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
        self.reply(200, {"name": "Me"} if self.path == "/v1/me" else {"nodes": NODES})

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

    def route(self, *answering):
        """Return the chosen route and the hosts probed to find it."""
        probed = []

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

    def test_nothing_reachable_keeps_last_route(self):
        self.route("campnet")
        with self.assertRaises(dashlab.DashlabError):
            self.route()
        self.assertEqual(dashlab.last_route(), "campnet")

    def test_ignores_damaged_route_file(self):
        self.route("campnet")
        dashlab.ROUTE_FILE.write_text("junk")
        self.assertEqual(self.route("lab")[1], ["lab"])

    def test_rejects_ssh_options_as_names(self):
        with self.assertRaises(dashlab.DashlabError):
            dashlab.ssh_command("-oProxyCommand=x")


class UpdateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        env = {k: v for k, v in os.environ.items() if k != "DASHLAB_NO_UPDATE"}
        for patch in [
            mock.patch.object(dashlab, "UPDATE_STAMP", self.dir / "config" / "last-update"),
            mock.patch.object(dashlab, "UPDATE_LOG", self.dir / "config" / "update.log"),
            mock.patch.object(sys, "prefix", str(self.dir)),
            mock.patch.object(dashlab.shutil, "which", lambda name: name),
            mock.patch.dict(os.environ, env, clear=True),
        ]:
            patch.start()
            self.addCleanup(patch.stop)

    def updates(self):
        with mock.patch.object(dashlab.subprocess, "Popen") as popen:
            dashlab.start_update()
        return [c.args[0][0] for c in popen.call_args_list]

    def test_once_a_day(self):
        (self.dir / "uv-receipt.toml").touch()
        self.assertEqual(self.updates(), ["uv"])
        self.assertEqual(self.updates(), [])
        old = dashlab.time.time() - dashlab.UPDATE_INTERVAL - 1
        os.utime(dashlab.UPDATE_STAMP, (old, old))
        self.assertEqual(self.updates(), ["uv"])

    def test_pipx_unmanaged_and_opt_out(self):
        self.assertEqual(self.updates(), [])
        (self.dir / "pipx_metadata.json").touch()
        with mock.patch.dict(os.environ, {"DASHLAB_NO_UPDATE": "1"}):
            self.assertEqual(self.updates(), [])
        self.assertEqual(self.updates(), ["pipx"])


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
        self.assertEqual([n["id"] for n in json.loads(self.run_cli("status", "--free", "--json"))], ["vagator1"])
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

    def test_ssh_passes_command_through(self):
        self.login()
        options = "-o HostName=vagator1.dashlab.in -o ProxyJump=dashlab@campnet.dashlab.in,dashlab@lab.dashlab.in "
        for args, expected in [
            (["proj@vagator1"], "-l proj vagator1"),
            (["-l", "proj", "vagator1"], "-l proj vagator1"),
            (["vagator1"], "vagator1"),
        ]:
            self.run_cli("ssh", *args, "ls", "-la", "--json")
            self.assertEqual(self.log.read_text().splitlines()[-1], f"{options}{expected} ls -la --json")
        for bad in ["@vagator1", "-x@vagator1", "a@b@vagator1"]:
            self.run_cli("ssh", "--", bad, code=1)

    def test_ssh_setup_keeps_existing_config_and_is_repeatable(self):
        self.login()
        ssh_dir = self.home / ".ssh"
        ssh_dir.mkdir()
        (ssh_dir / "config").write_text("Host other\n    User x\n")
        self.run_cli("ssh-setup")
        first = (ssh_dir / "config").read_text()
        self.assertEqual(first, "Include dashlab.conf\n\nHost other\n    User x\n")
        self.run_cli("ssh-setup")
        self.assertEqual((ssh_dir / "config").read_text(), first)
        self.assertEqual((ssh_dir / "config.before-dashlab").read_text(), "Host other\n    User x\n")
        written = (ssh_dir / "dashlab.conf").read_text()
        self.assertIn("Host vagator1 colva1\n", written)
        self.assertNotIn("User ", written)


if __name__ == "__main__":
    unittest.main()
