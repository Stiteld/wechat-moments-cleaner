#!/usr/bin/env python3
"""Simple Tkinter front-end for the standalone WeChat Moments cleaner."""
from __future__ import annotations

import argparse
import ctypes
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

import standalone


class HotkeyWatcher(threading.Thread):
    """Global hotkeys that work while another window is foreground.

    Uses GetAsyncKeyState (no window focus / message pump required), so the
    keys work even though the automation keeps moving the mouse over WeChat.
    """

    VK_ESCAPE = 0x1B
    VK_F9 = 0x78

    def __init__(self, event_queue: queue.Queue):
        super().__init__(daemon=True, name="moments-hotkeys")
        self.event_queue = event_queue
        self._stop = threading.Event()
        self._user32 = ctypes.windll.user32

    def stop(self):
        self._stop.set()

    def _down(self, vk: int) -> bool:
        return bool(self._user32.GetAsyncKeyState(vk) & 0x8000)

    def run(self):
        prev_f9 = prev_esc = False
        while not self._stop.wait(0.04):
            try:
                f9 = self._down(self.VK_F9)
                esc = self._down(self.VK_ESCAPE)
            except Exception:
                return
            if f9 and not prev_f9:
                self.event_queue.put(("hotkey", "F9"))
            if esc and not prev_esc:
                self.event_queue.put(("hotkey", "Esc"))
            prev_f9, prev_esc = f9, esc


