import itertools

import numpy as np
import pytest

from client.audio_capture import LoopbackCapture, MicCapture
from client.hub_link import backoff_delays, speaker_url


def test_loopback_missing_device_is_noop():
    def factory(cb):
        raise RuntimeError("no WASAPI loopback device")

    cap = LoopbackCapture(_stream_factory=factory)
    assert cap.start() is False
    cap.stop()  # must not raise
    assert cap.read(timeout=0.01) is None


def test_loopback_resamples_stereo_48k_to_mono_16k():
    class FakePA:
        def __init__(self, cb):
            self.cb, self.running = cb, False

        def start_stream(self):
            self.running = True

        def stop_stream(self):
            self.running = False

        def close(self):
            pass

    streams = []
    cap = LoopbackCapture(blocksize=4096, _stream_factory=lambda cb: streams.append(FakePA(cb)) or streams[-1])
    cap.src_rate, cap.channels = 48000, 2
    assert cap.start() is True and streams[0].running
    frame = np.full((4800, 2), 16384, dtype=np.int16)  # 0.1 s stereo at 48 kHz, value 0.5
    frame[:, 1] = -16384  # right channel inverted: mono mix must be ~0, so use left-only check below
    frame[:, 1] = 16384
    for _ in range(12):  # 1.2 s -> 19200 samples at 16 kHz -> 4 full blocks
        assert streams[0].cb(frame.tobytes(), 4800, None, None) == (None, 0)
    blocks = [cap.read(timeout=0.01) for _ in range(5)]
    assert blocks[4] is None and all(len(b) == 4096 * 4 for b in blocks[:4])
    assert np.frombuffer(blocks[0], dtype=np.float32).mean() == pytest.approx(0.5, abs=1e-3)
    cap.muted = True
    streams[0].cb(frame.tobytes(), 4800, None, None); streams[0].cb(frame.tobytes(), 4800, None, None)
    streams[0].cb(frame.tobytes(), 4800, None, None)
    assert cap.read() == bytes(4096 * 4)
    cap.stop()
    assert not streams[0].running


def test_backoff_sequence():
    assert list(itertools.islice(backoff_delays(), 7)) == [1, 2, 4, 8, 16, 30, 30]


def test_speaker_url_encodes_name():
    assert speaker_url("192.168.10.17", 8085, "daily", "Gian Domenico", "auto") == \
        "ws://192.168.10.17:8085/ws/daily/Gian%20Domenico?lang=auto"


class FakeStream:
    def __init__(self, callback):
        self.callback, self.started = callback, False

    def start(self):
        self.started = True

    def stop(self):
        self.started = False

    def close(self):
        pass


def test_muted_capture_returns_silence():
    streams = []

    def factory(cb):
        s = FakeStream(cb)
        streams.append(s)
        return s

    cap = MicCapture(blocksize=4096, _stream_factory=factory)
    cap.start()
    assert streams[0].started
    block = np.full((4096, 1), 0.5, dtype=np.float32)
    streams[0].callback(block, 4096, None, None)
    assert cap.read() == block[:, 0].tobytes()
    cap.muted = True
    streams[0].callback(block, 4096, None, None)
    assert cap.read() == bytes(4096 * 4)
    assert cap.read(timeout=0.01) is None
    cap.stop()
    assert not streams[0].started


def test_hublink_stops_when_name_taken_by_another_pc():
    import threading
    from websockets.sync.server import serve
    from client.hub_link import HubLink, REPLACED

    def handler(ws):
        ws.send('{"type": "error", "code": "replaced", "message": "the name is now used by another connection"}')
        ws.close(REPLACED, "replaced")

    with serve(handler, "127.0.0.1", 0) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.socket.getsockname()[1]

        class Silent:
            def read(self, timeout=0.5): return None

        states, msgs = [], []
        link = HubLink(f"ws://127.0.0.1:{port}/ws/daily/Muhammad", Silent(), msgs.append, states.append)
        t = threading.Thread(target=link.run, daemon=True)
        t.start()
        t.join(timeout=10)
        server.shutdown()
    assert not t.is_alive(), "HubLink kept reconnecting after being replaced"
    assert msgs and msgs[0]["code"] == "replaced"
    assert states[-1].startswith("stopped: your name is in use")


def test_hublink_stops_when_loopback_already_active():
    import threading
    from websockets.sync.server import serve
    from client.hub_link import HubLink, LOOPBACK_ACTIVE

    def handler(ws):
        ws.send('{"type": "error", "code": "loopback_active", "message": "another computer is already captioning"}')
        ws.close(LOOPBACK_ACTIVE, "loopback_active")

    with serve(handler, "127.0.0.1", 0) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.socket.getsockname()[1]

        class Silent:
            def read(self, timeout=0.5): return None

        states, msgs = [], []
        link = HubLink(f"ws://127.0.0.1:{port}/ws/daily/Remote-Call", Silent(), msgs.append, states.append)
        t = threading.Thread(target=link.run, daemon=True)
        t.start()
        t.join(timeout=10)
        server.shutdown()
    assert not t.is_alive()
    assert msgs and msgs[0]["code"] == "loopback_active"
    assert states[-1].startswith("stopped: another PC is already captioning")


