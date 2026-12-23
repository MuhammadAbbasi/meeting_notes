"""Self-update swap against a throwaway HTTP 'hub' (no real exe needed: the logic only moves files)."""
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from client.updater import cleanup_old, update_if_newer


@pytest.fixture()
def hub():
    state = {"blob": b"MZ new build" * 1000, "corrupt": False}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/api/agent":
                body = json.dumps({"sha256": hashlib.sha256(state["blob"]).hexdigest().upper()}).encode()
            elif self.path == "/download/OfficeMeetingAgent.exe":
                body = state["blob"][:-1] if state["corrupt"] else state["blob"]
            else:
                self.send_error(404); return
            self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", state
    srv.shutdown()


def test_swaps_in_newer_build_and_keeps_old_for_cleanup(hub, tmp_path):
    base, state = hub
    exe = tmp_path / "OfficeMeetingAgent.exe"
    exe.write_bytes(b"MZ old build")
    assert update_if_newer(base, exe) is True
    assert exe.read_bytes() == state["blob"]
    assert exe.with_suffix(".old").read_bytes() == b"MZ old build"
    cleanup_old(exe)
    assert not exe.with_suffix(".old").exists()


def test_same_build_is_left_alone(hub, tmp_path):
    base, state = hub
    exe = tmp_path / "OfficeMeetingAgent.exe"
    exe.write_bytes(state["blob"])
    assert update_if_newer(base, exe) is False
    assert not exe.with_suffix(".old").exists()


def test_damaged_download_keeps_working_build(hub, tmp_path):
    base, state = hub
    state["corrupt"] = True
    exe = tmp_path / "OfficeMeetingAgent.exe"
    exe.write_bytes(b"MZ old build")
    assert update_if_newer(base, exe) is False
    assert exe.read_bytes() == b"MZ old build"
    assert not exe.with_suffix(".new").exists() and not exe.with_suffix(".old").exists()


def test_hub_unreachable_is_not_an_error(tmp_path):
    exe = tmp_path / "OfficeMeetingAgent.exe"
    exe.write_bytes(b"MZ old build")
    assert update_if_newer("http://127.0.0.1:9", exe) is False
    assert exe.read_bytes() == b"MZ old build"
