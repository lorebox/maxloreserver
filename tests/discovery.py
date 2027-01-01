"""Exercise live channel changes against the generated TLS platform."""
import os
import subprocess
import time
from contextlib import contextmanager, ExitStack
from dev_server import available_port
from test_push import Push


def wait_for(condition, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return
        time.sleep(.05)
    raise AssertionError("Timed out waiting for discovery state")


def check_discovery(binary, work, cert, key):
    port = available_port()
    policy = work / "policy"
    selection = work / "selection"
    events = work / "connection"

    @contextmanager
    def receiver():
        with events.open("w") as output:
            server = subprocess.Popen([binary, cert, key], cwd=work, stdout=output,
                                      env=dict(os.environ, TEST_LISTEN_ADDRESS=f"127.0.0.1:{port}"))
            try:
                wait_for(lambda: events.stat().st_size)
                yield
            finally:
                server.terminate()
                server.wait(timeout=5)

    @contextmanager
    def instance():
        case = Push()
        try:
            case.setUp()
            case.env["SSL_CERT_FILE"] = str(work / "ca.pem")
            case.launch(f"mode='discovery'\ntimeout_ms=5000\nendpoint='https://localhost:{port}'\n"
                        "token='shared-private'\npre_failure_policy='allow'\n")
            wait_for(lambda: 'ready' in (case.app / "logs/app.log").read_text())
            case.create()
            case.commit("baseline")
            yield case
        finally:
            case.doCleanups()

    # A server restart must wake the client even if no calls are in flight.
    policy.write_text("deny")
    selection.write_text("PHASE_POST")
    with ExitStack() as stack:
        with receiver():
            case = stack.enter_context(instance())
        selection.write_text("PHASE_PRE")
        with receiver():
            wait_for(lambda: "ready " in events.read_text(), 13)
            wait_for(lambda: "BranchPush.Pre" in (case.app / "logs/app.log").read_text())
            assert "invoke " not in events.read_text()
            result = case.lore("push", success=False)
            assert "denied" in result.lower() and "internal error" not in result.lower(), result
            assert "PHASE_PRE" in events.read_text()

    selection.write_text("none")
    with receiver(), instance() as case:
        selection.write_text("PHASE_PRE")
        wait_for(lambda: events.read_text().count("ready ") >= 2, 13)
        wait_for(lambda: "BranchPush.Pre" in (case.app / "logs/app.log").read_text())
        case.lore("push", success=False)
        policy.write_text("precondition")
        result = case.lore("push", success=False)
        assert "pre check failed" in result.lower() and "internal error" not in result.lower(), result
        policy.write_text("cancelled")
        case.lore("push", success=False)
        policy.write_text("timeout")
        case.lore("push")
        wait_for(lambda: '"decision":"allow","failures":[{"reason":' in
                 (case.app / "logs/app.log").read_text())
    selection.unlink()