class CleanerApp:
    BG = "#f5f6f7"
    GREEN = "#07c160"
    GREEN_DARK = "#06ad56"
    TEXT = "#1f2329"
    MUTED = "#646a73"
    DANGER = "#d93025"

    def __init__(self, root: tk.Tk, auto_start: bool = False, auto_max: str = "5"):
        self.root = root
        self.queue: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.cleaner: standalone.StandaloneMomentsCleaner | None = None
        self.running = False
        self._last_stats = (0, 0)

        root.title("微信朋友圈清理助手")
        root.geometry("700x690")
        root.minsize(640, 600)
        root.configure(bg=self.BG)
        try:
            root.iconname("微信朋友圈清理助手")
        except Exception:
            pass

        self._build_ui(auto_max)
        self.hotkeys = HotkeyWatcher(self.queue)
        self.hotkeys.start()
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.after(100, self._poll_queue)
        if auto_start:
            root.after(500, self._start_clicked)

    # ------------------------------------------------------------------ UI
    def _build_ui(self, auto_max: str):
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except Exception:
            pass
        style.configure("TFrame", background=self.BG)
        style.configure("TLabel", background=self.BG, foreground=self.TEXT,
                        font=("Microsoft YaHei UI", 10))
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 18, "bold"))
        style.configure("Sub.TLabel", foreground=self.MUTED)
        style.configure("Hint.TLabel", foreground=self.MUTED, font=("Microsoft YaHei UI", 9))
        style.configure("Danger.TLabel", foreground=self.DANGER, font=("Microsoft YaHei UI", 9))
        style.configure("Stat.TLabel", font=("Microsoft YaHei UI", 11, "bold"))
        style.configure("TCheckbutton", background=self.BG, font=("Microsoft YaHei UI", 10))
        style.configure("TSpinbox", font=("Microsoft YaHei UI", 11))
        style.configure("Accent.TButton", font=("Microsoft YaHei UI", 10, "bold"))

        outer = ttk.Frame(self.root, padding=(22, 16, 22, 14))
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text="微信朋友圈清理助手", style="Title.TLabel").pack(anchor="w")
        ttk.Label(outer, text="只清理我自己发布的朋友圈，不会操作好友动态", style="Sub.TLabel").pack(anchor="w", pady=(2, 12))

        # --- count -------------------------------------------------------
        box = ttk.Frame(outer)
        box.pack(fill="x")
        ttk.Label(box, text="要删除几条：").pack(side="left")
        self.count_var = tk.StringVar(value=auto_max)
        self.count_spin = ttk.Spinbox(box, from_=1, to=999, width=6, textvariable=self.count_var,
                                      font=("Microsoft YaHei UI", 12), justify="center")
        self.count_spin.pack(side="left", padx=(2, 6))
        ttk.Label(box, text="条").pack(side="left")
        self.all_var = tk.BooleanVar(value=False)
        self.all_check = ttk.Checkbutton(box, text="删到相册为空（不限条数）", variable=self.all_var,
                                         command=self._toggle_all)
        self.all_check.pack(side="left", padx=(20, 0))
        ttk.Label(outer, text="说明：不可见 / 空白或加载失败的内容也算 1 条；同样会计入上面的数量。",
                  style="Hint.TLabel").pack(anchor="w", pady=(4, 2))
        ttk.Label(outer, text="⚠ 删除不可恢复。请确认当前打开的是自己的“我的朋友圈 / 相册”。",
                  style="Danger.TLabel").pack(anchor="w", pady=(0, 10))
        key_style = "Hotkey.TLabel"
        style.configure(key_style, foreground="#0b5cab", font=("Microsoft YaHei UI", 10, "bold"))
        self.hotkey_lbl = ttk.Label(
            outer, text="⌨ 紧急停止：随时按 F9 或 Esc（全局快捷键，无需鼠标、无需切换窗口）",
            style=key_style)
        self.hotkey_lbl.pack(anchor="w", pady=(0, 10))

        # --- controls ----------------------------------------------------
        ctrl = ttk.Frame(outer)
        ctrl.pack(fill="x")
        self.start_btn = tk.Button(ctrl, text="开始删除", command=self._start_clicked,
                                   bg=self.GREEN, fg="white", activebackground=self.GREEN_DARK,
                                   activeforeground="white", relief="flat", bd=0,
                                   font=("Microsoft YaHei UI", 11, "bold"), padx=20, pady=6,
                                   cursor="hand2")
        self.start_btn.pack(side="left")
        self.stop_btn = tk.Button(ctrl, text="停止", command=self._stop_clicked,
                                  bg="#e4e6eb", fg=self.TEXT, activebackground="#d8dbe0",
                                  relief="flat", bd=0, font=("Microsoft YaHei UI", 10),
                                  padx=18, pady=6, cursor="hand2", state="disabled")
        self.stop_btn.pack(side="left", padx=(10, 0))
        self.status_lbl = ttk.Label(ctrl, text="● 等待开始", foreground=self.MUTED)
        self.status_lbl.pack(side="left", padx=(16, 0))

        stats_bar = ttk.Frame(outer)
        stats_bar.pack(fill="x", pady=(10, 6))
        self.stats_lbl = ttk.Label(stats_bar, text="已处理 0 条   ·   已删除 0   ·   不可见 0", style="Stat.TLabel")
        self.stats_lbl.pack(side="left")

        # --- log ---------------------------------------------------------
        log_frame = ttk.Frame(outer)
        log_frame.pack(fill="both", expand=True)
        self.log_text = tk.Text(log_frame, height=16, wrap="word", bg="#ffffff", fg=self.TEXT,
                                insertbackground=self.TEXT, relief="solid", bd=1,
                                font=("Microsoft YaHei UI", 9), padx=8, pady=6, state="disabled")
        scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        ttk.Label(outer, text="开始后请把“我的朋友圈 / 相册”窗口点到前台并保持不动；运行中鼠标会被自动控制。",
                  style="Hint.TLabel").pack(anchor="w", pady=(6, 0))
        self._append_log("就绪。设置要删除的条数后点击“开始删除”。\n"
                         "也可勾选“删到相册为空”无限清理；勾选后数量框会自动失效。\n"
                         "运行中紧急停止：按 F9 或 Esc（全局快捷键，无需鼠标）。\n")

    def _toggle_all(self):
        self.count_spin.configure(state="disabled" if self.all_var.get() else "normal")

    def _append_log(self, msg: str):
        if not msg:
            return
        self.log_text.configure(state="normal")
        self.log_text.insert("end", msg.rstrip() + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    # -------------------------------------------------------------- actions
    def _start_clicked(self):
        if self.running:
            return
        if self.all_var.get():
            max_count = 0
            target_text = "相册中全部剩余内容"
        else:
            raw = self.count_var.get().strip()
            try:
                max_count = int(raw)
                if max_count < 1:
                    raise ValueError
            except ValueError:
                messagebox.showwarning("数量无效", "请输入大于 0 的整数，或勾选“删到相册为空”。")
                return
            target_text = f"{max_count} 条（不可见内容也算 1 条）"

        # auto_start is used only for automated smoke tests
        if not getattr(self, "_auto_mode", False):
            ok = messagebox.askyesno(
                "确认开始",
                f"将开始清理你自己发布的朋友圈，本次目标：{target_text}。\n\n"
                "删除后无法恢复。开始后请把“我的朋友圈 / 相册”窗口置于前台。\n"
                "运行中鼠标会被程序控制；随时按 F9 或 Esc 可立即停止（无需鼠标）。\n\n"
                "确定开始吗？")
            if not ok:
                return

        self.stop_event.clear()
        self.running = True
        self._last_stats = (0, 0)
        self._update_stats(0, 0)
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal", bg="#fde7e9", fg="#d93025")
        self.all_check.configure(state="disabled")
        self.count_spin.configure(state="disabled")
        self.status_lbl.configure(text="● 运行中", foreground=self.GREEN_DARK)
        self._append_log(f"\n──────── 开始：目标 {target_text} ────────")
        self._append_log("提示：运行中按 F9 或 Esc 可立即停止（全局快捷键，不需要移动鼠标）。")
        self.worker = threading.Thread(target=self._work, args=(max_count,), daemon=True)
        self.worker.start()

    def _request_stop(self, source: str):
        if not self.running:
            return
        self.stop_event.set()
        self.stop_btn.configure(state="disabled")
        self.status_lbl.configure(text="● 正在停止…", foreground="#b26a00")
        self._append_log(f"已收到停止指令（{source}），等待当前操作安全结束……")

    def _stop_clicked(self):
        self._request_stop("停止按钮")

    def _set_controls_idle(self):
        self.running = False
        self.start_btn.configure(state="normal", bg=self.GREEN, fg="white")
        self.stop_btn.configure(state="disabled", bg="#e4e6eb", fg=self.TEXT)
        self.all_check.configure(state="normal")
        self.count_spin.configure(state="disabled" if self.all_var.get() else "normal")

    def _work(self, max_count: int):
        try:
            win = standalone.find_moments_window()
            self.cleaner = standalone.StandaloneMomentsCleaner(
                win, log=lambda msg: self.queue.put(("log", msg)), stop_event=self.stop_event)
            self.queue.put(("log", f"已找到朋友圈窗口（{win.width}×{win.height}）。"))
            if not getattr(self, "_auto_mode", False):
                self.queue.put(("log", "正在等待“我的朋友圈 / 相册”窗口到前台…"))
                self.queue.put(("log", "请现在点一下那个窗口的最上方标题栏，然后不要动鼠标。"))
            self.cleaner.scroll_to_top()
            result = self.cleaner.run(max_count=max_count)
            self.queue.put(("done", result))
        except KeyboardInterrupt:
            self.queue.put(("stopped", None))
        except Exception as exc:
            self.queue.put(("error", repr(exc)))

    def _update_stats(self, deleted: int, unavailable: int):
        self.stats_lbl.configure(
            text=f"已处理 {deleted + unavailable} 条   ·   已删除 {deleted}   ·   不可见 {unavailable}")

    def _poll_queue(self):
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                if kind == "log":
                    self._append_log(payload)
                elif kind == "done":
                    self._set_controls_idle()
                    if isinstance(payload, dict):
                        self._update_stats(payload.get("deleted", 0), payload.get("unavailable", 0))
                        reason = payload.get("reason", "")
                        if payload.get("done"):
                            self.status_lbl.configure(text="● 已完成（相册为空）", foreground=self.GREEN_DARK)
                            self._append_log("\n✓ 相册已清空，停止。")
                        else:
                            self.status_lbl.configure(text="● 已停止", foreground="#b26a00")
                            self._append_log(f"\n■ 已停止：{reason}")
                    self.root.bell()
                elif kind == "stopped":
                    self._set_controls_idle()
                    self.status_lbl.configure(text="● 已手动停止", foreground="#b26a00")
                    self._append_log("\n■ 已按你的要求停止。")
                elif kind == "error":
                    self._set_controls_idle()
                    self.status_lbl.configure(text="● 出错", foreground=self.DANGER)
                    self._append_log(f"\n✗ 出错：{payload}")
                elif kind == "hotkey":
                    if self.running:
                        self._request_stop(f"快捷键 {payload}")
                    # When not running, global hotkeys are intentionally ignored.
        except queue.Empty:
            pass
        if self.cleaner is not None and self.running:
            st = self.cleaner.stats
            cur = (st.get("deleted", 0), st.get("unavailable", 0))
            if cur != self._last_stats:
                self._last_stats = cur
                self._update_stats(*cur)
        if self.root.winfo_exists():
            self.root.after(100, self._poll_queue)

    def _on_close(self):
        if self.running:
            if not messagebox.askyesno("正在运行", "程序还在删除朋友圈，停止并退出吗？"):
                return
            self.stop_event.set()
        self.hotkeys.stop()
        self.root.destroy()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--auto", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--max", type=int, default=5, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    standalone.enable_dpi_awareness()
    root = tk.Tk()
    app = CleanerApp(root, auto_start=False, auto_max=str(max(1, args.max)))
    app._auto_mode = bool(args.auto)
    if args.auto:
        root.after(400, app._start_clicked)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
