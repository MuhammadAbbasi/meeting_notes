import asyncio

import numpy as np
import pytest

from server.transcriber import (
    MockTranscriber,
    Segment,
    SegmentTracker,
    build_handshake,
    make_transcriber,
)


def seg(start, end, text, completed):
    return {"start": f"{start:.3f}", "end": f"{end:.3f}", "text": text, "completed": completed}


def test_tracker_emits_completed_once():
    t = SegmentTracker()
    msg = [seg(0, 1, " a ", True)]
    assert t.ingest(msg) == [Segment(0.0, 1.0, "a", True)]
    assert t.ingest(msg) == []


def test_tracker_partial_follows_completed():
    t = SegmentTracker()
    a = seg(0, 1, "a", True)
    assert t.ingest([a, seg(1, 1.5, "b", False)]) == [
        Segment(0.0, 1.0, "a", True),
        Segment(1.0, 1.5, "b", False),
    ]
    assert t.ingest([a, seg(1, 1.8, "b2", False)]) == [Segment(1.0, 1.8, "b2", False)]


def test_tracker_skips_empty_partial():
    assert SegmentTracker().ingest([seg(0, 0.5, "  ", False)]) == []


def test_build_handshake_matches_contract():
    assert build_handshake("m:s:abcd1234", None, "x/y") == {
        "uid": "m:s:abcd1234",
        "language": None,
        "task": "transcribe",
        "model": "x/y",
        "use_vad": True,
        "send_last_n_segments": 10,
        "no_speech_thresh": 0.45,
        "clip_audio": False,
        "same_output_threshold": 10,
        "audio_format": "float32",
    }


def silence(samples):
    return np.zeros(samples, dtype=np.float32).tobytes()


def run_mock(script=None, feeds=(16000, 16000)):
    got = []

    async def on_segments(segs):
        got.append(list(segs))

    async def main():
        m = MockTranscriber("Muhammad", script)
        await m.start(on_segments)
        for n in feeds:
            await m.feed(silence(n))
        await m.close()

    asyncio.run(main())
    return got


def test_mock_emits_partial_then_completed():
    got = run_mock()
    assert got[0] == [Segment(0.0, 1.0, "Muhammad ", False)]  # first 9 of 18 chars
    assert got[1] == [Segment(0.0, 2.0, "Muhammad segment 1", True)]


def test_mock_uses_script():
    got = run_mock(["ciao", "come va"], feeds=(32000, 32000, 32000))
    completed = [s for batch in got for s in batch if s.completed]
    assert [s.text for s in completed] == ["ciao", "come va", "Muhammad segment 3"]
    assert completed[1] == Segment(2.0, 4.0, "come va", True)


def test_make_transcriber_mock_from_env(monkeypatch):
    monkeypatch.setenv("TRANSCRIBER", "mock")
    monkeypatch.delenv("MOCK_SCRIPT", raising=False)
    assert make_transcriber("daily", "Muhammad", "auto").kind == "mock"


def test_make_transcriber_whisperlive_default(monkeypatch):
    monkeypatch.delenv("TRANSCRIBER", raising=False)
    t = make_transcriber("daily", "Gabriele", "it")
    assert t.kind == "whisperlive"
    assert t.uid.startswith("daily:Gabriele:") and len(t.uid.split(":")[-1]) == 8
    assert t.language == "it"
    assert make_transcriber("daily", "Gabriele", "auto").language is None


def test_whisperlive_full_is_retried_then_reported():
    """WAIT (server full) is retried; persistent WAIT ends as a clear 'full' error, success connects."""
    import asyncio
    import json as _json
    from websockets.asyncio.server import serve
    from server.transcriber import TranscriberUnavailable, WhisperLiveTranscriber

    async def scenario(waits_before_ready):
        n = {"conn": 0}

        async def handler(ws):
            await ws.recv()
            n["conn"] += 1
            if n["conn"] <= waits_before_ready:
                await ws.send(_json.dumps({"uid": "u", "status": "WAIT", "message": 0.1}))
                await ws.wait_closed()
            else:
                await ws.send(_json.dumps({"uid": "u", "message": "SERVER_READY"}))
                await ws.wait_closed()

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            t = WhisperLiveTranscriber(f"ws://127.0.0.1:{port}", "u", None, "m")
            try:
                await t.start(lambda segs: None, full_retries=2, retry_s=0.05)
                ok = True
            except TranscriberUnavailable as e:
                ok = str(e)
            await t.close()
            return ok, n["conn"]

    assert asyncio.run(scenario(2)) == (True, 3)            # full twice, then a slot frees up
    err, conns = asyncio.run(scenario(99))
    assert "full" in err and conns == 3                       # gives up after the retries


def test_whisperlive_last_sentence_after_end_of_audio_is_kept():
    """Under load WhisperLive needs seconds to transcribe the leftover audio after END_OF_AUDIO; the hub
    must wait for it (seen on the server: a speaker's closing sentence lost with 6 streams on the GPU)."""
    import json as _json
    import time as _time
    from websockets.asyncio.server import serve
    from server.transcriber import WhisperLiveTranscriber

    async def scenario():
        got = []

        async def handler(ws):
            await ws.recv()
            await ws.send(_json.dumps({"uid": "u", "message": "SERVER_READY"}))
            async for frame in ws:
                if frame == b"END_OF_AUDIO":
                    await asyncio.sleep(3.0)
                    await ws.send(_json.dumps({"uid": "u", "segments": [seg(88.0, 91.5, "Grazie a tutti", True)]}))
                    await ws.close()
                    return

        async def on_segments(segs):
            got.extend(s.text for s in segs)

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            t = WhisperLiveTranscriber(f"ws://127.0.0.1:{port}", "u", "it", "m")
            await t.start(on_segments)
            t0 = _time.monotonic()
            await t.end()
            took = _time.monotonic() - t0
            await t.close()
            return got, took

    got, took = asyncio.run(scenario())
    assert got == ["Grazie a tutti"]
    assert took < 5.0   # returns as soon as WhisperLive closes, not after the full wait
