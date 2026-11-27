"""Hideable of-ps server control panel for running console commands.

Shown by default when a display is available. Start with ``--no-panel`` /
``--headless`` to keep terminal-only. Closing or pressing Hide withdraws the
window (server keeps running); a small restore chip re-opens it.
"""
from __future__ import annotations

import logging
import queue
import threading
import tkinter as tk
from tkinter import ttk
from typing import Callable, Optional

logger = logging.getLogger(__name__)

_BG = "#1a1f24"
_FG = "#e8eef2"
_MUTED = "#9aa7b2"
_ACCENT = "#7fd4c5"
_INPUT_BG = "#232a31"
_BTN_BG = "#2c353e"

_HELP = (
    "give <me|all|id> <item|all> [num]\n"
    "find <name_or_id>\n"
    "search <name>\n"
    "mail <me|all|id> [item [num] ...] | <title> | <message>\n"
    "gift <id> <item> [num]      (player cmd; materials/gold)\n"
    "announce <message>          (aliases: banner, say)\n"
    "firework <id> [dur] [start]\n"
    "time <1-86400>\n"
    "tp <me|all|id> <scene> [channel]\n"
    "tpd <me|all|id> <dungeon>\n"
    "kick <me|all|id>\n"
    "ban <id> [duration] [reason...]\n"
    "unban <id>\n"
    "mute <id> [duration] [reason...]\n"
    "unmute <id>\n"
    "setrole <id> <mod|player>\n"
    "setmod <id>\n"
    "unsetmod <id>\n"
    "role [id]\n"
    "mods\n"
    "players\n"
    "repairminigame\n"
    "link\n"
    "save\n"
    "hide / hidepanel\n"
    "stop\n"
    "help\n"
    "\n"
    "mail all 108 100 | Maintenance Reward | Thanks for playing.\n"
    "announce Server maintenance in 10 minutes.\n"
    "ban 1000001 2h Griefing\n"
    "setrole 1000002 mod"
)

_instance_lock = threading.Lock()
_instance: Optional["ControlPanel"] = None


