"""Office Meeting Agent: mic (+ optional system audio) -> caption hub, live overlay, tray control.
Run: python client/office_agent.py   (or OfficeMeetingAgent.exe built by build_exe.bat)"""
from __future__ import annotations

import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

from audio_capture import LoopbackCapture, MicCapture
from backup import MinuteBackup, Uploader
from hub_link import HubLink, fetch_calendar, finalize, friendly_state, speaker_url
from overlay_ui import CaptionOverlay
from setup_dialog import ask_config, ask_end_meeting, ask_meeting, ask_start_scheduled
from tray import Tray
from updater import cleanup_old, update_if_newer

HERE = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))  # bundled resources when frozen
CONFIG = Path(sys.executable).parent / "config.json" if getattr(sys, "frozen", False) \
    else Path(__file__).with_name("config.json")
BACKUP = CONFIG.parent / "backup"  # <meeting>/<name>/<start ms>.wav until the hub has stored it
MEETING_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")  # CONTRACTS §1.1


def save_config(cfg: dict) -> None:
    CONFIG.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def load_config() -> dict:
    """config.json next to the exe; a pre-filled one from the hub (/download/config.json) has no user_name yet."""
    defaults = json.loads((HERE / "config.example.json").read_text(encoding="utf-8"))
    if CONFIG.exists():
        defaults.update(json.loads(CONFIG.read_text(encoding="utf-8")))
        if defaults.get("user_name") and defaults.get("user_email"):
            return defaults
    cfg = ask_config(defaults)
    if cfg is None:
        sys.exit(0)
    save_config(cfg)
    return cfg


