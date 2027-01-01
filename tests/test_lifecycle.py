from functools import cache
import os
from pathlib import Path
import shutil
import socket
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from dev_server import available_port
from test_package import EXE, WIN, make_package


@cache
def distribution_archive():
    return make_package()


def probe_inherited_interrupt(kernel, binary, port):
    """Run only inside the test's dedicated Windows console."""
    import dev_server

    if not kernel.SetConsoleCtrlHandler(None, True):
        raise OSError("Cannot configure the parent's Ctrl+C ignore flag")
    with subprocess.Popen([binary, "--config", "."], cwd=Path(binary).parent.parent) as server:
        try:
            dev_server.wait_for(lambda: server.poll() is not None or dev_server.listening(port),
                                timeout=15)
            if server.poll() is not None:
                raise AssertionError(f"Server exited before Ctrl+C: {server.returncode}")
            if not kernel.GenerateConsoleCtrlEvent(0, 0):
                raise OSError("Cannot send Ctrl+C in the isolated console")
            code = server.wait(timeout=30)
            if code != 0:
                raise AssertionError(f"Unexpected exit after Ctrl+C: {code}")
        except BaseException:
            if server.poll() is None:
                server.kill()
            raise


class Distribution(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="test instance ")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        shutil.unpack_archive(distribution_archive(), self.root)
        self.app = self.root / "maxloreserver"
        self.pid = self.app / "server.pid"
        self.port = available_port()
        config = self.app / "local.toml"
        self.settings = config.read_text(encoding="utf-8").replace("42337", str(self.port)).replace(
            "42339", str(available_port()))
        config.write_text(self.settings, encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("LORE_")}
        self.env.update(TMPDIR=str(self.root), TEMP=str(self.root), TMP=str(self.root),
                        HOME=str(self.root), XDG_CONFIG_HOME=str(self.root))
        self.addCleanup(self.stop)

    def command(self, action):
        if WIN:
            return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", self.app / (action + ".ps1")]
        return [self.app / (action + ".sh")]

    def invoke(self, action, success=True):
        result = subprocess.run(self.command(action), env=self.env, cwd=self.root, timeout=35)
        self.assertEqual(result.returncode == 0, success)

    def stop(self):
        if self.pid.exists():
            self.invoke("stop")

    def check(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=1):
            pass

