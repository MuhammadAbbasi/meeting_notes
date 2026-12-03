"""Always-on-top minimal control pill (tkinter), bottom-right above taskbar, opaque & rounded. Thread-safe `push`/`call`."""
from __future__ import annotations

import queue
import tkinter as tk
from typing import Callable

# Material 3 dark (Google) tones, matching the dashboard
BG, BORDER, FG, MUTED = "#1E1F20", "#3C4043", "#E3E3E3", "#C4C7C5"
BTN_BG, BTN_HOVER, BTN_FG = "#2B2D30", "#383B40", "#E3E3E3"
ACCENT_BG, ACCENT_FG = "#0842A0", "#D3E3FD"
END_BG, END_HOVER, END_FG = "#5C2B29", "#8C1D18", "#F9DEDC"
ERROR_BG = "#8C1D18"
CHROMA = "#010101"  # transparent key color on Windows for rounded corners


def _rounded_poly(canvas: tk.Canvas, x1: int, y1: int, x2: int, y2: int, r: int, **kw) -> int:
    pts = [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
    ]
    return canvas.create_polygon(pts, smooth=True, splinesteps=24, **kw)


class CaptionOverlay:
    def __init__(self, on_pause: Callable[[bool], None], on_hide: Callable[[], None] | None = None,
                 on_finalize: Callable[[], None] | None = None, on_mute_mic: Callable[[bool], None] | None = None,
                 lines: int = 3, alpha: float = 1.0) -> None:
        self.on_pause, self.on_mute_mic, self.on_hide, self.on_finalize = on_pause, on_mute_mic, on_hide, on_finalize
        self._q: queue.Queue = queue.Queue()
        self.visible = True
        self._positioned = False

        root = self.root = tk.Tk()
        root.overrideredirect(True)
        root.attributes("-topmost", True, "-alpha", alpha)
        root.configure(bg=CHROMA)
        try:
            root.attributes("-transparentcolor", CHROMA)
        except tk.TclError:
            root.configure(bg=BG)

        self.canvas = tk.Canvas(root, bg=CHROMA, bd=0, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self._bg_shape = None

        self.card = tk.Frame(self.canvas, bg=BG)
        self._card_win = self.canvas.create_window(10, 8, window=self.card, anchor="nw")

        top = tk.Frame(self.card, bg=BG)
        top.pack(fill="x", pady=(0, 6))
        self.dot = tk.Label(top, text="●", bg=BG, fg="#6DD58C", font=("Segoe UI", 9))
        self.dot.pack(side="left", padx=(0, 5))
        self.status = tk.Label(top, text="Connessione al server…", bg=BG, fg=MUTED, font=("Segoe UI", 9))
        self.status.pack(side="left")
        self.hide_btn = self._make_btn(top, "✕", self.hide, bg=BG, hover=BTN_BG, fg=MUTED, padx=6, pady=1)
        self.hide_btn.pack(side="right", padx=(10, 0))

        self.ctrl = tk.Frame(self.card, bg=BG)
        self.ctrl.pack(fill="x")
        self.mic_btn = self._make_btn(self.ctrl, "Silenzia mic", self._toggle_mic)
        self.mic_btn.pack(side="left", padx=(0, 6))
        self.pause_btn = self._make_btn(self.ctrl, "Pausa tutto", self._toggle_pause)
        self.pause_btn.pack(side="left", padx=(0, 6))
        self.end_btn = None
        if on_finalize:
            self.end_btn = self._make_btn(self.ctrl, "Termina", on_finalize, bg=END_BG, hover=END_HOVER, fg=END_FG)
            self.end_btn.pack(side="left")

        self._notes_url: str | None = None
        self.notes_btn = self._make_btn(self.ctrl, "Apri verbale", self._open_notes,
                                        bg=ACCENT_BG, hover="#0B57D0", fg=ACCENT_FG)

        for widget in (self.canvas, self.card, top, self.dot, self.status):
            widget.bind("<ButtonPress-1>", self._drag_start)
            widget.bind("<B1-Motion>", self._drag_move)

        self._paused = False
        self._mic_paused = False
        self._layout()
        root.after(100, self._drain)

    @staticmethod
    def _make_btn(parent: tk.Widget, text: str, cmd: Callable[[], None],
                  bg: str = BTN_BG, hover: str = BTN_HOVER, fg: str = BTN_FG,
                  padx: int = 11, pady: int = 4) -> tk.Button:
        btn = tk.Button(parent, text=text, command=cmd, bg=bg, fg=fg,
                        activebackground=hover, activeforeground=fg, bd=0, relief="flat",
                        cursor="hand2", padx=padx, pady=pady, font=("Segoe UI", 9, "bold"))
        btn._base_bg = bg  # type: ignore[attr-defined]
        btn._hover_bg = hover  # type: ignore[attr-defined]
        btn.bind("<Enter>", lambda _e: btn.configure(bg=btn._hover_bg))
        btn.bind("<Leave>", lambda _e: btn.configure(bg=btn._base_bg))
        return btn

    def _layout(self) -> None:
        self.root.update_idletasks()
        cw = max(240, self.card.winfo_reqwidth())
        ch = max(48, self.card.winfo_reqheight())
        w, h = cw + 20, ch + 16
        self.canvas.configure(width=w, height=h)
        if self._bg_shape is not None:
            self.canvas.delete(self._bg_shape)
        self._bg_shape = _rounded_poly(self.canvas, 1, 1, w - 2, h - 2, 16, fill=BG, outline=BORDER, width=1)
        self.canvas.tag_lower(self._bg_shape)
        if not self._positioned:
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            self.root.geometry(f"{w}x{h}+{sw - w - 16}+{sh - h - 58}")
            self._positioned = True
        else:
            x, y = self.root.winfo_x(), self.root.winfo_y()
            self.root.geometry(f"{w}x{h}+{x}+{y}")

    # --- public, thread-safe -------------------------------------------------
    def push(self, frame: dict) -> None:
        t = frame.get("type")
        if t in ("error", "finalized"):
            self._q.put(frame)

    def set_status(self, text: str) -> None:
        self._q.put({"type": "_status", "text": text})

    def call(self, fn: Callable[[], None]) -> None:
        """Run `fn` on the Tk thread (for tray callbacks)."""
        self._q.put({"type": "_call", "fn": fn})

    def run(self) -> None:
        self.root.mainloop()

    # --- Tk-thread only --------------------------------------------------------
    def show(self) -> None:
        self.root.deiconify()
        self.root.attributes("-topmost", True)
        self.visible = True

    def hide(self) -> None:
        self.root.withdraw()
        self.visible = False
        if self.on_hide:
            self.on_hide()

    def set_paused(self, paused: bool) -> None:
        self._paused = paused
        bg = ERROR_BG if paused else BTN_BG
        self.pause_btn._base_bg = bg  # type: ignore[attr-defined]
        self.pause_btn._hover_bg = "#A52721" if paused else BTN_HOVER  # type: ignore[attr-defined]
        self.pause_btn.configure(text="Riprendi tutto" if paused else "Pausa tutto", bg=bg,
                                 fg=END_FG if paused else BTN_FG)
        self._update_dot()
        self._layout()

    def set_mic_paused(self, paused: bool) -> None:
        self._mic_paused = paused
        bg = ERROR_BG if paused else BTN_BG
        self.mic_btn._base_bg = bg  # type: ignore[attr-defined]
        self.mic_btn._hover_bg = "#A52721" if paused else BTN_HOVER  # type: ignore[attr-defined]
        self.mic_btn.configure(text="Riattiva mic" if paused else "Silenzia mic", bg=bg,
                               fg=END_FG if paused else BTN_FG)
        self._update_dot()
        self._layout()

    def _update_dot(self) -> None:
        if self._paused or self._mic_paused:
            self.dot.configure(fg="#FFD666")
        else:
            self.dot.configure(fg="#6DD58C")

    def set_running(self, running: bool) -> None:
        def apply():
            if running:
                self.notes_btn.pack_forget()
                self.mic_btn.pack(side="left", padx=(0, 6))
                self.pause_btn.pack(side="left", padx=(0, 6))
                if self.end_btn is not None:
                    self.end_btn.pack(side="left")
                self.ctrl.pack(fill="x")
            else:
                self.mic_btn.pack_forget()
                self.pause_btn.pack_forget()
                if self.end_btn is not None:
                    self.end_btn.pack_forget()
                if not self.notes_btn.winfo_manager():
                    self.ctrl.pack_forget()
            self._layout()
        self.call(apply)

    def show_notes_link(self, url: str) -> None:
        self._notes_url = url
        def apply():
            self.ctrl.pack(fill="x")
            self.notes_btn.pack(side="left")
            self._layout()
        self.call(apply)

    def _open_notes(self) -> None:
        if self._notes_url:
            import webbrowser
            webbrowser.open(self._notes_url)

    def _toggle_pause(self) -> None:
        self.on_pause(not self._paused)

    def _toggle_mic(self) -> None:
        if self.on_mute_mic:
            self.on_mute_mic(not self._mic_paused)

    def _drag_start(self, e) -> None:
        self._dx, self._dy = e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y()

    def _drag_move(self, e) -> None:
        self.root.geometry(f"+{e.x_root - self._dx}+{e.y_root - self._dy}")

    def _drain(self) -> None:
        while True:
            try:
                f = self._q.get_nowait()
            except queue.Empty:
                break
            if f["type"] == "_status":
                self.status.configure(text=f["text"])
                if "Riconnessione" in f["text"] or "Errore" in f["text"]:
                    self.dot.configure(fg="#F2B8B5")
                elif "Fermo" in f["text"]:
                    self.dot.configure(fg=MUTED)
                else:
                    self._update_dot()
                self._layout()
            elif f["type"] == "_call":
                f["fn"]()
            elif f["type"] == "error":
                self.status.configure(text=f["message"])
                self.dot.configure(fg="#F2B8B5")
                self._layout()
            elif f["type"] == "finalized":
                self.status.configure(text="Verbale generato" if f["llm"] else "Solo trascrizione salvata: generatore non disponibile")
                self._layout()
        self.root.after(100, self._drain)