class Agent:
    """Owns audio sources, hub links, overlay and tray; start/stop/pause state. Tray callbacks are marshalled to Tk."""

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.audio = MicCapture(device=None)
        self.loop_audio = LoopbackCapture() if cfg.get("capture_system_audio", True) else None
        self.overlay = CaptionOverlay(on_pause=self.set_paused, on_mute_mic=self.set_mic_paused,
                                      on_finalize=lambda: self.prompt_end_meeting("manual"),
                                      alpha=1.0)
        self.tray = Tray(self)
        self.link: HubLink | None = None
        self.loop_link: HubLink | None = None
        self.paused = False
        self.mic_paused = False
        self._meeting_meta: dict = {}
        self._last_activity = time.monotonic()
        self._had_others = False
        self._solo_since: float | None = None
        self._end_prompted = False
        self._seen_events: set[int] = set()
        self.uploader = Uploader(BACKUP, self._base_http)  # also sends minutes left over from a crash
        threading.Thread(target=self.uploader.run_forever, daemon=True).start()
        self.overlay.root.after(30000, self._watch_end)
        self.overlay.root.after(10000, self._watch_calendar)
        if getattr(sys, "frozen", False):  # only the installed exe updates itself, not a source checkout
            cleanup_old(Path(sys.executable))
            self.overlay.root.after(20000, self._check_update)

    @property
    def running(self) -> bool:
        return self.link is not None

    def _url(self, speaker: str) -> str:
        return speaker_url(self.cfg["server_ip"], self.cfg.get("hub_port", 8085), self.cfg["meeting_id"],
                           speaker, self.cfg.get("language", "auto"))

    def _on_state(self, state: str) -> None:
        self.overlay.set_status(friendly_state(state, self.cfg["meeting_id"], self.paused))
        self.tray.set_state("paused" if state == "connected" and self.paused else state)

    def _base_http(self) -> str:
        return f"http://{self.cfg['server_ip']}:{self.cfg.get('hub_port', 8085)}"

    def open_url(self, target: str) -> None:
        mid = self.cfg["meeting_id"]
        path = f"/captions/{mid}" if target == "captions" else "/dashboard"
        webbrowser.open(self._base_http() + path)

    def _refresh_calendar_meta(self) -> None:
        def work():
            for m in fetch_calendar(self.cfg["server_ip"], self.cfg.get("hub_port", 8085)):
                if m.get("meeting_id") == self.cfg["meeting_id"]:
                    self._meeting_meta = m
                    return
        threading.Thread(target=work, daemon=True).start()

    def _on_hub_message(self, frame: dict) -> None:
        self.overlay.push(frame)
        t = frame.get("type")
        if t == "caption":
            self._last_activity = time.monotonic()
        elif t == "roster":
            others = [s for s in frame.get("speakers", []) if s not in {self.cfg["user_name"], "Remote-Call"}]
            if others:
                self._had_others, self._solo_since = True, None
            elif self._had_others and self._solo_since is None:
                self._solo_since = time.monotonic()

    def _watch_end(self) -> None:
        if self.running and not self.paused and not self._end_prompted:
            now = time.monotonic()
            reason = None
            if self._solo_since is not None and now - self._solo_since >= 60:
                reason = "empty"
            elif now - self._last_activity >= 600:
                reason = "idle"
            elif self._meeting_meta.get("stop"):
                try:
                    stop_dt = datetime.strptime(self._meeting_meta["stop"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                    if datetime.now(timezone.utc).timestamp() - stop_dt.timestamp() >= 120:
                        reason = "scheduled"
                except ValueError:
                    pass
            if reason:
                self._end_prompted = True
                self.prompt_end_meeting(reason)
        self.overlay.root.after(30000, self._watch_end)

    def start(self) -> None:
        if self.running:
            return
        self._last_activity = time.monotonic()
        self._had_others, self._solo_since, self._end_prompted = False, None, False
        self._meeting_meta = {}
        self._refresh_calendar_meta()
        self.overlay.set_running(True)
        self.overlay.call(self.overlay.show)
        self.audio.start()
        mid = self.cfg["meeting_id"]
        self.link = HubLink(self._url(self.cfg["user_name"]), self.audio, self._on_hub_message, self._on_state,
                            backup=MinuteBackup(BACKUP / mid / self.cfg["user_name"]))
        threading.Thread(target=self.link.run, daemon=True).start()
        if self.loop_audio is not None and self.loop_audio.start():
            self.loop_link = HubLink(self._url("Remote-Call"), self.loop_audio, lambda m: None,
                                     backup=MinuteBackup(BACKUP / mid / "Remote-Call"))
            threading.Thread(target=self.loop_link.run, daemon=True).start()

    def stop(self) -> None:
        if not self.running:
            return
        for link in (self.link, self.loop_link):
            if link is not None:
                link.stop()
        self.link = self.loop_link = None
        self.audio.stop()
        if self.loop_audio is not None:
            self.loop_audio.stop()
        self.overlay.set_running(False)
        self._on_state("stopped")

    def toggle_running(self) -> None:
        self.stop() if self.running else self.start()

    def set_paused(self, paused: bool) -> None:
        """Pause or resume the entire meeting (both local microphone and remote call audio)."""
        self.paused = paused
        self.mic_paused = paused
        self.audio.muted = paused
        if self.loop_audio is not None:
            self.loop_audio.muted = paused
        self.overlay.call(lambda: (self.overlay.set_paused(paused), self.overlay.set_mic_paused(paused)))
        if self.running:
            self._on_state("connected")
            self.tray.set_state("paused" if paused else "connected")

    def set_mic_paused(self, paused: bool) -> None:
        """Mute or unmute only the local microphone while still captioning remote call participants."""
        self.mic_paused = paused
        self.audio.muted = paused
        self.overlay.call(lambda: self.overlay.set_mic_paused(paused))
        if self.running:
            self.tray.set_state("paused" if (self.paused or self.mic_paused) else "connected")

    def finalize(self, quit_after: bool = False) -> None:
        """Stop streaming, generate draft notes, and open the dashboard so the user can review/edit captions."""
        mid = self.cfg["meeting_id"]
        lang = self.cfg.get("language", "it")
        meta = dict(self._meeting_meta)
        self.stop()

        def work():
            self.overlay.set_status("Invio della registrazione al server…")
            self.uploader.drain(timeout=60)  # the minutes are written from the full recording
            self.overlay.set_status("Generazione bozza verbale in corso…")
            r = finalize(self.cfg["server_ip"], self.cfg.get("hub_port", 8085), mid,
                         project_id=meta.get("project_id"), attendees=meta.get("attendees"),
                         language=lang, publish=False)
            if "error" in r:
                self.overlay.set_status(f"Errore generazione verbale: {r['error']}")
            else:
                try:
                    notes_dir = Path(self.cfg.get("notes_dir", "C:/a176lab_meetings"))
                    notes_dir.mkdir(parents=True, exist_ok=True)
                    (notes_dir / f"{mid}.minutes.md").write_text(r["markdown"], encoding="utf-8")
                except OSError:
                    pass
                self.overlay.set_status("Bozza pronta: apertura dashboard per revisione…")
                url = f"{self._base_http()}/dashboard#meeting/{mid}"
                self.overlay.show_notes_link(url)
                webbrowser.open(url)
            if quit_after:
                self.quit()
        threading.Thread(target=work, daemon=True).start()

    def prompt_end_meeting(self, reason: str = "manual", quit_after: bool = False) -> None:
        def on_tk():
            choice = ask_end_meeting(self.overlay.root, self.cfg["meeting_id"], reason)
            if choice == "finalize":
                self.finalize(quit_after=quit_after)
            elif choice == "stop":
                self.stop()
                if quit_after:
                    self.quit()
        self.overlay.call(on_tk)

    def prompt_quit(self) -> None:
        if self.running:
            self.prompt_end_meeting("manual", quit_after=True)
        else:
            self.quit()

    def change_meeting(self) -> None:
        def fetch_and_ask():
            meetings = fetch_calendar(self.cfg["server_ip"], self.cfg.get("hub_port", 8085))

            def on_tk():
                picked = ask_meeting(self.overlay.root, self.cfg["meeting_id"], meetings,
                                     current_lang=self.cfg.get("language", "it"), allow_same=not self.running)
                if picked and MEETING_ID_RE.fullmatch(picked[0]):
                    new, lang = picked
                    if self.running:
                        choice = ask_end_meeting(self.overlay.root, self.cfg["meeting_id"], "manual")
                        if choice == "cancel":
                            return
                        if choice == "finalize":
                            self.finalize()
                        else:
                            self.stop()
                    self.cfg["meeting_id"] = new
                    self.cfg["language"] = lang
                    save_config(self.cfg)
                    self.start()
            self.overlay.call(on_tk)
        threading.Thread(target=fetch_and_ask, daemon=True).start()

    def _watch_calendar(self) -> None:
        if not self.running:
            def check():
                now = datetime.now(timezone.utc).timestamp()
                me = self.cfg.get("user_name", "").strip().lower()
                for m in fetch_calendar(self.cfg["server_ip"], self.cfg.get("hub_port", 8085)):
                    eid = m.get("event_id")
                    if not eid or eid in self._seen_events or not (m.get("start") and m.get("stop")):
                        continue
                    try:
                        t0 = datetime.strptime(m["start"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
                        t1 = datetime.strptime(m["stop"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
                    except ValueError:
                        continue
                    atts = [a.strip().lower() for a in (m.get("attendees") or [])]
                    if t0 - 120 <= now <= t1 and (not atts or me in atts):
                        self._seen_events.add(eid)

                        title = m.get("title") or m["meeting_id"]
                        when = (f"{datetime.fromtimestamp(t0).strftime('%H:%M')}–"
                                f"{datetime.fromtimestamp(t1).strftime('%H:%M')}")
                        self.tray.notify(f"Sta iniziando «{title}» ({when}). Scegli se avviare i sottotitoli.")

                        def ask(title=title, when=when, people=len(atts)):
                            if not self.running and ask_start_scheduled(self.overlay.root, title, when, people):
                                self.cfg["meeting_id"] = m["meeting_id"]
                                save_config(self.cfg)
                                self.start()
                        self.overlay.call(ask)
                        break
            threading.Thread(target=check, daemon=True).start()
        self.overlay.root.after(60000, self._watch_calendar)

    UPDATE_EVERY_MS = 6 * 3600 * 1000

    def _check_update(self) -> None:
        """Between meetings, swap in the hub's newer build and restart; never interrupts a running meeting."""
        if not self.running:
            def work():
                exe = Path(sys.executable)
                if update_if_newer(self._base_http(), exe):
                    self.tray.notify("Meeting Captions è stato aggiornato e si sta riavviando.")
                    self.overlay.call(lambda: self._restart(exe))
            threading.Thread(target=work, daemon=True).start()
        self.overlay.root.after(self.UPDATE_EVERY_MS, self._check_update)

    def _restart(self, exe: Path) -> None:
        if self.running:  # a meeting started while downloading: the new build takes over next launch
            return
        global _lock_sock
        if _lock_sock is not None:  # free the single-instance port so the new build can take it
            _lock_sock.close()
            _lock_sock = None
        # a fresh PyInstaller environment, or the new exe would reuse this process's unpacked files
        subprocess.Popen([str(exe)], env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}, close_fds=True)
        self.quit()

    def toggle_overlay(self) -> None:
        self.overlay.call(self.overlay.hide if self.overlay.visible else self.overlay.show)

    def quit(self) -> None:
        self.stop()
        self.tray.stop()
        self.overlay.call(self.overlay.root.destroy)

    def run(self) -> None:
        self.overlay.root.withdraw()
        self.overlay.visible = False
        self.overlay.set_running(False)
        self.tray.set_state("stopped")
        threading.Thread(target=self.tray.start, daemon=True).start()  # pystray setup takes ~4 s on Windows
        try:
            self.overlay.run()
        finally:
            self.stop()
            self.tray.stop()


_lock_sock: socket.socket | None = None  # held for the process lifetime; released only to restart


def _acquire_single_instance() -> socket.socket | None:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 48085))
        s.listen(1)
        return s
    except OSError:
        s.close()
        return None


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    _lock_sock = _acquire_single_instance()
    if _lock_sock is None:
        logging.info("OfficeMeetingAgent is already running.")
        sys.exit(0)
    Agent(load_config()).run()