class Lifecycle(Distribution):
    @unittest.skipIf(WIN, "Unix launcher upgrade")
    def test_stop_previous_launcher(self):
        app = self.app.resolve()
        with subprocess.Popen([app / "bin/loreserver", "--config", app, "--env", "config"],
                              cwd=app, env=self.env, stdout=subprocess.DEVNULL,
                              stderr=subprocess.STDOUT) as child:
            try:
                for _ in range(100):
                    self.assertIsNone(child.poll())
                    try:
                        self.check()
                        break
                    except OSError:
                        time.sleep(.1)
                else:
                    self.fail("previous launcher not ready")
                self.pid.write_text(str(child.pid), encoding="utf-8")
                self.invoke("stop")
                self.assertFalse(self.pid.exists())
                self.assertEqual(child.wait(timeout=3), 0)
            finally:
                if child.poll() is None:
                    child.terminate()

    def test_background(self):
        self.pid.write_text(str(os.getpid()), encoding="utf-8")
        self.invoke("stop")
        self.assertFalse(self.pid.exists())
        self.invoke("start")
        self.check()
        old = int(self.pid.read_text(encoding="utf-8"))
        if not WIN:
            command = subprocess.check_output(
                ["ps", "-ww", "-p", str(old), "-o", "command="], encoding="utf-8")
            app = self.app.resolve()
            self.assertEqual(command.strip(), f"{app}/bin/loreserver --config {app}")
        self.invoke("start", False)
        self.assertEqual(int(self.pid.read_text(encoding="utf-8")), old)
        for name in ("data", "logs/server.log", "logs/app.log"):
            self.assertTrue((self.app / name).exists(), name)
            self.assertFalse((self.root / name).exists())
        marker = self.app / "data" / "keep"
        marker.touch()
        self.invoke("restart")
        self.check()
        self.assertNotEqual(int(self.pid.read_text(encoding="utf-8")), old)
        self.assertTrue(marker.exists())
        self.invoke("stop")
        self.assertFalse(self.pid.exists())
        with self.assertRaises(OSError):
            self.check()

    @unittest.skipUnless(WIN, "Windows console signals")
    def test_inherited_ctrl_c_ignore(self):
        # Keep the broadcast off the test runner's console. Use the actual
        # server handle rather than emulating the launcher's PID file.
        helper = (
            "import ctypes, sys; from test_lifecycle import probe_inherited_interrupt; "
            "probe_inherited_interrupt(ctypes.windll.kernel32, sys.argv[1], int(sys.argv[2]))"
        )
        subprocess.run([sys.executable, "-c", helper, self.app / "bin" / EXE, str(self.port)],
                       cwd=Path(__file__).resolve().parent, env=self.env, check=True,
                       creationflags=subprocess.CREATE_NEW_CONSOLE, timeout=60)
        with self.assertRaises(OSError):
            self.check()

    def test_effective_port(self):
        settings = self.settings.replace(str(self.port), format(self.port, "_"))
        (self.app / "local.toml").write_text(settings, encoding="utf-8")
        self.invoke("start")
        self.check()
        self.invoke("stop")
        self.port = available_port()
        self.env["LORE__SERVER__GRPC__PORT"] = str(self.port)
        self.invoke("start")
        self.check()

    def test_probe_uses_server_environment(self):
        self.env["LORE_ENV"] = "integration"
        (self.app / "integration.toml").write_text("[server.grpc]\nenabled=false\n", encoding="utf-8")
        result = subprocess.run([self.app / "bin" / EXE, "--check-listener"],
                                cwd=self.app, env=self.env, capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode, 1)
        self.assertIn("disabled", result.stderr)

    def test_config_required(self):
        (self.app / "local.toml").unlink()
        self.assert_config_rejected()

    @unittest.skipIf(WIN, "Unix file permissions")
    def test_unreadable_config(self):
        config = self.app / "local.toml"
        config.chmod(0)
        self.addCleanup(config.chmod, 0o600)
        if os.access(config, os.R_OK):
            self.skipTest("Current user can still read the file")
        self.assert_config_rejected()

    def assert_config_rejected(self):
        for options in [[], ["-Foreground" if WIN else "-f"]]:
            with self.subTest(options=options):
                child = subprocess.Popen(self.command("start") + options, cwd=self.root,
                                         env=self.env, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.PIPE, encoding="utf-8")
                try:
                    _, err = child.communicate(timeout=3)
                    self.assertNotEqual(child.returncode, 0)
                    self.assertIn("local.toml", err)
                    self.assertFalse(self.pid.exists())
                finally:
                    if child.poll() is None:
                        self.stop()
                        child.wait(timeout=15)

    def test_invalid_config(self):
        (self.app / "local.toml").write_text(self.settings+"\nbroken [", encoding="utf-8")
        self.invoke("start", False)
        self.assertFalse(self.pid.exists())

    def test_invalid_hook_config(self):
        (self.app / "local.toml").write_text(self.settings +
            "\n[hooks.maxloreserver]\nenabled=true\nmode='discovery'\nendpoint='https://localhost:10000'\n", encoding="utf-8")
        self.invoke("start", False)
        self.assertFalse(self.pid.exists())

    @unittest.skipIf(WIN, "Unix signals")
    def test_foreground_interrupt(self):
        with subprocess.Popen(self.command("start") + ["-f"], cwd=self.root, env=self.env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT) as child:
            try:
                for _ in range(150):
                    self.assertIsNone(child.poll())
                    try:
                        self.check()
                        break
                    except OSError:
                        time.sleep(.1)
                else:
                    self.fail("foreground not ready")
                child.send_signal(signal.SIGINT)
                self.assertEqual(child.wait(timeout=15), 0)
                self.assertFalse(self.pid.exists())
            finally:
                if child.poll() is None:
                    child.kill()

    def test_foreground(self):
        diagnostics = self.root / "foreground.log"
        with diagnostics.open("wb") as output, subprocess.Popen(
                self.command("start") + (["-Foreground"] if WIN else ["-f"]),
                cwd=self.root, env=self.env, stdout=subprocess.DEVNULL,
                stderr=output) as child:
            try:
                for _ in range(150):
                    self.assertIsNone(child.poll())
                    try:
                        self.check()
                        break
                    except OSError:
                        time.sleep(.1)
                else:
                    self.fail("foreground not ready")
                self.invoke("stop")
                result = child.wait(timeout=15)
                if result:
                    self.fail(f"Foreground exited with {result}: {diagnostics.read_bytes()[-2000:]!r}")
                self.assertFalse(self.pid.exists())
            finally:
                if child.poll() is None:
                    child.kill()


if __name__ == "__main__":
    unittest.main()
