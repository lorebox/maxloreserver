"""Exercise the development commands in isolated checkouts with private ports."""
import errno
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def available_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def listening(port):
    with socket.socket() as client:
        client.settimeout(.2)
        return client.connect_ex(("127.0.0.1", port)) == 0


def wait_for(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.05)
    raise AssertionError(f"Timed out waiting for {predicate}")


class DevServer(unittest.TestCase):
    def setUp(self):
        (ROOT / "target").mkdir(exist_ok=True)
        folder = tempfile.TemporaryDirectory(dir=ROOT / "target", prefix="dev test \u6d4b\u8bd5 ")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.dev = self.root / "dev"
        self.pid = self.dev / "server.pid"
        self.config = self.dev / "local.toml"
        self.logs = self.dev / "logs"
        self.port = available_port()
        for name in ("Makefile", "tools"):
            (self.root / name).symlink_to(ROOT / name)
        (self.root / "packaging").mkdir()
        self.template = (ROOT / "packaging/local.toml").read_text().replace(
            "42337", str(self.port)).replace("42339", str(available_port()))
        (self.root / "packaging/local.toml").write_text(self.template)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("LORE_")}
        self.env.update(TMPDIR=folder.name, TEMP=folder.name, TMP=folder.name)
        self.addCleanup(self.cleanup_server)

    def cleanup_server(self):
        # Never trust a stale test PID without checking the private workspace.
        if self.pid.exists():
            pid = int(self.pid.read_text())
            command = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "command="],
                                     env=dict(os.environ, LC_ALL="C.UTF-8"),
                                     encoding="utf-8", capture_output=True).stdout
            if command.strip().endswith("--config " + str(self.dev)):
                os.kill(pid, signal.SIGTERM)
                wait_for(lambda: not listening(self.port))

    def make(self, *args, success=True, timeout=120):
        with subprocess.Popen(["make", *args], cwd=self.root, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              start_new_session=True, text=True) as proc:
            try:
                output = proc.communicate(timeout=timeout)[0]
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                self.fail(f"make {args} failed to return")
            self.assertEqual(proc.returncode == 0, success, output[-1500:])
            return output

    def fake_binary(self, script):
        binary = self.root / "loreserver"
        binary.write_text("#!/bin/sh\n" + script)
        binary.chmod(0o700)
        report = json.dumps({"reason": "compiler-artifact", "executable": str(binary),
                             "target": {"name": "loreserver", "kind": ["bin"]}})
        cargo = self.root / "cargo"
        cargo.write_text(f"#!/bin/sh\necho '{report}'\n")
        cargo.chmod(0o700)
        self.env["PATH"] = str(self.root) + os.pathsep + self.env["PATH"]

    def test_background(self):
        self.port = available_port()
        self.env["LORE__SERVER__GRPC__PORT"] = str(self.port)
        output = self.make("dev")
        self.assertTrue(listening(self.port), output)
        pid = int(self.pid.read_text())
        self.assertIn(str(pid), output)
        self.assertEqual(os.getsid(pid), pid)
        self.assertEqual(self.config.read_text(), self.template)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertTrue((self.dev / "data").is_dir())
        self.assertTrue((self.logs / "app.log").is_file())
        self.assertGreater((self.logs / "server.log").stat().st_size, 0)
        subprocess.run(["git", "check-ignore", "-q", "dev/local.toml"], cwd=ROOT, check=True)

    def test_bad_config_and_port_in_use(self):
        self.make("dev/local.toml")
        self.config.write_text("invalid [")
        self.make("dev", success=False)
        self.assertFalse(self.pid.exists())
        self.assertEqual(self.config.read_text(), "invalid [")
        self.config.write_text(self.template)
        with socket.socket() as other:
            other.bind(("127.0.0.1", self.port))
            other.listen()
            self.assertIn("in use", self.make("dev", success=False))
            self.assertFalse(self.pid.exists())
            self.assertTrue(listening(self.port))

    def test_listener_address(self):
        self.env["LORE__SERVER__GRPC__HOST"] = "0.0.0.0"
        self.port = available_port()
        self.env["LORE__SERVER__GRPC__PORT"] = str(self.port)
        self.make("dev")
        binary = (self.dev / "server.path").read_text()
        output = subprocess.check_output([binary, "--check-listener"], cwd=self.dev,
                                         env=self.env, text=True)
        self.assertIn(f"grpc-listener=0.0.0.0:{self.port}", output.splitlines())

    @unittest.skipUnless(socket.has_ipv6, "Requires IPv6")
    def test_ipv6_wildcard_listener(self):
        with socket.socket(socket.AF_INET6) as sock:
            sock.bind(("::", 0))
            self.port = sock.getsockname()[1]
        self.env["LORE__SERVER__GRPC__HOST"] = "[::]"
        self.env["LORE__SERVER__GRPC__PORT"] = str(self.port)
        self.make("dev")
        with socket.create_connection(("::1", self.port), timeout=2):
            self.assertTrue(self.pid.is_file())
        self.make("stop")

    def test_listener_race(self):
        self.make("dev")
        other = DevServer()
        other.setUp()
        self.addCleanup(other.doCleanups)
        other.env["LORE__SERVER__GRPC__PORT"] = str(self.port)
        other.env["PROBE"] = (self.dev / "server.path").read_text()
        # Simulate a free port at preflight, then probe the winning workspace.
        other.fake_binary('if [ "$1" = --check-listener ]; then\n'
                          '  if [ ! -f checked ]; then touch checked; exit 3; fi\n'
                          '  exec "$PROBE" "$@"\nfi\nexec sleep 5')
        output = other.make("dev", success=False, timeout=12)
        self.assertIn(f"owns 127.0.0.1:{self.port}", output)
        self.assertFalse(other.pid.exists())
        self.assertTrue(listening(self.port))

    def test_restart_without_lsof(self):
        self.make("dev")
        before = self.pid.read_bytes()
        for tool in ("make", "ps"):
            (self.root / tool).symlink_to(shutil.which(tool))
        self.env.update(PATH=str(self.root), PYTHON=sys.executable)
        self.assertIn("lsof", self.make("restart", success=False))
        self.assertEqual(self.pid.read_bytes(), before)
        self.assertTrue(listening(self.port))

    def test_early_exit(self):
        self.fake_binary('if [ "$1" = --check-listener ]; then exit 3; fi\necho failed >&2\nexit 42')
        output = self.make("dev", success=False)
        self.assertIn("server.log", output)
        self.assertIn("failed", (self.logs / "server.log").read_text())
        self.assertFalse(self.pid.exists())

    def test_startup_timeout(self):
        self.fake_binary('if [ "$1" = --check-listener ]; then exit 3; fi\necho $$ > child\nexec sleep 45')
        output = self.make("dev", success=False, timeout=30)
        self.assertIn("timed out", output)
        self.assertFalse(self.pid.exists())
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.dev / "child").read_text()), 0)

    def run_in_terminal(self, *args):
        path = self.root / (args[-1] + ".out")
        with path.open("w") as stream:
            proc = subprocess.Popen(["make", *args], cwd=self.root, env=self.env,
                                    stdout=stream, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        self.addCleanup(self.interrupt, proc)
        return proc, path

    def interrupt(self, proc):
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGINT)
            try:
                proc.wait(timeout=12)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                raise

    def start_live(self):
        proc, path = self.run_in_terminal("dev", "live")
        wait_for(lambda: proc.poll() is not None or listening(self.port), timeout=120)
        self.assertIsNone(proc.poll(), path.read_text()[-800:])
        self.assertTrue(self.pid.is_file())
        return proc, path

    def test_live(self):
        proc, path = self.start_live()
        wait_for(lambda: "Using config path" in path.read_text() or proc.poll() is not None)
        self.assertIsNone(proc.poll(), path.read_text()[-800:])
        self.interrupt(proc)
        self.assertFalse(listening(self.port))
        self.assertFalse(self.pid.exists())

    def test_live_hangup(self):
        proc, _ = self.start_live()
        os.killpg(proc.pid, signal.SIGHUP)
        proc.wait(timeout=12)
        wait_for(lambda: not listening(self.port) and not self.pid.exists(), timeout=5)
        self.assertFalse((self.dev / "server.path").exists())

    def test_live_modifier(self):
        self.fake_binary('if [ "$1" = --check-listener ]; then exit 3; fi\n'
                         'echo started >> starts\necho streaming >&2\n')
        output = self.make("-j2", "dev", "live")
        self.assertIn("streaming", output)
        self.assertEqual((self.dev / "starts").read_text(), "started\n")
        self.assertIn("make dev live", self.make("live", success=False))

    def test_concurrent_and_duplicate_start(self):
        first, capture = self.run_in_terminal("dev")
        with subprocess.Popen(["make", "dev"], cwd=self.root, env=self.env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as second:
            out = second.communicate(timeout=120)[0]
            first.wait(timeout=120)
            self.assertEqual(sum(p.returncode == 0 for p in (first, second)), 1)
        self.assertIn("make logs", capture.read_text() + out)
        pid = self.pid.read_text()
        self.assertIn("make restart", self.make("dev", "live", success=False, timeout=10))
        self.assertEqual(self.pid.read_text(), pid)
        self.assertTrue(listening(self.port))

    def test_workspace_isolation(self):
        self.make("dev")
        other = DevServer()
        other.setUp()
        self.addCleanup(other.doCleanups)
        other.dev.mkdir()
        # Simulate stale state copied from another checkout of the same binary.
        for path in self.dev.glob("server.*"):
            (other.dev / path.name).write_bytes(path.read_bytes())
        other.make("dev")
        self.assertNotEqual(self.pid.read_text(), other.pid.read_text())
        self.assertTrue(listening(self.port) and listening(other.port))

    def test_unrelated_pid(self):
        with subprocess.Popen(["sleep", "60"]) as unrelated:
            try:
                self.dev.mkdir()
                self.pid.write_text(str(unrelated.pid))
                self.config.write_text("invalid [")
                self.make("dev", success=False)
                self.assertFalse(self.pid.exists())
                self.assertIsNone(unrelated.poll())
            finally:
                unrelated.terminate()

    def test_incomplete_identity(self):
        self.make("dev")
        pid = self.pid.read_text()
        path = self.dev / "server.path"
        original = path.read_bytes()
        try:
            for damaged in (None, b"", b"\xff", b"/wrong/loreserver"):
                for action in ("stop", "restart", "dev"):
                    with self.subTest(damaged=damaged, action=action):
                        self.pid.write_text(pid)
                        if damaged is None:
                            path.unlink(missing_ok=True)
                        else:
                            path.write_bytes(damaged)
                        output = self.make(action, success=False)
                        self.assertIn("server.path", output)
                        self.assertIn(pid.strip(), output)
                        self.assertEqual(self.pid.read_text(), pid)
                        self.assertTrue(listening(self.port))
        finally:
            path.write_bytes(original)
            self.pid.write_text(pid)
        self.make("stop")
        self.assertFalse(self.pid.exists() or listening(self.port))

    def test_incomplete_pid(self):
        self.make("dev")
        original = self.pid.read_bytes()
        path = self.dev / "server.path"
        binary = path.read_bytes()
        try:
            for damaged in (None, b"", b"abc", b"\xff", b"0", b"2147483648"):
                with self.subTest(damaged=damaged):
                    if damaged is None:
                        self.pid.unlink(missing_ok=True)
                    else:
                        self.pid.write_bytes(damaged)
                    for action in ("stop", "restart", "dev"):
                        self.assertIn("server.pid", self.make(action, success=False))
                        self.assertEqual(path.read_bytes(), binary)
                        self.assertEqual(self.pid.read_bytes() if self.pid.exists() else None,
                                         damaged)
                        self.assertTrue(listening(self.port))
        finally:
            self.pid.write_bytes(original)
            path.write_bytes(binary)
        self.make("stop")

    def test_stop_unicode_path_in_c_locale(self):
        self.make("dev")
        pid = self.pid.read_bytes()
        path = self.dev / "server.path"
        binary = path.read_bytes()
        self.env["LC_ALL"] = "C"
        try:
            self.make("stop")
            self.assertFalse(listening(self.port) or self.pid.exists())
        finally:
            if listening(self.port):
                self.pid.write_bytes(pid)
                path.write_bytes(binary)

    def test_unreadable_process_command(self):
        self.make("dev")
        before = self.pid.read_bytes()
        ps = self.root / "ps"
        ps.write_text("#!/bin/sh\nprintf '\\377\\n'\n")
        ps.chmod(0o700)
        self.env["PATH"] = str(self.root) + os.pathsep + self.env["PATH"]
        self.assertIn("Cannot confirm", self.make("stop", success=False))
        self.assertEqual(self.pid.read_bytes(), before)
        self.assertTrue(listening(self.port))

    def test_stop(self):
        self.make("dev")
        self.config.write_text("invalid [")
        self.fake_binary("exit 42")
        (self.root / "cargo").write_text("#!/bin/sh\nexit 42\n")
        self.make("stop")
        self.assertFalse(self.pid.exists() or listening(self.port))
        self.make("stop")
        self.config.write_text(self.template)
        self.env["PATH"] = os.environ["PATH"]
        proc, _ = self.start_live()
        self.make("stop")
        proc.wait(timeout=10)
        self.assertFalse(self.pid.exists() or listening(self.port))

    def test_stop_after_clean_cross_device(self):
        with patch("os.link", side_effect=OSError(errno.EXDEV, "Cross-device link")):
            self.test_stop_after_clean()

    def test_stop_after_clean(self):
        # Use a private executable we can unlink without touching Cargo's output.
        self.make("dev/local.toml")
        self.fake_binary("exit 42")
        binary = self.root / "loreserver"
        binary.unlink()
        report = subprocess.check_output(["cargo", "build", "--locked", "--bin", "loreserver",
                                          "--message-format=json-render-diagnostics"],
                                         cwd=ROOT, text=True)
        source = next(r["executable"] for r in map(json.loads, report.splitlines())
                      if r.get("executable") and r["target"]["name"] == "loreserver")
        try:
            os.link(source, binary)
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
            shutil.copy2(source, binary)
        self.make("dev")
        binary.unlink()
        self.make("stop")
        self.assertFalse(self.pid.exists() or listening(self.port))

    def test_stop_timeout(self):
        self.make("dev")
        pid = int(self.pid.read_text())
        os.kill(pid, signal.SIGSTOP)
        try:
            self.assertIn("timed out", self.make("stop", success=False, timeout=40))
            self.assertEqual(int(self.pid.read_text()), pid)
        finally:
            os.kill(pid, signal.SIGCONT)
        wait_for(lambda: not listening(self.port))
        self.make("stop")
        self.assertFalse(self.pid.exists())

    def test_restart(self):
        self.make("restart")
        self.assertTrue(listening(self.port))
        before = self.pid.read_text()
        marker = self.dev / "data/keep"
        marker.touch()
        with (self.logs / "server.log").open("a") as log:
            log.write("preserve me\n")
        old_port = self.port
        self.port = available_port()
        updated = self.template.replace(str(old_port), str(self.port))
        self.config.write_text(updated)
        self.make("restart")
        self.assertNotEqual(self.pid.read_text(), before)
        self.assertFalse(listening(old_port))
        self.assertTrue(listening(self.port))
        self.assertTrue(marker.exists())
        self.assertEqual(self.config.read_text(), updated)
        self.assertIn("preserve me", (self.logs / "server.log").read_text())
        self.make("stop")

    def test_restart_failures(self):
        proc, _ = self.start_live()
        before = self.pid.read_text()
        self.config.write_text("invalid [")
        self.make("restart", success=False)
        self.assertEqual(self.pid.read_text(), before)
        self.assertTrue(listening(self.port))
        self.config.write_text(self.template)
        self.fake_binary('if [ "$1" = --check-listener ]; then exit 3; fi\nexit 42')
        cargo = self.root / "cargo"
        success = cargo.read_text()
        cargo.write_text("#!/bin/sh\necho building >&2\nexit 1\n")
        self.assertIn("building", self.make("restart", success=False))
        self.assertEqual(self.pid.read_text(), before)
        self.assertTrue(listening(self.port))
        cargo.write_text(success)
        self.assertIn("server.log", self.make("restart", success=False))
        proc.wait(timeout=10)
        self.assertFalse(self.pid.exists() or listening(self.port))

    def test_restart_timeout(self):
        self.make("dev")
        pid = int(self.pid.read_text())
        os.kill(pid, signal.SIGSTOP)
        try:
            self.assertIn("timed out", self.make("restart", success=False, timeout=55))
            self.assertEqual(int(self.pid.read_text()), pid)
        finally:
            os.kill(pid, signal.SIGCONT)
        wait_for(lambda: not listening(self.port))
        self.make("stop")

    def test_logs_missing(self):
        self.assertIn("make dev", self.make("logs", timeout=5))
        self.assertFalse(self.dev.exists())
        self.logs.mkdir(parents=True)
        (self.logs / "app.log").write_text("hook only\n")
        proc, output = self.run_in_terminal("logs")
        wait_for(lambda: proc.poll() is not None or "hook only" in output.read_text())
        self.assertIsNone(proc.poll(), output.read_text())
        self.interrupt(proc)
        self.assertFalse((self.logs / "server.log").exists())
        self.assertFalse(self.config.exists())

    def test_logs_and_lifecycle(self):
        self.make("dev")
        before = self.pid.read_text()
        names = ("server", "app")
        for name in names:
            with (self.logs / f"{name}.log").open("a") as log:
                log.writelines(f"{name}-{i}\n" for i in range(25))
        proc, output = self.run_in_terminal("logs")
        wait_for(lambda: proc.poll() is not None or
                 all(f"{name}-24" in output.read_text() for name in names))
        self.assertIsNone(proc.poll(), output.read_text())
        for name in names:
            self.assertNotIn(f"{name}-4\n", output.read_text())
            self.assertIn(f"{name}-5\n", output.read_text())
            with (self.logs / f"{name}.log").open("a") as log:
                log.write(f"{name}-new\n")
        wait_for(lambda: all(f"{name}-new" in output.read_text() for name in names))
        self.interrupt(proc)
        self.assertTrue(listening(self.port))
        self.assertEqual(self.pid.read_text(), before)
        self.make("restart")
        self.assertNotEqual(self.pid.read_text(), before)
        self.assertTrue(listening(self.port))
        self.make("stop")
        live, _ = self.start_live()
        self.interrupt(live)
        self.assertFalse(self.pid.exists() or listening(self.port))


if __name__ == "__main__":
    unittest.main()
