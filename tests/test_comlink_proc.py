"""The built-in Comlink runner, exercised with a stand-in program (no real Comlink needed)."""
import asyncio
import os
import signal
import socket
import stat
import sys

from bot import comlink_proc

from .test_phase1 import run

STUB = f"""#!{sys.executable}
import http.server, os
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(os.environ["APP_NAME"].encode())
    def log_message(self, *a): pass
print("stub listening", flush=True)
http.server.HTTPServer(("127.0.0.1", int(os.environ["PORT"])), H).serve_forever()
"""


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_enabled_flag(monkeypatch):
    for value, expected in (("true", True), ("1", True), ("On", True), ("", False), ("false", False)):
        monkeypatch.setenv("ENABLE_COMLINK", value)
        assert comlink_proc.enabled() is expected
    monkeypatch.delenv("ENABLE_COMLINK")
    assert comlink_proc.enabled() is False


def test_starts_restarts_and_stops(tmp_path, monkeypatch):
    stub = tmp_path / "fake-comlink"
    stub.write_text(STUB)
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    port = free_port()
    monkeypatch.setenv("COMLINK_BIN", str(stub))
    monkeypatch.setenv("COMLINK_PORT", str(port))
    monkeypatch.delenv("COMLINK_URL", raising=False)
    real_sleep = asyncio.sleep

    async def quick_sleep(seconds):
        await real_sleep(min(seconds, 0.2))  # don't wait out the real restart delay

    monkeypatch.setattr(comlink_proc.asyncio, "sleep", quick_sleep)

    async def go():
        runner = comlink_proc.EmbeddedComlink()
        assert await runner.start() is True
        assert os.environ["COMLINK_URL"] == f"http://127.0.0.1:{port}"  # the SWGOH checker is pointed at it
        first = runner.process.pid
        os.kill(first, signal.SIGKILL)  # crash
        for _ in range(50):
            await real_sleep(0.1)
            if runner.restarts and runner.process.pid != first and await runner.wait_ready(1):
                break
        assert runner.restarts == 1 and runner.process.pid != first
        await runner.stop()
        assert runner.process.returncode is not None
        await real_sleep(0.5)
        assert runner.restarts == 1  # a deliberate stop is not treated as a crash

    run(go())


def test_missing_program_and_external_url(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setenv("COMLINK_BIN", str(tmp_path / "nope"))
        monkeypatch.setenv("COMLINK_URL", "http://other-host:3000")
        runner = comlink_proc.EmbeddedComlink()
        assert await runner.start() is False          # no crash when the program isn't there
        assert os.environ["COMLINK_URL"] == "http://other-host:3000"  # an explicit address is never overridden
        await runner.stop()

    run(go())
