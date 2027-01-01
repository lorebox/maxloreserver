"""Exercise an in-place Linux/macOS upgrade using two application archives."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from queue import Queue
import shutil
import subprocess
import threading
from unittest.mock import patch

import test_lifecycle
from test_push import Push


def check_upgrade(previous, current):
    events = Queue()

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            events.put(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(204)
            self.end_headers()

    case = Push()
    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with patch.object(test_lifecycle, "distribution_archive", return_value=previous):
                case.setUp()
            app = case.app

            def version(tag):
                report = subprocess.check_output([app / "bin/loreserver", "-V"], text=True)
                case.assertIn(f"/ Lore {tag} (", report)
                print(report.strip())

            def push(text):
                signature = case.commit(text)
                case.lore("push")
                event = events.get(timeout=5)
                case.assertEqual(event["requested_revision"], signature)
                return event

            version("v0.15.0")
            case.launch("mode='static'\n[[hooks.maxloreserver.routes]]\n"
                        "hook_point='BranchPush'\nphase='post'\n"
                        f"url='http://127.0.0.1:{server.server_port}/post'\n")
            config = (app / "local.toml").read_bytes()
            case.create()
            first = push("original")
            second = push("updated")
            case.lore("branch", "create", "feature")
            feature = push("feature content")
            case.assertNotEqual(feature["branch_id"], first["branch_id"])

            case.stop()
            staging = case.root / "upgrade"
            shutil.unpack_archive(current, staging)
            for name in ("bin/loreserver", "start.sh", "stop.sh", "restart.sh"):
                (staging / "maxloreserver" / name).replace(app / name)
            version("v0.16.1")
            case.invoke("start")
            case.assertEqual((app / "local.toml").read_bytes(), config)
            url = f"lore://127.0.0.1:{case.port}/test"

            def clone(name, text, *options):
                case.work = case.root / name
                case.work.mkdir()
                case.lore("clone", url, ".", *options)
                case.assertEqual((case.work / "hello.txt").read_text(), text)

            clone("old", "original", "--revision", first["requested_revision"])
            clone("other", "feature content", "--branch", "feature")
            clone("latest", "updated")
            history = case.lore("revision", "history")
            for event in (first, second):
                case.assertIn(event["requested_revision"], history)
            after = push("after upgrade")
            case.assertEqual(after["repository_id"], first["repository_id"])
            case.assertEqual(after["branch_id"], second["branch_id"])
            case.assertEqual(after["revision_number"], second["revision_number"] + 1)
            case.invoke("restart")
            clone("verify", "after upgrade")
            print("Upgrade, history, branches, post delivery and restart passed")
        finally:
            case.doCleanups()
            server.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous", type=Path)
    parser.add_argument("current", type=Path)
    args = parser.parse_args()
    check_upgrade(args.previous, args.current)
