"""Backup of each audio stream, one WAV per minute: written on this PC at once, then uploaded to the hub.

A dropped connection or a crash in a long meeting loses at most the minute in progress; minutes recorded
while the hub was unreachable wait in the folder and go up later (also after a restart of the agent).
"""
from __future__ import annotations

import threading
import time
import urllib.parse
import urllib.request
import wave
from pathlib import Path
from typing import Callable

import numpy as np

RATE = 16000


class MinuteBackup:
    def __init__(self, folder: Path, minute_s: float = 60.0, clock: Callable[[], float] = time.time) -> None:
        self.folder, self.minute_s, self.clock = Path(folder), minute_s, clock
        self._buf: list[np.ndarray] = []
        self._n = 0
        self._t0: float | None = None
        self._lock = threading.Lock()

    def add(self, pcm_f32: bytes) -> None:
        x = np.frombuffer(pcm_f32, np.float32)
        with self._lock:
            if self._t0 is None:
                self._t0 = self.clock() - len(x) / RATE
            self._buf.append(x)
            self._n += len(x)
            if self._n >= self.minute_s * RATE:
                self._cut(final=False)

    def flush(self) -> None:
        with self._lock:
            if self._n:
                self._cut(final=True)

    def _cut(self, final: bool) -> None:
        a = np.concatenate(self._buf)
        cut = len(a)
        if not final:  # quietest 0.1 s in the last 5 s of the minute, so a word is not split in two files
            win, lo = RATE // 10, max(0, len(a) - 5 * RATE)
            rms = [float(np.mean(a[i:i + win] ** 2)) for i in range(lo, len(a) - win + 1, win)]
            cut = lo + int(np.argmin(rms)) * win if rms else len(a)
        self.folder.mkdir(parents=True, exist_ok=True)
        name = f"{round(self._t0 * 1000)}"
        part = self.folder / f"{name}.part"
        with wave.open(str(part), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE)
            w.writeframes((np.clip(a[:cut], -1, 1) * 32767).astype("<i2").tobytes())
        part.replace(self.folder / f"{name}.wav")
        rest = a[cut:]
        self._buf, self._n = ([rest] if len(rest) else []), len(rest)
        self._t0 = self._t0 + cut / RATE if len(rest) else None


def _put(url: str, body: bytes) -> None:
    req = urllib.request.Request(url, data=body, method="PUT", headers={"Content-Type": "audio/wav"})
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()


class Uploader:
    """Sends <root>/<meeting>/<speaker>/<start ms>.wav to the hub, oldest first; deletes a file once stored."""

    def __init__(self, root: Path, base_url: Callable[[], str], put: Callable[[str, bytes], None] = _put,
                 every_s: float = 10.0) -> None:
        self.root, self.base_url, self.put, self.every_s = Path(root), base_url, put, every_s
        self._lock = threading.Lock()

    def pending(self) -> list[Path]:
        return sorted(self.root.glob("*/*/*.wav"), key=lambda p: (int(p.stem) if p.stem.isdigit() else 0, str(p)))

    def upload_pending(self) -> int:
        """One pass; stops at the first failure (hub down) so order is kept. Returns files sent."""
        sent = 0
        with self._lock:
            for f in self.pending():
                q = urllib.parse.quote
                url = (f"{self.base_url().rstrip('/')}/api/meetings/{q(f.parent.parent.name)}/audio/"
                       f"{q(f.parent.name)}/{f.stem}")
                try:
                    self.put(url, f.read_bytes())
                except Exception:
                    return sent
                f.unlink(missing_ok=True)
                sent += 1
        return sent

    def drain(self, timeout: float) -> bool:
        """Before writing the minutes: try to get every waiting minute onto the hub."""
        end = time.monotonic() + timeout
        while True:
            self.upload_pending()
            if not self.pending():
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(1.0)

    def run_forever(self) -> None:
        while True:
            self.upload_pending()
            time.sleep(self.every_s)