def test_match_odoo_user(monkeypatch):
    import io
    from client import hub_link

    users = [{"id": 59, "name": "Muhammad Abbasi", "email": "abbasi@a176lab.it"}]

    class FakeResp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr("urllib.request.urlopen", lambda url, timeout=3.0: FakeResp(
        f'{{"users": {users}}}'.replace("'", '"').encode()))
    assert hub_link.match_odoo_user("127.0.0.1", 8085, "Muhammad", "abbasi@a176lab.it") == (True, "Muhammad Abbasi", "")
    ok, _, msg = hub_link.match_odoo_user("127.0.0.1", 8085, "Unknown", "missing@a176lab.it")
    assert ok is False and "non trovata" in msg


def test_strip_status_is_plain_language():
    from client.hub_link import friendly_state
    assert friendly_state("connected", "daily") == "In diretta · daily"
    assert friendly_state("connected", "daily", paused=True) == "In pausa · daily"
    assert friendly_state("reconnecting (ConnectionRefusedError)", "daily") == "Riconnessione al server…"
    assert friendly_state("stopped", "daily").startswith("Fermo.")
    assert friendly_state("stopped: your name is in use on another PC (change it in config.json)", "d").startswith("Stopped: your name")


def _f32(seconds, amp=0.1):
    return (np.ones(int(16000 * seconds), np.float32) * amp).tobytes()


def test_minute_backup_writes_one_file_per_minute_cut_at_a_pause(tmp_path):
    """Each minute goes to disk at once, cut at the quietest moment near the minute so words are not split;
    names are the start time in ms and follow on without gaps."""
    import wave
    from client.backup import MinuteBackup
    b = MinuteBackup(tmp_path, clock=lambda: 1000.0 + 0.5)
    for i in range(130):                                        # 65 s in 0.5 s blocks, a pause at 57-58 s
        b.add(_f32(0.5, 0.0 if i in (114, 115) else 0.1))
    files = sorted(tmp_path.glob("*.wav"))
    assert [f.stem for f in files] == ["1000000"]
    with wave.open(str(files[0])) as w:
        assert 57.0 <= w.getnframes() / 16000 <= 58.0
    b.flush()
    files = sorted(tmp_path.glob("*.wav"))
    with wave.open(str(files[0])) as w0, wave.open(str(files[1])) as w1:
        assert int(files[1].stem) == 1000000 + round(w0.getnframes() / 16)
        assert (w0.getnframes() + w1.getnframes()) == 65 * 16000
    assert not list(tmp_path.glob("*.part"))


def test_uploader_sends_waiting_minutes_and_keeps_them_while_the_hub_is_down(tmp_path):
    """A minute is deleted from this PC only after the hub has stored it; with the hub unreachable the files
    wait and go up later, oldest first."""
    from client.backup import Uploader
    folder = tmp_path / "2026-12-23_1000_Plant" / "Pietro Artale"
    folder.mkdir(parents=True)
    for ms in (2000, 1000):
        (folder / f"{ms}.wav").write_bytes(b"RIFF....WAVE" + bytes(10))
    sent, up = [], {"ok": False}

    def put(url, body):
        if not up["ok"]:
            raise OSError("hub unreachable")
        sent.append(url)

    u = Uploader(tmp_path, lambda: "http://hub:8085", put=put)
    assert u.upload_pending() == 0 and len(list(folder.glob("*.wav"))) == 2
    up["ok"] = True
    assert u.drain(timeout=5) is True
    assert sent == ["http://hub:8085/api/meetings/2026-12-23_1000_Plant/audio/Pietro%20Artale/1000",
                    "http://hub:8085/api/meetings/2026-12-23_1000_Plant/audio/Pietro%20Artale/2000"]
    assert not list(folder.glob("*.wav"))


def test_hublink_keeps_recording_the_backup_while_disconnected():
    """Audio is read and backed up even when the hub cannot be reached, so an outage loses nothing."""
    import threading
    import time
    from client.hub_link import HubLink

    class Mic:
        def read(self, timeout=0.5):
            time.sleep(0.01); return _f32(0.1)

    class Rec:
        def __init__(self): self.n, self.flushed = 0, False
        def add(self, data): self.n += 1
        def flush(self): self.flushed = True

    rec = Rec()
    link = HubLink("ws://127.0.0.1:1/ws/daily/Muhammad", Mic(), lambda m: None, backup=rec)
    threading.Thread(target=link.run, daemon=True).start()
    time.sleep(0.6)
    link.stop()
    assert rec.n >= 10 and rec.flushed


@pytest.mark.parametrize("reason,enter_ends", [("idle", False), ("empty", False), ("manual", True)])
def test_end_meeting_prompt_centred_and_enter_only_when_asked(reason, enter_ends, monkeypatch):
    """The app opens this prompt by itself (silence, everyone left): it must be centred and focused, and an
    Enter typed into a chat must not end the meeting. When the user clicked Termina, Enter confirms."""
    tk = pytest.importorskip("tkinter")
    monkeypatch.syspath_prepend("client")  # the agent's modules import each other by bare name, as in the exe
    from setup_dialog import ask_end_meeting
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    seen = {}

    def probe():
        win = [c for c in root.winfo_children() if isinstance(c, tk.Toplevel)][-1]
        win.update_idletasks()
        seen["centre_x"] = abs(win.winfo_x() + win.winfo_width() // 2 - win.winfo_screenwidth() // 2)
        win.event_generate("<Return>")
        root.after(200, lambda: win.winfo_exists() and win.event_generate("<Escape>"))

    root.after(300, probe)
    root.after(5000, lambda: [c.destroy() for c in root.winfo_children()])  # never hang the suite
    choice = ask_end_meeting(root, "test", reason)
    root.destroy()
    assert seen["centre_x"] < 20
    assert choice == ("finalize" if enter_ends else "cancel")
