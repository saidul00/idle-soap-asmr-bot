"""
Standalone Offline Desktop GUI for Idle Soap ASMR Auto-Player.
Works completely independently of Antigravity and Python installs once packaged.
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk
from typing import Any, Dict, Optional, Tuple

import soap_bot as bot


CONFIG_FILE = os.path.join(bot.APP_DIR, "gui_config.json")
MAX_LOG_LINES = 500


class _QueueStream:
    """Thread-safe stdout/stderr stream forwarding complete log lines to a Queue."""

    def __init__(self, msg_queue: "queue.Queue[Tuple[str, Any]]") -> None:
        self._queue = msg_queue
        self._buf = ""
        self._lock = threading.Lock()

    def write(self, data: str) -> int:
        if not data:
            return 0
        with self._lock:
            self._buf += data
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                if line.strip():
                    self._queue.put(("log", line))
        return len(data)

    def flush(self) -> None:
        with self._lock:
            if self._buf.strip():
                self._queue.put(("log", self._buf.rstrip()))
            self._buf = ""


class IdleSoapBotApp:
    """Tkinter desktop controller for soap_bot.run_bot."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Idle Soap ASMR Bot (Offline Standalone)")
        self.root.geometry("760x620")
        self.root.minsize(680, 540)
        self.root.configure(bg="#111827")

        self.ui_queue: "queue.Queue[tuple]" = queue.Queue()
        self.worker_thread: Optional[threading.Thread] = None
        self.stop_event: Optional[threading.Event] = None
        self.pause_event: Optional[threading.Event] = None

        self._init_vars()
        self._load_config()
        self._build_ui()
        self._refresh_devices(silent=True)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(120, self._poll_queue)

    def _init_vars(self) -> None:
        self.serial_var = tk.StringVar(value="")
        self.watch_boosts_var = tk.BooleanVar(value=True)
        self.cool_mode_var = tk.BooleanVar(value=True)
        self.mute_always_var = tk.BooleanVar(value=True)
        self.advance_soap_var = tk.BooleanVar(value=True)
        self.force_rewind_var = tk.BooleanVar(value=False)
        self.burst_var = tk.StringVar(value="160")
        self.max_temp_var = tk.StringVar(value="43.0")

        self.status_var = tk.StringVar(value="Stopped")
        self.cycle_var = tk.StringVar(value="Cycle: 0")
        self.soap_var = tk.StringVar(value="Soap: #1 (Done: 0)")
        self.temp_var = tk.StringVar(value="Battery: --.- C")
        self.adb_path_var = tk.StringVar(value=f"ADB: {bot.resolve_adb_path()}")

        st = bot.load_bot_state()
        self.soap_var.set(f"Soap: #{st.get('current_soap', 1)} (Done: {st.get('completed_soaps', 0)})")

    def _load_config(self) -> None:
        try:
            if os.path.exists(CONFIG_FILE):
                with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
                    cfg = json.load(fh)
                self.serial_var.set(str(cfg.get("serial", "")))
                self.watch_boosts_var.set(bool(cfg.get("watch_boosts", True)))
                self.cool_mode_var.set(bool(cfg.get("cool_mode", True)))
                self.mute_always_var.set(bool(cfg.get("mute_always", True)))
                self.advance_soap_var.set(bool(cfg.get("advance_soap", True)))
                self.force_rewind_var.set(bool(cfg.get("force_rewind", False)))
                self.burst_var.set(str(cfg.get("burst", "160")))
                self.max_temp_var.set(str(cfg.get("max_temp", "43.0")))
        except Exception:
            pass

    def _save_config(self) -> None:
        try:
            cfg = {
                "serial": self.serial_var.get().strip(),
                "watch_boosts": bool(self.watch_boosts_var.get()),
                "cool_mode": bool(self.cool_mode_var.get()),
                "mute_always": bool(self.mute_always_var.get()),
                "advance_soap": bool(self.advance_soap_var.get()),
                "force_rewind": bool(self.force_rewind_var.get()),
                "burst": self.burst_var.get().strip(),
                "max_temp": self.max_temp_var.get().strip(),
            }
            with open(CONFIG_FILE, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, indent=2)
        except Exception:
            pass

    def _build_ui(self) -> None:
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TFrame", background="#111827")
        style.configure("Card.TFrame", background="#1f2937")
        style.configure("TLabel", background="#111827", foreground="#f9fafb", font=("Segoe UI", 10))
        style.configure("Card.TLabel", background="#1f2937", foreground="#e5e7eb", font=("Segoe UI", 10))
        style.configure("Muted.TLabel", background="#1f2937", foreground="#9ca3af", font=("Segoe UI", 9))
        style.configure("Header.TLabel", background="#111827", foreground="#f9fafb", font=("Segoe UI", 14, "bold"))
        style.configure("TCheckbutton", background="#1f2937", foreground="#f3f4f6", font=("Segoe UI", 10))
        style.map("TCheckbutton", background=[("active", "#1f2937")])

        outer = ttk.Frame(self.root, padding=14)
        outer.pack(fill=tk.BOTH, expand=True)

        # Header + Status row
        hdr = ttk.Frame(outer)
        hdr.pack(fill=tk.X, pady=(0, 10))
        ttk.Label(hdr, text="Idle Soap ASMR Auto-Player", style="Header.TLabel").pack(side=tk.LEFT)
        self.status_badge = tk.Label(
            hdr,
            textvariable=self.status_var,
            bg="#374151",
            fg="#f9fafb",
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=3,
        )
        self.status_badge.pack(side=tk.RIGHT)

        # Metrics strip
        metrics = ttk.Frame(outer, style="Card.TFrame", padding=(12, 8))
        metrics.pack(fill=tk.X, pady=(0, 10))
        ttk.Label(metrics, textvariable=self.cycle_var, style="Card.TLabel").pack(side=tk.LEFT, padx=(0, 20))
        ttk.Label(metrics, textvariable=self.soap_var, style="Card.TLabel").pack(side=tk.LEFT, padx=(0, 20))
        ttk.Label(metrics, textvariable=self.temp_var, style="Card.TLabel").pack(side=tk.LEFT)

        # ADB Device Card
        dev_card = ttk.Frame(outer, style="Card.TFrame", padding=12)
        dev_card.pack(fill=tk.X, pady=(0, 10))

        dev_row = ttk.Frame(dev_card, style="Card.TFrame")
        dev_row.pack(fill=tk.X)
        ttk.Label(dev_row, text="Phone Serial / IP:Port:", style="Card.TLabel").pack(side=tk.LEFT, padx=(0, 8))
        self.device_combo = ttk.Combobox(dev_row, textvariable=self.serial_var, width=28)
        self.device_combo.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))

        tk.Button(
            dev_row,
            text="Refresh",
            command=lambda: self._refresh_devices(silent=False),
            bg="#374151",
            fg="#f9fafb",
            relief=tk.FLAT,
            padx=10,
            pady=4,
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(
            dev_row,
            text="Connect Wi-Fi",
            command=self._connect_wifi,
            bg="#2563eb",
            fg="#ffffff",
            relief=tk.FLAT,
            padx=10,
            pady=4,
            cursor="hand2",
        ).pack(side=tk.LEFT)

        ttk.Label(dev_card, textvariable=self.adb_path_var, style="Muted.TLabel").pack(anchor=tk.W, pady=(6, 0))

        # Options Card
        opt_card = ttk.Frame(outer, style="Card.TFrame", padding=12)
        opt_card.pack(fill=tk.X, pady=(0, 10))

        checks = ttk.Frame(opt_card, style="Card.TFrame")
        checks.pack(fill=tk.X)
        ttk.Checkbutton(checks, text="Watch Boost & Tier-3 Ads", variable=self.watch_boosts_var).grid(
            row=0, column=0, sticky=tk.W, padx=(0, 18), pady=2
        )
        ttk.Checkbutton(checks, text="Cool Mode (25 FPS / 0.4x)", variable=self.cool_mode_var).grid(
            row=0, column=1, sticky=tk.W, padx=(0, 18), pady=2
        )
        ttk.Checkbutton(checks, text="Mute Media Volume (0)", variable=self.mute_always_var).grid(
            row=0, column=2, sticky=tk.W, pady=2
        )
        ttk.Checkbutton(checks, text="Auto Next Soap (at 100%)", variable=self.advance_soap_var).grid(
            row=1, column=0, sticky=tk.W, padx=(0, 18), pady=2
        )
        ttk.Checkbutton(checks, text="Force Rewind to Soap #1", variable=self.force_rewind_var).grid(
            row=1, column=1, sticky=tk.W, padx=(0, 18), pady=2
        )

        nums = ttk.Frame(opt_card, style="Card.TFrame")
        nums.pack(fill=tk.X, pady=(8, 0))
        ttk.Label(nums, text="Burst Taps:", style="Card.TLabel").pack(side=tk.LEFT, padx=(0, 6))
        ttk.Entry(nums, textvariable=self.burst_var, width=8).pack(side=tk.LEFT, padx=(0, 20))
        ttk.Label(nums, text="Max Temp (C):", style="Card.TLabel").pack(side=tk.LEFT, padx=(0, 6))
        ttk.Entry(nums, textvariable=self.max_temp_var, width=8).pack(side=tk.LEFT)

        # Control Buttons
        btns = ttk.Frame(outer)
        btns.pack(fill=tk.X, pady=(0, 10))
        self.start_btn = tk.Button(
            btns,
            text="Start Bot",
            command=self._start_bot,
            bg="#10b981",
            fg="#03261b",
            font=("Segoe UI", 10, "bold"),
            relief=tk.FLAT,
            padx=16,
            pady=6,
            cursor="hand2",
        )
        self.start_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.pause_btn = tk.Button(
            btns,
            text="Pause",
            command=self._toggle_pause,
            bg="#f59e0b",
            fg="#1f1300",
            font=("Segoe UI", 10, "bold"),
            relief=tk.FLAT,
            padx=14,
            pady=6,
            state=tk.DISABLED,
            cursor="hand2",
        )
        self.pause_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.stop_btn = tk.Button(
            btns,
            text="Stop",
            command=self._stop_bot,
            bg="#ef4444",
            fg="#ffffff",
            font=("Segoe UI", 10, "bold"),
            relief=tk.FLAT,
            padx=14,
            pady=6,
            state=tk.DISABLED,
            cursor="hand2",
        )
        self.stop_btn.pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            btns,
            text="Reset Game FPS",
            command=self._reset_game_mode,
            bg="#374151",
            fg="#f9fafb",
            relief=tk.FLAT,
            padx=12,
            pady=6,
            cursor="hand2",
        ).pack(side=tk.LEFT)

        tk.Button(
            btns,
            text="Clear Log",
            command=self._clear_log,
            bg="#374151",
            fg="#f9fafb",
            relief=tk.FLAT,
            padx=12,
            pady=6,
            cursor="hand2",
        ).pack(side=tk.RIGHT)

        # Live Log Box
        self.log_box = scrolledtext.ScrolledText(
            outer,
            bg="#0b1220",
            fg="#d1d5db",
            insertbackground="#f9fafb",
            font=("Consolas", 9),
            relief=tk.FLAT,
            wrap=tk.WORD,
            state=tk.DISABLED,
        )
        self.log_box.pack(fill=tk.BOTH, expand=True)

    def _append_log(self, text: str) -> None:
        self.log_box.configure(state=tk.NORMAL)
        self.log_box.insert(tk.END, text + "\n")
        line_count = int(self.log_box.index("end-1c").split(".")[0])
        if line_count > MAX_LOG_LINES:
            self.log_box.delete("1.0", f"{line_count - MAX_LOG_LINES}.0")
        self.log_box.see(tk.END)
        self.log_box.configure(state=tk.DISABLED)

    def _clear_log(self) -> None:
        self.log_box.configure(state=tk.NORMAL)
        self.log_box.delete("1.0", tk.END)
        self.log_box.configure(state=tk.DISABLED)

    def _refresh_devices(self, silent: bool = False) -> None:
        devices = bot.list_adb_devices()
        online = [s for s, st in devices if st == "device"]
        self.device_combo["values"] = online
        if not self.serial_var.get().strip() and online:
            self.serial_var.set(online[0])
        if not silent:
            summary = ", ".join(f"{s} ({st})" for s, st in devices) if devices else "none"
            self._append_log(f"[ADB] Detected devices: {summary}")

    def _connect_wifi(self) -> None:
        target = self.serial_var.get().strip()
        if not target or ":" not in target:
            messagebox.showinfo("Connect Wi-Fi", "Enter IP:Port (e.g. 192.168.1.50:38645) in the Device box first.")
            return
        ok = bot.AdbClient(serial=target).reconnect()
        self._append_log(f"[ADB] Wi-Fi connect to {target}: {'OK' if ok else 'Failed'}")
        self._refresh_devices(silent=True)

    def _reset_game_mode(self) -> None:
        serial = self.serial_var.get().strip() or None
        bot.AdbClient(serial=serial).set_cool_game_mode(False)
        self._append_log("[COOL] Reset phone game mode (FPS/downscale) to default.")

    def _set_running_ui(self, running: bool) -> None:
        self.start_btn.configure(state=tk.DISABLED if running else tk.NORMAL)
        self.pause_btn.configure(state=tk.NORMAL if running else tk.DISABLED, text="Pause")
        self.stop_btn.configure(state=tk.NORMAL if running else tk.DISABLED)
        if not running:
            self.status_var.set("Stopped")
            self.status_badge.configure(bg="#374151", fg="#f9fafb")

    def _start_bot(self) -> None:
        if self.worker_thread is not None and self.worker_thread.is_alive():
            return
        try:
            burst = max(10, int(self.burst_var.get().strip()))
            max_temp = float(self.max_temp_var.get().strip())
        except ValueError:
            messagebox.showerror("Invalid Settings", "Burst Taps must be an integer and Max Temp must be a number.")
            return

        self._save_config()
        serial = self.serial_var.get().strip() or None
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self._set_running_ui(True)
        self.status_var.set("Starting...")
        self.status_badge.configure(bg="#065f46", fg="#ecfdf5")

        kwargs: Dict[str, Any] = {
            "burst_taps": burst,
            "max_temp_c": max_temp,
            "cool_mode": bool(self.cool_mode_var.get()),
            "watch_boosts": bool(self.watch_boosts_var.get()),
            "advance_soap": bool(self.advance_soap_var.get()),
            "rewind_prev": True if self.force_rewind_var.get() else None,
            "serial": serial,
            "mute_always": bool(self.mute_always_var.get()),
            "stop_event": self.stop_event,
            "pause_event": self.pause_event,
            "status_cb": lambda info: self.ui_queue.put(("status", info)),
        }

        def worker() -> None:
            stream = _QueueStream(self.ui_queue)
            old_out, old_err = sys.stdout, sys.stderr
            sys.stdout, sys.stderr = stream, stream
            try:
                bot.run_bot(**kwargs)
            except Exception as exc:
                self.ui_queue.put(("log", f"[ERROR] {exc}"))
            finally:
                stream.flush()
                sys.stdout, sys.stderr = old_out, old_err
                self.ui_queue.put(("done", None))

        self.worker_thread = threading.Thread(target=worker, daemon=True)
        self.worker_thread.start()

    def _toggle_pause(self) -> None:
        if self.pause_event is None:
            return
        if self.pause_event.is_set():
            self.pause_event.clear()
            self.pause_btn.configure(text="Pause")
        else:
            self.pause_event.set()
            self.pause_btn.configure(text="Resume")

    def _stop_bot(self) -> None:
        if self.stop_event is not None:
            self.stop_event.set()
        if self.pause_event is not None:
            self.pause_event.clear()
        self.status_var.set("Stopping...")
        self.stop_btn.configure(state=tk.DISABLED)
        self.pause_btn.configure(state=tk.DISABLED)

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "log":
                    self._append_log(str(payload))
                elif kind == "status":
                    info: Dict[str, Any] = payload
                    st = str(info.get("state", "running"))
                    self.cycle_var.set(f"Cycle: {info.get('cycle', 0)}")
                    self.soap_var.set(
                        f"Soap: #{info.get('current_soap', 1)} (Done: {info.get('completed_soaps', 0)})"
                    )
                    tc = info.get("temp_c")
                    self.temp_var.set(f"Battery: {tc:.1f} C" if tc is not None else "Battery: --.- C")
                    if st == "paused":
                        self.status_var.set("Paused")
                        self.status_badge.configure(bg="#92400e", fg="#fef3c7")
                    elif st == "cooling":
                        self.status_var.set("Cooling")
                        self.status_badge.configure(bg="#1e40af", fg="#dbeafe")
                    elif st == "stopped":
                        self.status_var.set("Stopped")
                        self.status_badge.configure(bg="#374151", fg="#f9fafb")
                    else:
                        self.status_var.set("Running")
                        self.status_badge.configure(bg="#065f46", fg="#ecfdf5")
                elif kind == "done":
                    self._set_running_ui(False)
                    self._append_log("[BOT] Stopped cleanly.")
        except queue.Empty:
            pass
        self.root.after(120, self._poll_queue)

    def _on_close(self) -> None:
        self._save_config()
        if self.worker_thread is not None and self.worker_thread.is_alive():
            if not messagebox.askyesno("Exit", "The bot is still running. Stop the bot and exit?"):
                return
            self._stop_bot()
            self.worker_thread.join(timeout=3.0)
        self.root.destroy()


def main() -> None:
    if "--cli" in sys.argv:
        sys.argv.remove("--cli")
        bot.main()
        return

    smoke_test = "--smoke-test" in sys.argv
    root = tk.Tk()
    if smoke_test:
        root.withdraw()
    app = IdleSoapBotApp(root)
    if smoke_test:
        root.update_idletasks()
        assert os.path.exists(bot.AUTOCLICKER_MASK_PATH), f"Missing mask: {bot.AUTOCLICKER_MASK_PATH}"
        assert os.path.exists(bot.resolve_adb_path()), f"Missing adb: {bot.resolve_adb_path()}"
        print(f"[SMOKE_OK] adb={bot.resolve_adb_path()} mask={bot.AUTOCLICKER_MASK_PATH}")
        root.destroy()
        return
    root.mainloop()


if __name__ == "__main__":
    main()
