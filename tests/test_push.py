"""Run from a clean distribution with the Lore CLI and a controlled receiver."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import subprocess
import threading
import time
import unittest
import test_lifecycle


class Push(test_lifecycle.Distribution):

    def lore(self, *args, success=True):
        result = subprocess.run(["lore", "--identity", "alice", "--non-interactive", *args],
                                cwd=self.work, env=self.env, encoding="utf-8", timeout=20,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(result.returncode == 0, success, result.stdout)
        return result.stdout

    def launch(self, settings):
        (self.app / "local.toml").write_text(self.settings + "\n[hooks.maxloreserver]\nenabled=true\n" + settings, encoding="utf-8")
        self.invoke("start")
        self.work = self.root / "work"
        self.work.mkdir()

    def create(self):
        self.lore("repository", "create", f"lore://127.0.0.1:{self.port}/test")

    def commit(self, text):
        (self.work / "hello.txt").write_text(text, encoding="utf-8")
        self.lore("stage", "hello.txt")
        result = self.lore("commit", text)
        return re.search(r"Signature\s*:\s*([0-9a-f]{64})", result).group(1)

    def discovery(self, endpoint, root, ca):
        self.env["SSL_CERT_FILE"] = str(ca)
        self.launch(f"mode='discovery'\ntimeout_ms=5000\nendpoint='{endpoint}'\ntoken='shared-private'\n")
        def logs():
            return (self.app / "logs/app.log").read_text(encoding="utf-8")
        for _ in range(100):
            if "ready" in logs():
                break
            time.sleep(.05)
        self.assertIn("ready", logs())
        self.create()
        signature = self.commit("first")
        result = self.lore("push")
        self.assertIn("ok", result)
        for _ in range(100):
            if "confirmed" in logs():
                break
            time.sleep(.05)
        self.assertIn("confirmed", logs())
        records = [json.loads(line) for line in logs().splitlines()]
        payload = next(row["payload"] for row in records if row.get("payload", {}).get("hook_point") == "BranchPush")
        self.assertEqual(payload["requested_revision"], signature)
        self.assertNotIn("final_revision", payload)
        self.commit("second")
        for mode in ["deny", "timeout"]:
            (root / "policy").write_text(mode, encoding="utf-8")
            self.lore("push", success=False)
        self.assertNotIn("shared-private", logs())

    @unittest.skipUnless(hasattr(os, "mkfifo"), "Unix named pipe")
    def test_slow_log_does_not_delay_pre(self):
        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["content-length"]))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"decision":"allow"}')

        with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as http:
            threading.Thread(target=http.serve_forever, daemon=True).start()
            try:
                self.launch("mode='static'\ntimeout_ms=350\n[[hooks.maxloreserver.routes]]\n"
                            "hook_point='BranchPush'\nphase='pre'\n"
                            f"url='http://127.0.0.1:{http.server_port}/check'\n")
                self.create()
                self.commit("slow log")
                log = self.app / "logs/app.log"
                log.unlink()
                os.mkfifo(log)
                start = time.monotonic()
                try:
                    self.lore("push")
                    self.assertLess(time.monotonic() - start, 1)
                finally:
                    reader = os.open(log, os.O_RDONLY | os.O_NONBLOCK)
                    try:
                        data = b""
                        deadline = time.monotonic() + 3
                        while b"\n" not in data and time.monotonic() < deadline:
                            try:
                                data += os.read(reader, 65536)
                            except BlockingIOError:
                                pass
                            time.sleep(.01)
                        self.assertIn(b'"decision":"allow"', data)
                    finally:
                        os.close(reader)
            finally:
                http.shutdown()

    @unittest.skipUnless(os.name == "posix", "Requires /bin/sh")
    def test_command_and_http_checks(self):
        calls = []
        decision = "allow"

        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                calls.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"decision": decision, "message": "http rule"}).encode())

        with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as http:
            threading.Thread(target=http.serve_forever, daemon=True).start()
            try:
                self.launch(f"""mode = "static"