class ControlPanel:
    """Tk control panel living on its own thread."""

    def __init__(
        self,
        stop_event: threading.Event,
        run_command: Callable[[str], str],
    ) -> None:
        self._stop_event = stop_event
        self._run_command = run_command
        self._root: Optional[tk.Tk] = None
        self._chip: Optional[tk.Toplevel] = None
        self._output: Optional[tk.Text] = None
        self._entry: Optional[ttk.Entry] = None
        self._status: Optional[tk.Label] = None
        self._cmd_history: list[str] = []
        self._history_idx = 0
        self._ui_queue: queue.Queue = queue.Queue()
        self._busy = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._mainloop, name="control-panel", daemon=True
        )
        self._thread.start()

    def show(self) -> None:
        self._ui_queue.put(("show", None))

    def hide(self) -> None:
        self._ui_queue.put(("hide", None))

    def append(self, text: str) -> None:
        self._ui_queue.put(("append", text))

    def _mainloop(self) -> None:
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            logger.warning("Control panel unavailable (no display?): %s", exc)
            return

        self._root = root
        root.title("OverField Server Control")
        # Tall enough that the command row is never clipped on first open.
        root.minsize(640, 480)
        root.geometry("780x560")
        root.configure(bg=_BG)
        root.protocol("WM_DELETE_WINDOW", self._hide)

        self._style(root)
        self._build(root)
        self._build_chip(root)
        self._append_line("Control panel ready. Type a command and press Enter.")
        self._append_line(_HELP)
        self._poll_queue()
        self._tick_status()

        try:
            root.mainloop()
        finally:
            self._root = None
            self._chip = None

    def _style(self, root: tk.Tk) -> None:
        style = ttk.Style(root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background=_BG)
        style.configure("TLabel", background=_BG, foreground=_FG)
        style.configure("TButton", padding=6)
        style.configure(
            "Accent.TButton",
            background=_ACCENT,
            foreground="#102018",
            padding=6,
        )
        style.map("Accent.TButton", background=[("active", "#9ee4d8")])
        style.configure(
            "Cmd.TEntry",
            fieldbackground=_INPUT_BG,
            foreground=_FG,
            insertcolor=_FG,
        )

    def _build(self, root: tk.Tk) -> None:
        pad = {"padx": 12, "pady": 6}

        # Pack bottom chrome first so the command row always keeps its height
        # when the output area expands (otherwise Entry can be clipped off-screen).
        row = ttk.Frame(root)
        row.pack(side="bottom", fill="x", padx=12, pady=(4, 14))
        self._entry_var = tk.StringVar()
        self._entry = ttk.Entry(row, textvariable=self._entry_var, style="Cmd.TEntry")
        self._entry.pack(side="left", fill="x", expand=True, padx=(0, 8), ipady=4)
        self._entry.bind("<Return>", lambda _e: self._submit())
        self._entry.bind("<Up>", self._history_up)
        self._entry.bind("<Down>", self._history_down)
        ttk.Button(row, text="Run", style="Accent.TButton", command=self._submit).pack(
            side="right"
        )

        head = ttk.Frame(root)
        head.pack(side="top", fill="x", **pad)
        tk.Label(
            head,
            text="SERVER CONTROL",
            font=("DejaVu Sans", 18, "bold"),
            fg=_ACCENT,
            bg=_BG,
        ).pack(side="left")
        ttk.Button(head, text="Hide", command=self._hide).pack(side="right", padx=4)
        ttk.Button(head, text="Stop server", command=self._stop_server).pack(
            side="right", padx=4
        )

        self._status = tk.Label(
            root, text="Starting…", fg=_MUTED, bg=_BG, anchor="w"
        )
        self._status.pack(side="top", fill="x", padx=12, pady=(0, 4))

        out_frame = ttk.Frame(root)
        out_frame.pack(side="top", fill="both", expand=True, padx=12, pady=(0, 4))
        self._output = tk.Text(
            out_frame,
            wrap="word",
            height=16,
            bg=_INPUT_BG,
            fg=_FG,
            insertbackground=_FG,
            relief="flat",
            font=("DejaVu Sans Mono", 10),
            state="disabled",
        )
        scroll = ttk.Scrollbar(out_frame, orient="vertical", command=self._output.yview)
        self._output.configure(yscrollcommand=scroll.set)
        self._output.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        root.after(80, self._entry.focus_set)

    def _build_chip(self, root: tk.Tk) -> None:
        chip = tk.Toplevel(root)
        self._chip = chip
        chip.withdraw()
        chip.title("OF")
        chip.resizable(False, False)
        chip.configure(bg=_BTN_BG)
        chip.attributes("-topmost", True)
        chip.protocol("WM_DELETE_WINDOW", self._show)
        btn = tk.Button(
            chip,
            text="OF  Show panel",
            command=self._show,
            bg=_BTN_BG,
            fg=_ACCENT,
            activebackground=_INPUT_BG,
            activeforeground=_ACCENT,
            relief="flat",
            padx=12,
            pady=6,
            font=("DejaVu Sans", 10, "bold"),
        )
        btn.pack()
        # Park near bottom-right of the main panel's last geometry.
        chip.geometry("+80+80")

    def _poll_queue(self) -> None:
        root = self._root
        if root is None:
            return
        try:
            while True:
                action, payload = self._ui_queue.get_nowait()
                if action == "show":
                    self._show()
                elif action == "hide":
                    self._hide()
                elif action == "append":
                    self._append_line(str(payload))
                elif action == "status":
                    if self._status is not None:
                        self._status.configure(text=str(payload))
        except queue.Empty:
            pass
        if not self._stop_event.is_set():
            root.after(80, self._poll_queue)
        else:
            try:
                root.quit()
            except tk.TclError:
                pass

    def _tick_status(self) -> None:
        root = self._root
        if root is None or self._stop_event.is_set():
            return
        try:
            from server.scene_data import get_session

            online = get_session()
            names = []
            for s in online[:6]:
                names.append(
                    f"{getattr(s, 'player_name', '') or '?'}({getattr(s, 'player_id', '?')})"
                )
            extra = "" if len(online) <= 6 else f" +{len(online) - 6}"
            text = f"Online {len(online)}: {', '.join(names)}{extra}" if online else "Online 0"
        except Exception:
            text = "Online ?"
        if self._status is not None:
            self._status.configure(text=text)
        root.after(1500, self._tick_status)

    def _append_line(self, text: str) -> None:
        if self._output is None:
            return
        self._output.configure(state="normal")
        self._output.insert("end", text.rstrip() + "\n")
        self._output.see("end")
        self._output.configure(state="disabled")

    def _submit(self) -> None:
        if self._busy:
            return
        cmd = (self._entry_var.get() if self._entry_var else "").strip()
        if not cmd:
            return
        self._entry_var.set("")
        if self._cmd_history[-1:] != [cmd]:
            self._cmd_history.append(cmd)
        self._history_idx = len(self._cmd_history)
        self._append_line(f"> {cmd}")
        if cmd == "help":
            self._append_line(_HELP)
            return
        if cmd in ("hide", "hidepanel"):
            self._hide()
            return
        if cmd in ("stop", "exit", "quit"):
            self._stop_server()
            return

        self._busy = True

        def worker() -> None:
            try:
                result = self._run_command(cmd)
            except Exception as exc:
                logger.exception("control panel command failed: %s", cmd)
                result = f"Error: {exc}"
            self._ui_queue.put(("append", result or "(no output)"))
            self._busy = False

        threading.Thread(target=worker, name="panel-cmd", daemon=True).start()

    def _history_up(self, _event=None):
        if not self._cmd_history:
            return "break"
        self._history_idx = max(0, self._history_idx - 1)
        self._entry_var.set(self._cmd_history[self._history_idx])
        return "break"

    def _history_down(self, _event=None):
        if not self._cmd_history:
            return "break"
        self._history_idx = min(len(self._cmd_history), self._history_idx + 1)
        if self._history_idx >= len(self._cmd_history):
            self._entry_var.set("")
        else:
            self._entry_var.set(self._cmd_history[self._history_idx])
        return "break"

    def _show(self) -> None:
        root = self._root
        if root is None:
            return
        try:
            root.deiconify()
            root.lift()
            root.focus_force()
            if self._entry is not None:
                self._entry.focus_set()
            if self._chip is not None:
                self._chip.withdraw()
        except tk.TclError:
            pass

    def _hide(self) -> None:
        root = self._root
        if root is None:
            return
        try:
            # Place chip near where the panel was.
            try:
                geo = root.geometry()  # WxH+X+Y
                if "+" in geo:
                    xy = geo.split("+", 1)[1]
                    parts = xy.split("+")
                    if len(parts) == 2:
                        x, y = int(parts[0]), int(parts[1])
                        if self._chip is not None:
                            self._chip.geometry(f"+{x}+{y}")
            except Exception:
                pass
            root.withdraw()
            if self._chip is not None:
                self._chip.deiconify()
                self._chip.lift()
        except tk.TclError:
            pass

    def _stop_server(self) -> None:
        self._append_line("Stopping server…")
        self._stop_event.set()
        root = self._root
        if root is not None:
            root.after(200, root.quit)


def start_control_panel(
    stop_event: threading.Event,
    run_command: Callable[[str], str],
) -> Optional[ControlPanel]:
    """Start the panel once. Returns the instance or None if already running."""
    global _instance
    with _instance_lock:
        if _instance is not None:
            _instance.show()
            return _instance
        panel = ControlPanel(stop_event, run_command)
        _instance = panel
        panel.start()
        return panel


def get_panel() -> Optional[ControlPanel]:
    return _instance


def show_panel() -> bool:
    panel = _instance
    if panel is None:
        return False
    panel.show()
    return True


def hide_panel() -> bool:
    panel = _instance
    if panel is None:
        return False
    panel.hide()
    return True
