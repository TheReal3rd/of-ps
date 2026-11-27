#!/usr/bin/env python3
"""OverField private-server config manager GUI.

Manages gacha-ball banners, wishing trees, and related Config flags.
Every action is labeled Server / Client / Both so you know what must restart.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable, Optional

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

# Scope legend used across the UI
SCOPE_SERVER = "Server"
SCOPE_CLIENT = "Client"
SCOPE_BOTH = "Server + Client"
SCOPE_COLORS = {
    SCOPE_SERVER: "#e8a87c",
    SCOPE_CLIENT: "#7fb3d4",
    SCOPE_BOTH: "#7fd4c5",
}


def _ensure_res() -> None:
    from utils.res_loader import init, res

    if not res:
        init()


class ScopeBadge(ttk.Label):
    def __init__(self, master, scope: str, **kw):
        super().__init__(master, text=f" {scope} ", **kw)
        self.configure(foreground=SCOPE_COLORS.get(scope, "#ccc"))


class ConfigManagerApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("OverField Config Manager")
        self.minsize(860, 640)
        self.geometry("960x720")
        self.configure(bg="#1a1f24")
        self._busy = False
        self._bg_queue: list[tuple] = []

        self._style()
        self._build()
        self.after(80, self._focus)
        self.after(120, self._initial_load)

    def _style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        bg, fg = "#1a1f24", "#e8eef2"
        style.configure("TFrame", background=bg)
        style.configure("TLabelframe", background=bg, foreground=fg)
        style.configure("TLabelframe.Label", background=bg, foreground=fg)
        style.configure("TLabel", background=bg, foreground=fg)
        style.configure("TCheckbutton", background=bg, foreground=fg)
        style.configure("TNotebook", background=bg)
        style.configure("TNotebook.Tab", padding=(12, 6))
        style.configure("TButton", padding=6)
        style.configure(
            "Treeview",
            background="#232a31",
            fieldbackground="#232a31",
            foreground=fg,
            rowheight=24,
        )
        style.configure("Treeview.Heading", background="#2c353e", foreground=fg)

    def _focus(self) -> None:
        try:
            self.lift()
            self.attributes("-topmost", True)
            self.after(200, lambda: self.attributes("-topmost", False))
            self.focus_force()
        except tk.TclError:
            pass

    def _build(self) -> None:
        pad = {"padx": 14, "pady": 6}
        head = ttk.Frame(self)
        head.pack(fill="x", **pad)
        tk.Label(
            head,
            text="CONFIG MANAGER",
            font=("DejaVu Sans", 20, "bold"),
            fg="#7fd4c5",
            bg="#1a1f24",
        ).pack(anchor="w")
        tk.Label(
            head,
            text="Gacha balls · Wishing trees · Players · Server flags — each action shows where it applies",
            fg="#9aa7b2",
            bg="#1a1f24",
        ).pack(anchor="w")

        legend = ttk.Frame(self)
        legend.pack(fill="x", padx=14)
        tk.Label(legend, text="Scope:", fg="#9aa7b2", bg="#1a1f24").pack(side="left")
        for scope, tip in (
            (SCOPE_SERVER, "resources/data or config.py — restart of-ps"),
            (SCOPE_CLIENT, "YooAsset bundle — relaunch game client"),
            (SCOPE_BOTH, "do both steps"),
        ):
            ScopeBadge(legend, scope).pack(side="left", padx=(8, 2))
            tk.Label(legend, text=tip, fg="#6b7780", bg="#1a1f24").pack(side="left")

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=14, pady=8)

        self.tab_flags = ttk.Frame(self.nb)
        self.tab_gacha = ttk.Frame(self.nb)
        self.tab_wish = ttk.Frame(self.nb)
        self.tab_players = ttk.Frame(self.nb)
        self.nb.add(self.tab_flags, text="  Flags  ")
        self.nb.add(self.tab_gacha, text="  Gacha Balls  ")
        self.nb.add(self.tab_wish, text="  Wishing Tree  ")
        self.nb.add(self.tab_players, text="  Players  ")

        self._build_flags(self.tab_flags)
        self._build_gacha(self.tab_gacha)
        self._build_wish(self.tab_wish)
        self._build_players(self.tab_players)

        log_frame = ttk.LabelFrame(self, text="Log")
        log_frame.pack(fill="both", expand=False, padx=14, pady=(0, 12))
        self.log_text = tk.Text(
            log_frame,
            height=8,
            bg="#12161a",
            fg="#c5d0d8",
            insertbackground="#c5d0d8",
            relief="flat",
            wrap="word",
        )
        self.log_text.pack(fill="both", expand=True, padx=6, pady=6)
        self.log("Ready. Select a tab to manage banners or flags.")

    # ----- logging / busy -----
    def log(self, msg: str) -> None:
        self.log_text.insert("end", msg.rstrip() + "\n")
        self.log_text.see("end")

    def _run_bg(
        self,
        title: str,
        scope: str,
        fn: Callable[[], Any],
        *,
        refresh_players: bool = False,
    ) -> None:
        if self._busy:
            # Queue instead of blocking the user with a busy dialog.
            self._bg_queue.append((title, scope, fn, refresh_players))
            self.log(f"… queued [{scope}] {title}")
            return

        # Set/clear busy only on the UI thread so nested refreshes never race.
        self._busy = True
        self.log(f"→ [{scope}] {title}…")

        def work() -> None:
            try:
                result = fn()
                rows_payload = None
                if refresh_players:
                    if isinstance(result, dict) and "rows" in result:
                        rows_payload = result
                        result = f"{len(result.get('rows') or ())} players"
                    else:
                        rows_payload = self._players_snapshot()
            except Exception as e:
                self.after(0, lambda err=e: self._finish_bg_err(title, err))
                return
            self.after(
                0,
                lambda: self._finish_bg_ok(
                    title, scope, result, rows_payload=rows_payload
                ),
            )

        threading.Thread(target=work, daemon=True).start()

    def _pump_bg_queue(self) -> None:
        if self._busy or not self._bg_queue:
            return
        title, scope, fn, refresh_players = self._bg_queue.pop(0)
        self._run_bg(title, scope, fn, refresh_players=refresh_players)

    def _finish_bg_ok(
        self,
        title: str,
        scope: str,
        result: Any,
        *,
        rows_payload: Any = None,
    ) -> None:
        self._busy = False
        self._on_ok(title, scope, result)
        if rows_payload is not None:
            self._fill_players_tree(rows_payload)
        self._pump_bg_queue()

    def _finish_bg_err(self, title: str, err: Exception) -> None:
        self._busy = False
        self._on_err(title, err)
        self._pump_bg_queue()

    def _on_ok(self, title: str, scope: str, result: Any) -> None:
        detail = ""
        if isinstance(result, dict):
            detail = " " + json.dumps(result, ensure_ascii=False)
        elif result is not None:
            detail = f" {result}"
        self.log(f"✓ [{scope}] {title}.{detail}")
        tip = {
            SCOPE_SERVER: "Restart the private server to apply.",
            SCOPE_CLIENT: "Relaunch the game client to apply.",
            SCOPE_BOTH: "Restart of-ps and relaunch the client.",
        }.get(scope, "")
        if tip:
            self.log(f"  {tip}")
        if title == "Load resources":
            # Refresh tabs only after busy is cleared (no nested _run_bg).
            self._refresh_flags()
            self._refresh_gacha()
            self._refresh_wish()
            self._refresh_players()

    def _on_err(self, title: str, err: Exception) -> None:
        self.log(f"✗ {title}: {err}")
        messagebox.showerror(title, str(err))

    def _initial_load(self) -> None:
        self._run_bg("Load resources", SCOPE_SERVER, self._load_all)

    def _load_all(self) -> str:
        _ensure_res()
        return "tables ready"

    def _action_row(self, parent, label: str, scope: str, command) -> None:
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=2)
        ttk.Button(row, text=label, command=command).pack(side="left")
        ScopeBadge(row, scope).pack(side="left", padx=8)

    # ----- Flags -----
    def _build_flags(self, tab: ttk.Frame) -> None:
        ttk.Label(
            tab,
            text="These Config.py toggles affect the private server process only.",
        ).pack(anchor="w", padx=10, pady=(10, 4))
        self.flag_vars: dict[str, tk.Variable] = {}
        self.flag_frame = ttk.Frame(tab)
        self.flag_frame.pack(fill="x", padx=10, pady=6)
        btns = ttk.Frame(tab)
        btns.pack(fill="x", padx=10, pady=8)
        self._action_row(btns, "Reload flags", SCOPE_SERVER, self._refresh_flags)
        self._action_row(btns, "Save flags", SCOPE_SERVER, self._save_flags)

        note = ttk.LabelFrame(tab, text="Client sync reminder")
        note.pack(fill="x", padx=10, pady=12)
        tk.Label(
            note,
            text=(
                "Wishing Tree UI reads schedule windows from the client YooAsset bundle.\n"
                "After enabling BLESS_TREE_EVERGREEN_ALL, use Wishing Tree → Sync to client.\n"
                "Gacha-ball offers are driven by the server notice; Sync to client updates\n"
                "local ActivityTurntable preview/config tables to match."
            ),
            justify="left",
            fg="#9aa7b2",
            bg="#1a1f24",
        ).pack(anchor="w", padx=8, pady=8)

    def _refresh_flags(self) -> None:
        from utils import config_flags

        for child in self.flag_frame.winfo_children():
            child.destroy()
        flags = config_flags.read_flags()
        self.flag_vars.clear()
        for name, (scope, desc) in config_flags.MANAGED_FLAGS.items():
            row = ttk.Frame(self.flag_frame)
            row.pack(fill="x", pady=4)
            val = flags.get(name)
            if isinstance(val, bool):
                var: tk.Variable = tk.BooleanVar(value=bool(val))
                ttk.Checkbutton(row, text=name, variable=var).pack(side="left")
            else:
                var = tk.StringVar(value=str(val))
                ttk.Label(row, text=f"{name} =").pack(side="left")
                ttk.Entry(row, textvariable=var, width=12).pack(side="left", padx=4)
            ScopeBadge(row, scope).pack(side="left", padx=8)
            ttk.Label(row, text=desc, wraplength=520).pack(side="left", padx=4)
            self.flag_vars[name] = var
        self.log(f"Flags loaded: {flags}")

    def _save_flags(self) -> None:
        def work():
            from utils import config_flags

            current = config_flags.read_flags()
            changed = []
            for name, var in self.flag_vars.items():
                old = current.get(name)
                if isinstance(old, bool):
                    new = bool(var.get())
                elif isinstance(old, int):
                    new = int(str(var.get()).strip())
                else:
                    new = var.get()
                if new != old:
                    config_flags.write_flag(name, new)
                    changed.append(f"{name}={new}")
            return {"changed": changed or ["(no changes)"]}

        self._run_bg("Save flags", SCOPE_SERVER, work)

    # ----- Gacha balls -----
    def _build_gacha(self, tab: ttk.Frame) -> None:
        top = ttk.Frame(tab)
        top.pack(fill="x", padx=8, pady=8)
        self._action_row(top, "Refresh", SCOPE_SERVER, self._refresh_gacha)
        self._action_row(top, "Extract selected…", SCOPE_SERVER, self._gacha_extract)
        self._action_row(top, "Replace from JSON…", SCOPE_SERVER, self._gacha_replace)
        self._action_row(top, "Clone selected…", SCOPE_SERVER, self._gacha_clone)

        mid = ttk.Frame(tab)
        mid.pack(fill="x", padx=8, pady=4)
        self._action_row(
            mid, "Sync ActivityTurntable → client", SCOPE_CLIENT, self._gacha_sync_client
        )
        ttk.Label(
            mid,
            text="Server offers use TURNTABLE_EVERGREEN_ALL; client sync matches pool tables.",
        ).pack(side="left", padx=8)

        cols = ("tmpl", "activity", "title", "slots", "special", "stock")
        self.gacha_tree = ttk.Treeview(tab, columns=cols, show="headings", height=18)
        headings = {
            "tmpl": "Template",
            "activity": "Activity ID",
            "title": "Title",
            "slots": "Slots",
            "special": "Special",
            "stock": "Stock",
        }
        widths = {"tmpl": 80, "activity": 100, "title": 220, "slots": 60, "special": 70, "stock": 70}
        for c in cols:
            self.gacha_tree.heading(c, text=headings[c])
            self.gacha_tree.column(c, width=widths[c], anchor="center" if c != "title" else "w")
        scroll = ttk.Scrollbar(tab, orient="vertical", command=self.gacha_tree.yview)
        self.gacha_tree.configure(yscrollcommand=scroll.set)
        self.gacha_tree.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=8)
        scroll.pack(side="right", fill="y", padx=(0, 8), pady=8)

    def _refresh_gacha(self) -> None:
        def work():
            _ensure_res()
            from utils import gacha_ball

            rows = gacha_ball.summarize()

            def fill():
                self.gacha_tree.delete(*self.gacha_tree.get_children())
                for r in rows:
                    self.gacha_tree.insert(
                        "",
                        "end",
                        iid=str(r["template_id"]),
                        values=(
                            r["template_id"],
                            r["activity_id"],
                            r["title"],
                            r["slots"],
                            r["special"],
                            r["stock"],
                        ),
                    )

            self.after(0, fill)
            return f"{len(rows)} templates"

        self._run_bg("Refresh gacha balls", SCOPE_SERVER, work)

    def _selected_gacha_id(self) -> Optional[int]:
        sel = self.gacha_tree.selection()
        if not sel:
            messagebox.showinfo("Select", "Select a gacha-ball template first.")
            return None
        return int(sel[0])

    def _gacha_extract(self) -> None:
        tid = self._selected_gacha_id()
        if tid is None:
            return
        path = filedialog.asksaveasfilename(
            title="Extract gacha ball JSON",
            defaultextension=".json",
            initialfile=f"gacha_ball_{tid}.json",
            filetypes=[("JSON", "*.json")],
        )
        if not path:
            return

        def work():
            _ensure_res()
            from utils import gacha_ball

            payload = gacha_ball.extract_banner(tid)
            Path(path).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            return path

        self._run_bg(f"Extract gacha {tid}", SCOPE_SERVER, work)

    def _gacha_replace(self) -> None:
        path = filedialog.askopenfilename(
            title="Replace gacha ball from JSON",
            filetypes=[("JSON", "*.json")],
        )
        if not path:
            return
        tid = self._selected_gacha_id()
        if tid is None:
            return

        def work():
            from utils import gacha_ball

            banner = json.loads(Path(path).read_text(encoding="utf-8"))
            dest = gacha_ball.replace_banner(tid, banner)
            return {"template_id": dest}

        self._run_bg(f"Replace gacha {tid}", SCOPE_SERVER, work)
        self.after(500, self._refresh_gacha)

    def _gacha_clone(self) -> None:
        tid = self._selected_gacha_id()
        if tid is None:
            return
        dlg = _AskInt(self, "Clone gacha ball", f"New template id (clone of {tid}):")
        self.wait_window(dlg)
        if dlg.value is None:
            return
        new_id = dlg.value

        def work():
            _ensure_res()
            from utils import gacha_ball

            return {"template_id": gacha_ball.clone_banner(tid, new_id)}

        self._run_bg(f"Clone gacha {tid}→{new_id}", SCOPE_SERVER, work)
        self.after(500, self._refresh_gacha)

    def _gacha_sync_client(self) -> None:
        def work():
            from utils import gacha_ball

            return gacha_ball.sync_client_bundle()

        self._run_bg("Sync gacha balls to client", SCOPE_CLIENT, work)

    # ----- Wishing tree -----
    def _build_wish(self, tab: ttk.Frame) -> None:
        top = ttk.Frame(tab)
        top.pack(fill="x", padx=8, pady=8)
        self._action_row(top, "Refresh", SCOPE_SERVER, self._refresh_wish)
        self._action_row(top, "Extract selected…", SCOPE_SERVER, self._wish_extract)
        self._action_row(top, "Replace from JSON…", SCOPE_SERVER, self._wish_replace)
        self._action_row(top, "Clone selected…", SCOPE_SERVER, self._wish_clone)

        mid = ttk.Frame(tab)
        mid.pack(fill="x", padx=8, pady=4)
        self._action_row(
            mid, "Evergreen schedules (+orphans)", SCOPE_SERVER, self._wish_evergreen
        )
        self._action_row(
            mid, "Sync BlessingTree → client", SCOPE_CLIENT, self._wish_sync_client
        )
        self._action_row(
            mid,
            "Evergreen + sync (recommended)",
            SCOPE_BOTH,
            self._wish_evergreen_and_sync,
        )

        cols = ("id", "info", "nodes", "shop", "open", "close")
        self.wish_tree = ttk.Treeview(tab, columns=cols, show="headings", height=16)
        headings = {
            "id": "Tree ID",
            "info": "Info ID",
            "nodes": "Nodes",
            "shop": "Shop",
            "open": "Open",
            "close": "Close",
        }
        widths = {"id": 90, "info": 90, "nodes": 60, "shop": 70, "open": 150, "close": 150}
        for c in cols:
            self.wish_tree.heading(c, text=headings[c])
            self.wish_tree.column(c, width=widths[c], anchor="center")
        scroll = ttk.Scrollbar(tab, orient="vertical", command=self.wish_tree.yview)
        self.wish_tree.configure(yscrollcommand=scroll.set)
        self.wish_tree.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=8)
        scroll.pack(side="right", fill="y", padx=(0, 8), pady=8)

    def _refresh_wish(self) -> None:
        def work():
            _ensure_res()
            from utils import wishing_tree

            rows = wishing_tree.summarize()

            def fill():
                self.wish_tree.delete(*self.wish_tree.get_children())
                for r in rows:
                    self.wish_tree.insert(
                        "",
                        "end",
                        iid=str(r["tree_id"]),
                        values=(
                            r["tree_id"],
                            r["info_id"],
                            r["nodes"],
                            r["shop_i_d"],
                            r["opening_time"],
                            r["closing_time"],
                        ),
                    )

            self.after(0, fill)
            return f"{len(rows)} trees"

        self._run_bg("Refresh wishing trees", SCOPE_SERVER, work)

    def _selected_wish_id(self) -> Optional[int]:
        sel = self.wish_tree.selection()
        if not sel:
            messagebox.showinfo("Select", "Select a wishing tree first.")
            return None
        return int(sel[0])

    def _wish_extract(self) -> None:
        tid = self._selected_wish_id()
        if tid is None:
            return
        path = filedialog.asksaveasfilename(
            title="Extract wishing tree JSON",
            defaultextension=".json",
            initialfile=f"wish_tree_{tid}.json",
            filetypes=[("JSON", "*.json")],
        )
        if not path:
            return

        def work():
            from utils import wishing_tree

            payload = wishing_tree.extract_tree(tid)
            Path(path).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            return path

        self._run_bg(f"Extract wish tree {tid}", SCOPE_SERVER, work)

    def _wish_replace(self) -> None:
        path = filedialog.askopenfilename(
            title="Replace wishing tree from JSON",
            filetypes=[("JSON", "*.json")],
        )
        if not path:
            return
        tid = self._selected_wish_id()
        if tid is None:
            return

        def work():
            from utils import wishing_tree

            banner = json.loads(Path(path).read_text(encoding="utf-8"))
            return {"tree_id": wishing_tree.replace_tree(tid, banner)}

        self._run_bg(f"Replace wish tree {tid}", SCOPE_SERVER, work)
        self.after(500, self._refresh_wish)

    def _wish_clone(self) -> None:
        tid = self._selected_wish_id()
        if tid is None:
            return
        dlg = _AskInt(self, "Clone wishing tree", f"New tree id (clone of {tid}):")
        self.wait_window(dlg)
        if dlg.value is None:
            return

        def work():
            from utils import wishing_tree

            return {"tree_id": wishing_tree.clone_tree(tid, dlg.value)}

        self._run_bg(f"Clone wish {tid}→{dlg.value}", SCOPE_SERVER, work)
        self.after(500, self._refresh_wish)

    def _wish_evergreen(self) -> None:
        def work():
            from utils import wishing_tree

            created = wishing_tree.ensure_schedule_for_orphan_infos()
            n = wishing_tree.persist_evergreen()
            return {"evergreen_rows": n, "created_orphans": created}

        self._run_bg("Evergreen wishing trees", SCOPE_SERVER, work)
        self.after(500, self._refresh_wish)

    def _wish_sync_client(self) -> None:
        def work():
            from utils import wishing_tree

            return wishing_tree.sync_client_bundle(evergreen=True)

        self._run_bg("Sync wishing trees to client", SCOPE_CLIENT, work)

    def _wish_evergreen_and_sync(self) -> None:
        def work():
            from utils import wishing_tree

            created = wishing_tree.ensure_schedule_for_orphan_infos()
            n = wishing_tree.persist_evergreen()
            stats = wishing_tree.sync_client_bundle(evergreen=True)
            stats["evergreen_rows"] = n
            stats["created_orphans"] = created
            return stats

        self._run_bg("Evergreen + sync wishing trees", SCOPE_BOTH, work)
        self.after(800, self._refresh_wish)


    # ----- Players (player.db) -----
    def _build_players(self, tab: ttk.Frame) -> None:
        warn = ttk.LabelFrame(tab, text="Safety")
        warn.pack(fill="x", padx=8, pady=(8, 4))
        tk.Label(
            warn,
            text=(
                "Edits hit of-ps-main/player.db on disk. Stop the private server first "
                "(IN_MEMORY snapshots overwrite the file on exit). "
                "Use Backup DB before delete/reset. Delete wipes the login account too "
                "so the next sign-in is a true new account."
            ),
            justify="left",
            fg="#e8a87c",
            bg="#1a1f24",
            wraplength=880,
        ).pack(anchor="w", padx=8, pady=6)

        top = ttk.Frame(tab)
        top.pack(fill="x", padx=8, pady=4)
        self._action_row(top, "Refresh", SCOPE_SERVER, self._refresh_players)
        self._action_row(top, "Backup DB…", SCOPE_SERVER, self._players_backup)
        self._action_row(top, "View details", SCOPE_SERVER, self._players_view)
        self._action_row(top, "Export…", SCOPE_SERVER, self._players_export)

        mid = ttk.Frame(tab)
        mid.pack(fill="x", padx=8, pady=4)
        self._action_row(mid, "Reset progress…", SCOPE_SERVER, self._players_reset)
        self._action_row(mid, "Delete player…", SCOPE_SERVER, self._players_delete)
        self._action_row(mid, "Set level…", SCOPE_SERVER, self._players_set_level)
        self._action_row(mid, "Rename…", SCOPE_SERVER, self._players_rename)
        self._action_row(
            mid, "Remove game-hall unlock", SCOPE_SERVER, self._players_clear_hall
        )

        body = ttk.Frame(tab)
        body.pack(fill="both", expand=True, padx=8, pady=8)
        cols = (
            "pid",
            "name",
            "user",
            "lv",
            "wl",
            "unlocks",
            "quests",
            "chars",
            "items",
            "login",
        )
        self.players_tree = ttk.Treeview(body, columns=cols, show="headings", height=16)
        headings = {
            "pid": "Player ID",
            "name": "Name",
            "user": "Login",
            "lv": "Lv",
            "wl": "World",
            "unlocks": "Unlocks",
            "quests": "Quests",
            "chars": "Chars",
            "items": "Items",
            "login": "Last login",
        }
        widths = {
            "pid": 90,
            "name": 110,
            "user": 100,
            "lv": 50,
            "wl": 55,
            "unlocks": 70,
            "quests": 70,
            "chars": 55,
            "items": 60,
            "login": 140,
        }
        for c in cols:
            self.players_tree.heading(c, text=headings[c])
            self.players_tree.column(
                c,
                width=widths[c],
                anchor="center" if c not in ("name", "user", "login") else "w",
            )
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.players_tree.yview)
        self.players_tree.configure(yscrollcommand=scroll.set)
        self.players_tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.players_tree.bind("<Double-1>", lambda _e: self._players_view())

        self.players_detail = tk.Text(
            tab,
            height=10,
            bg="#12161a",
            fg="#c5d0d8",
            insertbackground="#c5d0d8",
            relief="flat",
            wrap="word",
        )
        self.players_detail.pack(fill="x", padx=8, pady=(0, 8))
        self.players_detail.insert("end", "Select a player and click View details.\n")
        self.players_detail.configure(state="disabled")

    def _selected_player_id(self) -> Optional[int]:
        sel = self.players_tree.selection()
        if not sel:
            messagebox.showinfo("Players", "Select a player row first.")
            return None
        try:
            return int(sel[0])
        except ValueError:
            messagebox.showerror("Players", f"Bad selection: {sel[0]!r}")
            return None

    def _warn_if_server_running(self) -> bool:
        from utils import player_db_admin as pda

        if not pda.server_may_be_running():
            return True
        return messagebox.askyesno(
            "Server may be running",
            "of-ps looks like it is still running (IN_MEMORY).\n"
            "Disk edits can be overwritten when the server saves/exits.\n\n"
            "Continue anyway?",
        )

    def _set_players_detail(self, text: str) -> None:
        self.players_detail.configure(state="normal")
        self.players_detail.delete("1.0", "end")
        self.players_detail.insert("end", text.rstrip() + "\n")
        self.players_detail.configure(state="disabled")

    def _players_snapshot(self) -> dict:
        from utils import player_db_admin as pda

        return {
            "rows": pda.list_players(),
            "running": pda.server_may_be_running(),
            "path": str(pda.db_path()),
        }

    def _fill_players_tree(self, payload: dict) -> None:
        rows = payload.get("rows") or []
        self.players_tree.delete(*self.players_tree.get_children())
        for r in rows:
            self.players_tree.insert(
                "",
                "end",
                iid=str(r["player_id"]),
                values=(
                    r["player_id"],
                    r["player_name"],
                    r["username"],
                    r["level"],
                    r["world_level"],
                    r["unlocks"],
                    r["quests"],
                    r["characters"],
                    r["items"],
                    r["last_login"],
                ),
            )
        tip = f"{len(rows)} players — {payload.get('path', '')}"
        if payload.get("running"):
            tip += "  ⚠ server appears running"
        self._set_players_detail(tip)

    def _refresh_players(self) -> None:
        self._run_bg(
            "Refresh players",
            SCOPE_SERVER,
            self._players_snapshot,
            refresh_players=True,
        )

    def _players_view(self) -> None:
        pid = self._selected_player_id()
        if pid is None:
            return

        def work():
            from utils import player_db_admin as pda

            d = pda.player_detail(pid)
            profile = d["profile"]
            lines = [
                f"Player {pid}  name={profile.get('player_name')!r}  "
                f"login={d.get('username')!r}",
                f"level={profile.get('level')} exp={profile.get('exp')} "
                f"world={profile.get('world_level')} online={profile.get('is_online')}",
                f"unlocks={d['unlock_count']}  team={d.get('team')}",
                f"quest status: {d.get('quest_status')}",
                "table counts: "
                + ", ".join(
                    f"{k}={v}"
                    for k, v in sorted(d.get("table_counts", {}).items())
                    if v
                ),
            ]
            chars = d.get("characters") or []
            if chars:
                sample = ", ".join(
                    f"{c['character_id']}@{c['level']}/{c['max_level']}"
                    for c in chars[:12]
                )
                lines.append(f"characters ({len(chars)} shown): {sample}")
            kv = d.get("kv_namespaces") or {}
            if kv:
                lines.append(
                    "kv: " + ", ".join(f"{k}={v}" for k, v in sorted(kv.items()))
                )
            if d.get("server_running"):
                lines.append("⚠ of-ps appears to be running — stop it before writes.")
            text = "\n".join(lines)
            self.after(0, lambda: self._set_players_detail(text))
            return f"detail {pid}"

        self._run_bg("View player", SCOPE_SERVER, work)

    def _players_backup(self) -> None:
        if not self._warn_if_server_running():
            return
        path = filedialog.asksaveasfilename(
            title="Backup player.db",
            defaultextension=".db",
            filetypes=[("SQLite", "*.db"), ("All", "*.*")],
            initialfile=f"player.backup_{time_stamp()}.db",
        )
        if not path:
            return

        def work():
            from utils import player_db_admin as pda

            return pda.backup_database(Path(path))

        self._run_bg("Backup player.db", SCOPE_SERVER, work)

    def _players_export(self) -> None:
        pid = self._selected_player_id()
        if pid is None:
            return
        path = filedialog.asksaveasfilename(
            title=f"Export player {pid}",
            defaultextension=".json",
            filetypes=[
                ("JSON summary", "*.json"),
                ("SQLite subset", "*.db"),
                ("All", "*.*"),
            ],
            initialfile=f"player_{pid}.json",
        )
        if not path:
            return

        def work():
            from utils import player_db_admin as pda

            return pda.export_player(pid, Path(path), include_blobs=False)

        self._run_bg(f"Export player {pid}", SCOPE_SERVER, work)

    def _players_reset(self) -> None:
        pid = self._selected_player_id()
        if pid is None:
            return
        if not self._warn_if_server_running():
            return
        if not messagebox.askyesno(
            "Reset player",
            f"Wipe ALL progress for player {pid} (tables + snapshots), "
            f"rotate the login token, and re-seed a fresh starter "
            f"(keeps the same user id / name).\n\n"
            f"For a brand-new account id, use Delete instead.\n"
            f"This cannot be undone without a backup.",
        ):
            return

        def work():
            from utils import player_db_admin as pda

            return pda.reset_player(pid, keep_name=True)

        self._run_bg(
            f"Reset player {pid}", SCOPE_SERVER, work, refresh_players=True
        )

    def _players_delete(self) -> None:
        pid = self._selected_player_id()
        if pid is None:
            return
        if not self._warn_if_server_running():
            return
        if not messagebox.askyesno(
            "Delete player",
            f"Permanently wipe player {pid}:\n"
            f"• all progress tables\n"
            f"• login account (users row)\n"
            f"• chat / photo-share / team snapshots\n\n"
            f"Next login with the same username creates a brand-new account.\n"
            f"This cannot be undone without a backup.",
        ):
            return

        def work():
            from utils import player_db_admin as pda

            return pda.delete_player(pid, delete_user=True)

        self._run_bg(
            f"Delete player {pid}", SCOPE_SERVER, work, refresh_players=True
        )

    def _players_set_level(self) -> None:
        pid = self._selected_player_id()
        if pid is None:
            return
        if not self._warn_if_server_running():
            return
        dlg = _AskLevel(self)
        self.wait_window(dlg)
        if dlg.level is None:
            return
        level, world, exp = dlg.level, dlg.world_level, dlg.exp

        def work():
            from utils import player_db_admin as pda

            return pda.set_player_level(pid, level, world_level=world, exp=exp)

        self._run_bg(
            f"Set level player {pid}", SCOPE_SERVER, work, refresh_players=True
        )

    def _players_rename(self) -> None:
        pid = self._selected_player_id()
        if pid is None:
            return
        if not self._warn_if_server_running():
            return
        dlg = _AskText(self, "Rename player", f"New name for {pid}:")
        self.wait_window(dlg)
        if dlg.value is None:
            return

        def work():
            from utils import player_db_admin as pda

            return pda.rename_player(pid, dlg.value)

        self._run_bg(
            f"Rename player {pid}", SCOPE_SERVER, work, refresh_players=True
        )

    def _players_clear_hall(self) -> None:
        pid = self._selected_player_id()
        if pid is None:
            return
        if not self._warn_if_server_running():
            return
        from config import Config

        hall = int(getattr(Config, "GAME_HALL_UNLOCK_FUNCTION_ID", 100000043) or 0)
        if not hall:
            messagebox.showinfo("Players", "GAME_HALL_UNLOCK_FUNCTION_ID is unset.")
            return

        def work():
            from utils import player_db_admin as pda

            return pda.clear_unlock_function(pid, hall)

        self._run_bg(
            f"Clear hall unlock {pid}", SCOPE_SERVER, work, refresh_players=True
        )


def time_stamp() -> str:
    from datetime import datetime

    return datetime.now().strftime("%Y%m%d_%H%M%S")


class _AskInt(tk.Toplevel):
    def __init__(self, master, title: str, prompt: str):
        super().__init__(master)
        self.title(title)
        self.value: Optional[int] = None
        self.configure(bg="#1a1f24")
        ttk.Label(self, text=prompt).pack(padx=12, pady=10)
        self.var = tk.StringVar()
        ent = ttk.Entry(self, textvariable=self.var, width=16)
        ent.pack(padx=12)
        ent.focus_set()
        row = ttk.Frame(self)
        row.pack(pady=10)
        ttk.Button(row, text="OK", command=self._ok).pack(side="left", padx=4)
        ttk.Button(row, text="Cancel", command=self.destroy).pack(side="left", padx=4)
        self.bind("<Return>", lambda e: self._ok())
        self.transient(master)
        self.grab_set()

    def _ok(self) -> None:
        try:
            self.value = int(self.var.get().strip())
        except ValueError:
            messagebox.showerror("Invalid", "Enter an integer id.")
            return
        self.destroy()


class _AskText(tk.Toplevel):
    def __init__(self, master, title: str, prompt: str):
        super().__init__(master)
        self.title(title)
        self.value: Optional[str] = None
        self.configure(bg="#1a1f24")
        ttk.Label(self, text=prompt).pack(padx=12, pady=10)
        self.var = tk.StringVar()
        ent = ttk.Entry(self, textvariable=self.var, width=28)
        ent.pack(padx=12)
        ent.focus_set()
        row = ttk.Frame(self)
        row.pack(pady=10)
        ttk.Button(row, text="OK", command=self._ok).pack(side="left", padx=4)
        ttk.Button(row, text="Cancel", command=self.destroy).pack(side="left", padx=4)
        self.bind("<Return>", lambda e: self._ok())
        self.transient(master)
        self.grab_set()

    def _ok(self) -> None:
        self.value = self.var.get().strip()
        self.destroy()


class _AskLevel(tk.Toplevel):
    def __init__(self, master):
        super().__init__(master)
        self.title("Set level")
        self.level: Optional[int] = None
        self.world_level: Optional[int] = None
        self.exp: int = 0
        self.configure(bg="#1a1f24")
        frm = ttk.Frame(self)
        frm.pack(padx=12, pady=10)
        self.lv = tk.StringVar(value="1")
        self.wl = tk.StringVar(value="1")
        self.ex = tk.StringVar(value="0")
        ttk.Label(frm, text="Level").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Entry(frm, textvariable=self.lv, width=10).grid(row=0, column=1, pady=4)
        ttk.Label(frm, text="World level").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Entry(frm, textvariable=self.wl, width=10).grid(row=1, column=1, pady=4)
        ttk.Label(frm, text="Exp").grid(row=2, column=0, sticky="w", pady=4)
        ttk.Entry(frm, textvariable=self.ex, width=10).grid(row=2, column=1, pady=4)
        row = ttk.Frame(self)
        row.pack(pady=10)
        ttk.Button(row, text="OK", command=self._ok).pack(side="left", padx=4)
        ttk.Button(row, text="Cancel", command=self.destroy).pack(side="left", padx=4)
        self.transient(master)
        self.grab_set()

    def _ok(self) -> None:
        try:
            self.level = int(self.lv.get().strip())
            self.world_level = int(self.wl.get().strip())
            self.exp = int(self.ex.get().strip() or "0")
        except ValueError:
            messagebox.showerror("Invalid", "Enter integer level / world / exp.")
            return
        self.destroy()


def main() -> None:
    app = ConfigManagerApp()
    app.mainloop()


if __name__ == "__main__":
    main()