[[hooks.maxloreserver.routes]]
hook_point = "BranchPush"
phase = "pre"
url = "http://127.0.0.1:{http.server_port}/pre"
[hooks.command]
enabled = true
[[hooks.command.run]]
hook_points = ["BranchPush"]
handler = "pre"
program = "/bin/sh"
args = ["-c", "echo checked >> checks && test ! -f refuse"]
""")
                self.create()
                self.commit("both checks")
                refuse = self.app / "refuse"
                refuse.touch()
                self.lore("push", success=False)
                checks = self.app / "checks"
                self.assertEqual(checks.read_text(encoding="utf-8").splitlines(), ["checked"])
                refuse.unlink()
                decision = "deny"
                self.assertIn("http rule", self.lore("push", success=False))
                decision = "allow"
                # Dispatcher order is unspecified. Both checks must run once on success.
                before = len(calls), len(checks.read_text(encoding="utf-8").splitlines())
                self.lore("push")
                self.assertEqual(len(calls), before[0] + 1)
                self.assertEqual(len(checks.read_text(encoding="utf-8").splitlines()), before[1] + 1)
            finally:
                http.shutdown()

    def test_http(self):
        seen = []
        mode = "allow"

        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                data = self.rfile.read(int(self.headers["content-length"]))
                request = json.loads(data)
                seen.append((self.path, self.headers.get("authorization"), data))
                if mode == "timeout":
                    time.sleep(1)
                    return
                if self.path == "/post" and sum(p == self.path for p, _, _ in seen) == 1:
                    self.close_connection = True
                    return
                self.send_response(200)
                self.end_headers()
                if self.path == "/pre":
                    self.wfile.write(json.dumps({"decision": mode, "message": "protected"}).encode())
                elif self.path == "/response":
                    self.wfile.write(json.dumps({"message": "version/" + request["final_revision"]}).encode())

        with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as http:
            threading.Thread(target=http.serve_forever, daemon=True).start()
            try:
                settings = "mode='static'\ntimeout_ms=350\n"
                for phase in ["pre", "post", "response"]:
                    settings += ("[[hooks.maxloreserver.routes]]\nhook_point='BranchPush'\n"
                                 f"phase='{phase}'\nurl='http://127.0.0.1:{http.server_port}/{phase}'\n")
                try:
                    self.launch(settings)
                except AssertionError:
                    log = self.app / "logs/server.log"
                    if log.is_file():
                        print(log.read_text(encoding="utf-8", errors="replace")[-3000:])
                    raise
                self.create()
                signature = self.commit("first")
                result = self.lore("push")
                for _ in range(50):
                    if len(seen) >= 4:
                        break
                    time.sleep(.05)
                self.assertIn("version/" + signature, result)
                self.assertEqual(len(seen), 4)
                posts = [data for path, _, data in seen if path == "/post"]
                self.assertEqual(posts[0], posts[1])
                post = json.loads(posts[0])
                self.assertEqual(post["requested_revision"], signature)
                self.assertNotIn("final_revision", post)
                self.assertEqual(post["revision_number"], 1)
                self.assertTrue(all(token is None for _, token, _ in seen))
                self.commit("second")
                for mode in ["deny", "timeout"]:
                    before = len(seen)
                    result = self.lore("push", success=False)
                    time.sleep(.15)
                    paths = [p for p, _, _ in seen[before:]]
                    if mode == "deny":
                        self.assertEqual(paths, ["/pre"])
                        self.assertIn("protected", result)
                    else:
                        # A transient UNAVAILABLE may be retried by the CLI.
                        self.assertTrue(paths)
                        self.assertEqual(set(paths), {"/pre"})
                log = (self.app / "logs/app.log").read_text(encoding="utf-8")
                self.assertIn("timeout", log)
                self.assertIn("confirmed", log)
            finally:
                http.shutdown()


if __name__ == "__main__":
    unittest.main()
