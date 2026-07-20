#!/usr/bin/env python3
"""
ADB Wi‑Fi Connect GUI – one‑click Pair & Connect, a reliable command terminal,
and an R69 Plus (Allwinner H728, Android 14) rooting helper.

Version: see APP_VERSION below.

The terminal runs one command at a time and streams the output, with an explicit
root mode (Normal = `adb shell <cmd>`, Root = `adb shell su -c '<cmd>'`). This
avoids the block-buffering/frozen behaviour of a persistent pipe-based `adb shell`
without a PTY. Typing `su` toggles root mode; `exit` leaves it; `!cmd` runs on the
host PC. `adb root` (dev/userdebug builds) makes the plain shell already uid 0.
"""

import os
import re
import json
import time
import platform
import subprocess
import threading
import queue
import tkinter as tk
from tkinter import messagebox, ttk, filedialog, simpledialog, font as tkfont
import urllib.request
import zipfile
import shutil
import tempfile

# Shown in the window title, status bar, terminal banner, and README.
APP_VERSION = "1.1.0"
APP_NAME = "ADB Wi‑Fi Connect + Terminal"


# ──────────────────────────────────────────────────────────────────────────────
#  Interactive terminal widget
# ──────────────────────────────────────────────────────────────────────────────
class InteractiveTerminal(ttk.Frame):
    """
    A reliable command terminal for adb.

    Rather than a single persistent `adb shell` (which, without a PTY, block-
    buffers device output on Windows and appears frozen), this runs ONE command
    at a time and streams its output. State that would normally be lost between
    commands is handled explicitly:

      * `root_mode` decides whether a command runs as `adb shell <cmd>` (normal)
        or `adb shell su -c '<cmd>'` (root). Typing `su` toggles it on, `exit`
        toggles it off. This makes the current privilege level always visible in
        the prompt (`adb $` vs `adb #`).
      * `!<cmd>` runs on the host PC (e.g. `!adb pull ...`).

    If `adb root` succeeds (dev/userdebug builds), the plain adb shell is already
    uid 0, so Normal mode already has root and you don't even need `su`.
    """

    ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

    def __init__(self, parent, get_adb=None, get_device=None,
                 on_mode_change=None, get_root_wrap=None, **kwargs):
        super().__init__(parent, **kwargs)

        self.get_adb = get_adb or (lambda: None)
        self.get_device = get_device or (lambda: None)
        self.on_mode_change = on_mode_change
        # Given a command string, return the device-side string that runs it as
        # root using whatever su form this box supports. None -> plain `su -c`.
        self.get_root_wrap = get_root_wrap

        # runtime state
        self.proc = None            # currently running one-shot command
        self.out_queue = queue.Queue()
        self.busy = False
        self.ready = False
        self.root_mode = False      # False = normal shell, True = su -c

        # input editing state
        self.history = []
        self.history_index = None
        self.saved_line = ""

        mono = self._pick_mono_font()

        self.text = tk.Text(
            self, wrap=tk.CHAR, bg="#0c0c0c", fg="#d4d4d4",
            insertbackground="#d4d4d4", font=mono, undo=False,
            relief=tk.FLAT, padx=6, pady=4,
        )
        yscroll = ttk.Scrollbar(self, orient=tk.VERTICAL, command=self.text.yview)
        self.text.configure(yscrollcommand=yscroll.set)
        self.text.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)

        self.text.tag_configure("sys", foreground="#569cd6")
        self.text.tag_configure("err", foreground="#f14c4c")
        self.text.tag_configure("ok", foreground="#4ec9b0")
        self.text.tag_configure("prompt", foreground="#dcdcaa")
        self.text.tag_configure("rootprompt", foreground="#f0a000")

        self.text.mark_set("input", "1.0")
        self.text.mark_gravity("input", tk.LEFT)

        self._bind_keys()
        self.text.focus_set()
        self.after(30, self._drain_queue)

    # ── font ────────────────────────────────────────────────────────────────
    def _pick_mono_font(self):
        families = set(tkfont.families())
        for name in ("Cascadia Mono", "Consolas", "Menlo", "DejaVu Sans Mono",
                     "Liberation Mono", "Courier New"):
            if name in families:
                return (name, 10)
        return ("TkFixedFont", 10)

    # ── key bindings ──────────────────────────────────────────────────────────
    def _bind_keys(self):
        self.text.bind("<Return>", self._on_return)
        self.text.bind("<BackSpace>", self._on_backspace)
        self.text.bind("<Up>", self._on_history_up)
        self.text.bind("<Down>", self._on_history_down)
        self.text.bind("<Home>", self._on_home)
        self.text.bind("<Left>", self._on_left)
        self.text.bind("<Control-c>", self._on_ctrl_c)
        self.text.bind("<Control-l>", lambda e: (self.clear(), "break")[1])
        self.text.bind("<Control-v>", self._on_paste)
        self.text.bind("<Key>", self._on_key, add="+")
        self.text.bind("<ButtonRelease-1>", self._on_click, add="+")

        # right-click context menu (Copy / Paste) when focused in the terminal
        self.menu = tk.Menu(self.text, tearoff=0)
        self.menu.add_command(label="Copy", command=self._menu_copy)
        self.menu.add_command(label="Paste", command=self._paste_clipboard)
        self.menu.add_separator()
        self.menu.add_command(label="Clear", command=self.clear)
        # Button-3 on Windows/Linux; Button-2 is paste/context on some setups
        self.text.bind("<Button-3>", self._show_menu)

    def _show_menu(self, event):
        self.text.focus_set()
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()
        return "break"

    def _menu_copy(self):
        if self.text.tag_ranges(tk.SEL):
            self.text.event_generate("<<Copy>>")

    def _on_paste(self, event):
        self._paste_clipboard()
        return "break"

    def _paste_clipboard(self):
        """Paste clipboard text onto the editable input line (never above it)."""
        try:
            data = self.text.clipboard_get()
        except tk.TclError:
            return
        if not data:
            return
        # Paste is for building a command: flatten newlines so a multi-line
        # copy doesn't accidentally fire several commands at once.
        data = data.replace("\r\n", "\n").replace("\r", "\n")
        data = data.replace("\n", " ").strip()
        if not self._at_or_after_input():
            self._goto_input_end()
        if self.text.tag_ranges(tk.SEL):
            try:
                if self.text.compare("sel.first", ">=", "input"):
                    self.text.delete("sel.first", "sel.last")
            except tk.TclError:
                pass
        self.text.insert("insert", data)
        self.text.see("insert")

    def _at_or_after_input(self, index="insert"):
        return self.text.compare(index, ">=", "input")

    def _goto_input_end(self):
        # NOTE: use "end-1c" (before the implicit trailing newline), never tk.END,
        # or the mark lands on the phantom line past the text and input breaks.
        self.text.mark_set("insert", "end-1c")
        self.text.see("end")

    def _current_input(self):
        return self.text.get("input", "end-1c")

    def _replace_input(self, new_text):
        self.text.delete("input", "end-1c")
        self.text.insert("end-1c", new_text)
        self._goto_input_end()

    def _on_key(self, event):
        if event.keysym in ("Shift_L", "Shift_R", "Control_L", "Control_R",
                             "Alt_L", "Alt_R", "Up", "Down", "Left", "Right",
                             "Home", "End", "Prior", "Next"):
            return
        if event.state & 0x4:
            return
        if not self._at_or_after_input():
            self._goto_input_end()

    def _on_click(self, event):
        if not self._at_or_after_input():
            self.text.mark_set("insert", tk.END)

    def _on_home(self, event):
        self.text.mark_set("insert", "input")
        return "break"

    def _on_left(self, event):
        if self.text.compare("insert", "<=", "input"):
            return "break"

    def _on_backspace(self, event):
        if self.text.compare("insert", "<=", "input"):
            return "break"

    def _on_return(self, event):
        if self.busy:
            return "break"
        line = self._current_input()
        self._emit("\n")
        self.text.mark_set("input", "end-1c")
        self._goto_input_end()
        if line.strip():
            self.history.append(line)
        self.history_index = None
        self.saved_line = ""
        self._dispatch(line)
        return "break"

    def _on_history_up(self, event):
        if not self.history:
            return "break"
        if self.history_index is None:
            self.saved_line = self._current_input()
            self.history_index = len(self.history) - 1
        elif self.history_index > 0:
            self.history_index -= 1
        self._replace_input(self.history[self.history_index])
        return "break"

    def _on_history_down(self, event):
        if self.history_index is None:
            return "break"
        if self.history_index < len(self.history) - 1:
            self.history_index += 1
            self._replace_input(self.history[self.history_index])
        else:
            self.history_index = None
            self._replace_input(self.saved_line)
        return "break"

    def _on_ctrl_c(self, event):
        if self.text.tag_ranges(tk.SEL):
            self.text.event_generate("<<Copy>>")
            return "break"
        self.send_interrupt()
        return "break"

    # ── prompt / mode ───────────────────────────────────────────────────────
    def prompt_str(self):
        return "adb # " if self.root_mode else "adb $ "

    def _new_prompt(self):
        if not self.ready:
            return
        self._emit(self.prompt_str(), "rootprompt" if self.root_mode else "prompt")
        self.text.mark_set("input", "end-1c")
        self._goto_input_end()

    def set_root_mode(self, on, announce=True):
        on = bool(on)
        if on == self.root_mode:
            return
        self.root_mode = on
        if announce:
            if on:
                self._emit("[root mode ON — commands run as root]\n", "sys")
            else:
                self._emit("[root mode OFF — normal shell]\n", "sys")
        if callable(self.on_mode_change):
            try:
                self.on_mode_change(on)
            except Exception:
                pass
        if not self.busy:
            self._new_prompt()

    def set_ready(self, ready):
        self.ready = bool(ready)
        if self.ready:
            self._emit("\n[connected] type a command and press Enter. "
                       "'su' = root mode, 'exit' = leave it, '!cmd' = run on PC.\n",
                       "ok")
            self._new_prompt()
        else:
            self._emit("\n[disconnected]\n", "sys")

    # ── dispatch a typed line ─────────────────────────────────────────────────
    def _dispatch(self, line):
        s = line.strip()
        if not s:
            self._new_prompt()
            return

        if s.startswith("!"):
            host = s[1:].strip()
            if host:
                self._run_host(host)
            else:
                self._new_prompt()
            return

        # `su` (bare, or `su -`, `su 0`, `su root`) toggles the privilege mode.
        if s in ("su", "su -", "su 0", "su root"):
            self.set_root_mode(True)
            return
        # `su -c CMD` / `su 0 CMD` / `su root CMD` -> run CMD once as root, then
        # let the tool pick the correct su form (so it works on AOSP su too).
        if s.split(" ", 1)[0] == "su":
            rest = s[2:].strip()
            if rest.startswith("-c"):
                rest = rest[2:].strip()
            else:
                head = rest.split(" ", 1)
                if head[0] in ("0", "root"):
                    rest = head[1].strip() if len(head) > 1 else ""
            rest = rest.strip().strip("'\"")
            if not rest:
                self.set_root_mode(True)
                return
            if not self.ready or not self.get_device():
                self._emit("[not connected — pair/connect first]\n", "err")
                self._new_prompt()
                return
            self._run_device(rest, force_root=True)
            return
        if s in ("exit", "quit"):
            if self.root_mode:
                self.set_root_mode(False)
            else:
                self._new_prompt()
            return

        if not self.ready or not self.get_device():
            self._emit("[not connected — pair/connect first]\n", "err")
            self._new_prompt()
            return

        self._run_device(s)

    @staticmethod
    def _shq(cmd):
        """Wrap a command for `su -c` using single quotes, escaping any inside."""
        return "su -c '" + cmd.replace("'", "'\\''") + "'"

    def _run_device(self, cmd, force_root=False):
        adb = self.get_adb()
        dev = self.get_device()
        if not adb or not dev:
            self._emit("[adb/device unavailable]\n", "err")
            self._new_prompt()
            return
        # Pass the remote command as a SINGLE arg so adb forwards it to the
        # device's `sh -c` with quoting intact (fixes multi-arg commands).
        if self.root_mode or force_root:
            if callable(self.get_root_wrap):
                remote = self.get_root_wrap(cmd)
            else:
                remote = self._shq(cmd)
        else:
            remote = cmd
        self._spawn([adb, "-s", dev, "shell", remote])

    def _run_host(self, host_cmd):
        self._emit(f"[host] {host_cmd}\n", "ok")
        self._spawn(host_cmd, shell=True)

    def _spawn(self, cmd, shell=False):
        self.busy = True
        try:
            self.proc = subprocess.Popen(
                cmd, shell=shell,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
                creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
            )
        except Exception as exc:
            self._emit(f"[error: {exc}]\n", "err")
            self.busy = False
            self.proc = None
            self._new_prompt()
            return
        threading.Thread(target=self._reader, args=(self.proc,), daemon=True).start()

    def _reader(self, proc):
        fd = proc.stdout
        while True:
            chunk = fd.read(1)
            if not chunk:
                break
            try:
                more = fd.read1(65536) if hasattr(fd, "read1") else b""
            except Exception:
                more = b""
            self.out_queue.put(("out", (chunk + more).decode("utf-8", "replace")))
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        self.out_queue.put(("done", proc.returncode))

    def _drain_queue(self):
        try:
            while True:
                kind, payload = self.out_queue.get_nowait()
                if kind == "out":
                    self._emit_output(payload)
                elif kind == "done":
                    self.busy = False
                    self.proc = None
                    if payload not in (0, None):
                        self._emit(f"[exit code {payload}]\n", "err")
                    self._new_prompt()
        except queue.Empty:
            pass
        self.after(30, self._drain_queue)

    def _emit_output(self, data):
        data = self.ANSI_RE.sub("", data)
        data = data.replace("\r\n", "\n").replace("\r", "\n")
        self._emit(data)

    # ── interrupt / helpers ───────────────────────────────────────────────────
    def send_interrupt(self):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self._emit("^C\n", "sys")
            except Exception:
                pass

    def send_text(self, text, run=False):
        """Insert text on the input line; optionally run it (ignored while busy)."""
        if self.busy:
            self._emit("[busy — wait for the current command to finish]\n", "err")
            return
        self._goto_input_end()
        self._replace_input(text)
        if run:
            self._on_return(None)
        self.text.focus_set()

    def stop(self):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:
                pass
        self.proc = None
        self.busy = False

    def clear(self):
        self.text.delete("1.0", tk.END)
        self.text.mark_set("input", "1.0")
        self._goto_input_end()
        if self.ready and not self.busy:
            self._new_prompt()

    # ── output primitives ──────────────────────────────────────────────────────
    def _emit(self, text, tag=None):
        """Insert text at the end (must run on the Tk thread)."""
        at_end = self.text.compare("insert", ">=", "end-1c")
        self.text.insert(tk.END, text, tag or ())
        self.text.mark_set("input", "end-1c")
        if at_end:
            self.text.see("end")

    def write(self, text, tag=None):
        """Thread-safe system/info write (used by background workers)."""
        try:
            self.after(0, lambda: self._emit(text, tag))
        except Exception:
            pass


# ──────────────────────────────────────────────────────────────────────────────
#  Main application
# ──────────────────────────────────────────────────────────────────────────────
class AdbWiFiGUI:
    def __init__(self, root):
        self.root = root
        self.root.title(f"{APP_NAME} v{APP_VERSION} — R69 Plus Root Helper")
        self.root.geometry("900x820")
        self.root.minsize(760, 640)

        # Persisted settings (loaded from adb-wifi-config.json next to this script)
        self.config_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "adb-wifi-config.json")
        cfg = self._load_config()
        self._loading_config = True   # suppress auto-save while wiring traces

        # Variables – seeded from saved config, else sensible defaults
        self.ip_var = tk.StringVar(value=cfg.get("ip", "192.168.10.107"))
        self.connect_port_var = tk.StringVar(value=cfg.get("connect_port", "35281"))
        self.pair_port_var = tk.StringVar(value=cfg.get("pair_port", "37121"))
        self.pair_code_var = tk.StringVar(value=cfg.get("pair_code", "798956"))
        # boot partition to dump/patch/flash (auto-detected; may have no _a/_b slot)
        self.part_var = tk.StringVar(value=cfg.get("partition", "init_boot"))
        # on-device folder where images are dumped/patched (SD card supported)
        self.workdir_var = tk.StringVar(value=cfg.get("workdir", "/data/local/tmp"))
        # launcher/package name for the Disable/Enable buttons
        self.launcher_pkg_var = tk.StringVar(
            value=cfg.get("launcher_pkg", "com.google.android.tvlauncher"))
        self.status_var = tk.StringVar(value="Not connected")
        self.pair_status_var = tk.StringVar(value="Not paired")

        # ADB flags
        self.adb_supports_pair = False
        self.adb_path = None
        self.user_adb_path = cfg.get("adb_path") or None
        self.adb_version = ""
        self.current_device = None   # stores "ip:port" when connected
        self._root_method_cache = None  # 'direct' | 'su' | 'none' (auto-detected)

        # Auto-save whenever the user edits any of these fields
        for var in (self.ip_var, self.connect_port_var,
                    self.pair_port_var, self.pair_code_var, self.part_var,
                    self.workdir_var, self.launcher_pkg_var):
            var.trace_add("write", lambda *a: self._save_config())

        self.create_widgets()
        self._loading_config = False
        # Disclaimer must be accepted before any ADB / rooting work continues.
        if not self.show_startup_disclaimer():
            self.root.destroy()
            return
        self.check_adb_and_capabilities()
        self.check_admin()

    def show_startup_disclaimer(self):
        """Modal disclaimer on launch. Returns True if the user accepts."""
        dlg = tk.Toplevel(self.root)
        dlg.title(f"Disclaimer — {APP_NAME} v{APP_VERSION}")
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.resizable(False, False)
        dlg.protocol("WM_DELETE_WINDOW", lambda: None)  # must click a button

        frame = ttk.Frame(dlg, padding="14")
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text="WARNING — Rooting & Flashing Disclaimer",
                  font=("Segoe UI", 11, "bold")).pack(anchor=tk.W, pady=(0, 8))

        text = (
            "Rooting, flashing partitions (dd / Magisk / fastboot), disabling system "
            "packages, and related operations can permanently damage (\"brick\") your "
            "Android device, void warranties, wipe data, or make the device unbootable.\n\n"
            "YOU are solely responsible for:\n"
            "  • Understanding every command before you run it\n"
            "  • Keeping verified backups of critical partitions BEFORE writing\n"
            "  • Confirming the correct partition name and slot\n"
            "  • Any outcome, including a bricked, locked, or unstable device\n\n"
            "The author(s) of this tool are NOT responsible for any loss, damage, "
            "data loss, warranty voidance, or bricked devices resulting from use of "
            "this software. This tool is provided AS-IS, with no warranty of any kind.\n\n"
            "By clicking \"I Accept\", you acknowledge these risks and accept full "
            "responsibility for your actions."
        )
        body = tk.Text(frame, width=72, height=16, wrap=tk.WORD, relief=tk.FLAT,
                       font=("Segoe UI", 9), bg=dlg.cget("bg"))
        body.insert("1.0", text)
        body.configure(state=tk.DISABLED)
        body.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        accepted = {"ok": False}

        def accept():
            accepted["ok"] = True
            dlg.destroy()

        def decline():
            accepted["ok"] = False
            dlg.destroy()

        btns = ttk.Frame(frame)
        btns.pack(fill=tk.X)
        ttk.Button(btns, text="Quit", command=decline).pack(side=tk.RIGHT, padx=4)
        ttk.Button(btns, text="I Accept — Continue", command=accept).pack(side=tk.RIGHT, padx=4)

        # Center over the main window
        dlg.update_idletasks()
        try:
            x = self.root.winfo_rootx() + (self.root.winfo_width() - dlg.winfo_width()) // 2
            y = self.root.winfo_rooty() + (self.root.winfo_height() - dlg.winfo_height()) // 2
            dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        except Exception:
            pass

        self.root.wait_window(dlg)
        return accepted["ok"]

    # ── settings persistence ─────────────────────────────────────────────────────
    def _load_config(self):
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_config(self):
        if getattr(self, "_loading_config", False):
            return
        data = {
            "ip": self.ip_var.get().strip(),
            "connect_port": self.connect_port_var.get().strip(),
            "pair_port": self.pair_port_var.get().strip(),
            "pair_code": self.pair_code_var.get().strip(),
            "partition": self.part_var.get().strip(),
            "workdir": self.workdir_var.get().strip(),
            "launcher_pkg": self.launcher_pkg_var.get().strip(),
            "adb_path": self.user_adb_path or "",
        }
        try:
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass

    # ── widgets ────────────────────────────────────────────────────────────────
    def create_widgets(self):
        main_frame = ttk.Frame(self.root, padding="8")
        main_frame.pack(fill=tk.BOTH, expand=True)

        # Status bar (bottom of window, always visible) — includes app version
        self.status_bar = ttk.Label(
            self.root, text=f"Ready  |  v{APP_VERSION}", relief=tk.SUNKEN, anchor=tk.W)
        self.status_bar.pack(side=tk.BOTTOM, fill=tk.X)

        # ─── Tabs (top) ───────────────────────────────────────────────────────
        notebook = ttk.Notebook(main_frame)
        notebook.pack(fill=tk.X, pady=(0, 8))

        conn_tab = ttk.Frame(notebook, padding="6")
        root_tab = ttk.Frame(notebook, padding="6")
        launcher_tab = ttk.Frame(notebook, padding="6")
        adb_tab = ttk.Frame(notebook, padding="6")
        notebook.add(conn_tab, text="  Connection  ")
        notebook.add(root_tab, text="  Rooting  ")
        notebook.add(launcher_tab, text="  Launcher  ")
        notebook.add(adb_tab, text="  ADB Tools  ")

        self._build_connection_tab(conn_tab)
        self._build_rooting_tab(root_tab)
        self._build_launcher_tab(launcher_tab)
        self._build_adb_tab(adb_tab)

        # ─── Terminal (always visible, fills remaining space) ─────────────────
        term_frame = ttk.LabelFrame(main_frame, text="Terminal  (one command at a time · 'su' toggles root · '!cmd' runs on PC)", padding="6")
        term_frame.pack(fill=tk.BOTH, expand=True)

        term_toolbar = ttk.Frame(term_frame)
        term_toolbar.pack(fill=tk.X, pady=(0, 4))

        self.root_mode_var = tk.BooleanVar(value=False)
        self.root_mode_chk = ttk.Checkbutton(
            term_toolbar, text="Root mode (su -c)", variable=self.root_mode_var,
            command=lambda: self.terminal.set_root_mode(self.root_mode_var.get()),
            state=tk.DISABLED)
        self.root_mode_chk.pack(side=tk.LEFT, padx=(2, 8))

        self.adbroot_btn = ttk.Button(term_toolbar, text="adb root", command=self.adb_root, state=tk.DISABLED)
        self.adbroot_btn.pack(side=tk.LEFT, padx=2)
        self.adbunroot_btn = ttk.Button(term_toolbar, text="adb unroot", command=self.adb_unroot, state=tk.DISABLED)
        self.adbunroot_btn.pack(side=tk.LEFT, padx=2)
        self.testroot_btn = ttk.Button(term_toolbar, text="Test root", command=self.test_root, state=tk.DISABLED)
        self.testroot_btn.pack(side=tk.LEFT, padx=2)

        self.interrupt_btn = ttk.Button(term_toolbar, text="Interrupt", command=lambda: self.terminal.send_interrupt())
        self.interrupt_btn.pack(side=tk.LEFT, padx=2)
        ttk.Button(term_toolbar, text="Clear", command=lambda: self.terminal.clear()).pack(side=tk.LEFT, padx=2)

        self.terminal = InteractiveTerminal(
            term_frame,
            get_adb=self._find_adb,
            get_device=lambda: self.current_device,
            on_mode_change=lambda on: self.root_mode_var.set(on),
            get_root_wrap=self.su_wrap)
        self.terminal.pack(fill=tk.BOTH, expand=True)
        self.terminal.write(
            f"{APP_NAME} v{APP_VERSION} — terminal ready. "
            "Connect to your box to begin.\n", "sys")

    def _build_connection_tab(self, parent):
        settings_frame = ttk.LabelFrame(parent, text="Device Settings", padding="8")
        settings_frame.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(settings_frame, text="IP Address:").grid(row=0, column=0, sticky=tk.W, padx=5, pady=5)
        ttk.Entry(settings_frame, textvariable=self.ip_var, width=20).grid(row=0, column=1, sticky=tk.W, padx=5, pady=5)

        ttk.Label(settings_frame, text="Connect Port:").grid(row=0, column=2, sticky=tk.W, padx=5, pady=5)
        ttk.Entry(settings_frame, textvariable=self.connect_port_var, width=8).grid(row=0, column=3, sticky=tk.W, padx=5, pady=5)
        ttk.Button(settings_frame, text="?", width=2, command=self.show_connect_help).grid(row=0, column=4, sticky=tk.W, padx=2)

        ttk.Label(settings_frame, text="Pairing Code:").grid(row=1, column=0, sticky=tk.W, padx=5, pady=5)
        self.code_entry = ttk.Entry(settings_frame, textvariable=self.pair_code_var, width=10, show="•")
        self.code_entry.grid(row=1, column=1, sticky=tk.W, padx=5, pady=5)

        ttk.Label(settings_frame, text="Pairing Port:").grid(row=1, column=2, sticky=tk.W, padx=5, pady=5)
        self.pair_port_entry = ttk.Entry(settings_frame, textvariable=self.pair_port_var, width=8)
        self.pair_port_entry.grid(row=1, column=3, sticky=tk.W, padx=5, pady=5)
        ttk.Button(settings_frame, text="?", width=2, command=self.show_pair_help).grid(row=1, column=4, sticky=tk.W, padx=2)

        btn_frame = ttk.Frame(settings_frame)
        btn_frame.grid(row=0, column=5, rowspan=2, padx=10, pady=5, sticky=tk.N)

        self.pair_btn = ttk.Button(btn_frame, text="Pair Only", command=self.pair_device)
        self.pair_btn.pack(side=tk.TOP, pady=2, fill=tk.X)
        self.pair_connect_btn = ttk.Button(btn_frame, text="Pair & Connect", command=self.pair_and_connect)
        self.pair_connect_btn.pack(side=tk.TOP, pady=2, fill=tk.X)
        self.connect_btn = ttk.Button(btn_frame, text="Connect Only", command=self.connect_adb)
        self.connect_btn.pack(side=tk.TOP, pady=2, fill=tk.X)
        self.disconnect_btn = ttk.Button(btn_frame, text="Disconnect", command=self.disconnect_adb, state=tk.DISABLED)
        self.disconnect_btn.pack(side=tk.TOP, pady=2, fill=tk.X)

        status_frame = ttk.LabelFrame(parent, text="Status", padding="8")
        status_frame.pack(fill=tk.X)

        ttk.Label(status_frame, text="Pairing:").grid(row=0, column=0, sticky=tk.W, padx=5)
        ttk.Label(status_frame, textvariable=self.pair_status_var, foreground="orange").grid(row=0, column=1, sticky=tk.W, padx=5)
        ttk.Label(status_frame, text="Connection:").grid(row=1, column=0, sticky=tk.W, padx=5)
        ttk.Label(status_frame, textvariable=self.status_var, foreground="blue").grid(row=1, column=1, sticky=tk.W, padx=5)

        btn_frame2 = ttk.Frame(status_frame)
        btn_frame2.grid(row=0, column=2, rowspan=2, padx=20, sticky=tk.E)
        self.refresh_btn = ttk.Button(btn_frame2, text="Refresh Devices", command=self.refresh_devices)
        self.refresh_btn.pack(side=tk.TOP, pady=2, fill=tk.X)
        self.kill_btn = ttk.Button(btn_frame2, text="Kill ADB Server", command=self.kill_server)
        self.kill_btn.pack(side=tk.TOP, pady=2, fill=tk.X)

    def _build_rooting_tab(self, parent):
        # Target partition row (auto-detected; empty slot -> no _a/_b suffix)
        tgt = ttk.LabelFrame(parent, text="Target boot partition (auto-detect, then dump/patch/flash use it)", padding="6")
        tgt.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(tgt, text="Partition:").pack(side=tk.LEFT, padx=(2, 4))
        ttk.Entry(tgt, textvariable=self.part_var, width=18).pack(side=tk.LEFT, padx=2)
        self.detect_btn = ttk.Button(tgt, text="Detect", command=self.detect_partition, state=tk.DISABLED)
        self.detect_btn.pack(side=tk.LEFT, padx=6)
        ttk.Label(tgt, text="(e.g. init_boot, or init_boot_b on A/B devices)",
                  foreground="gray").pack(side=tk.LEFT, padx=6)

        # Work directory: where images get dumped/patched. Can be the SD card.
        wd = ttk.LabelFrame(parent, text="Image folder on device (dump/patch/flash use it — can be the removable SD)", padding="6")
        wd.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(wd, text="Folder:").pack(side=tk.LEFT, padx=(2, 4))
        ttk.Entry(wd, textvariable=self.workdir_var, width=32).pack(side=tk.LEFT, padx=2)
        self.detect_sd_btn = ttk.Button(wd, text="Detect SD", command=self.detect_sd, state=tk.DISABLED)
        self.detect_sd_btn.pack(side=tk.LEFT, padx=6)
        ttk.Button(wd, text="Use /data/local/tmp",
                   command=lambda: self.workdir_var.set("/data/local/tmp")).pack(side=tk.LEFT, padx=2)

        root_frame = ttk.LabelFrame(parent, text="R69 Plus Rooting Helper (inserts commands – review before running)", padding="6")
        root_frame.pack(fill=tk.X)

        # (label, command_or_callable, run_immediately). Callables build the
        # command from the current target partition + work folder when clicked.
        def dump_cmd():
            p, d = self._part(), self._workdir()
            return f"dd if=/dev/block/by-name/{p} of={d}/{p}.img"

        def perms_cmd():
            return f"chmod 666 {self._workdir()}/{self._part()}.img"

        def pull_cmd():
            return f"!adb pull {self._workdir()}/{self._part()}.img"

        def push_cmd():
            return f"!adb push magisk_patched.img {self._workdir()}/"

        def flash_cmd():
            return f"dd if={self._workdir()}/magisk_patched.img of=/dev/block/by-name/{self._part()}"

        self.root_steps = [
            ("1. Slot suffix", "getprop ro.boot.slot_suffix", True),
            ("2. Detect part.", self.detect_partition, None),  # special: runs detect
            ("3. List by-name", "ls -l /dev/block/by-name/", True),
            ("4. Dump boot", dump_cmd, False),
            ("5. Fix perms", perms_cmd, False),
            ("6. Pull to PC", pull_cmd, False),
            ("7. Push patched", push_cmd, False),
            ("8. Flash patched", flash_cmd, False),
            ("9. Reboot", "reboot", False),
        ]
        cols = 5
        for i, (label, cmd, run) in enumerate(self.root_steps):
            if run is None:  # detect button
                b = ttk.Button(root_frame, text=label, command=cmd)
            else:
                b = ttk.Button(
                    root_frame, text=label,
                    command=lambda c=cmd, r=run: self.insert_root_cmd(
                        c() if callable(c) else c, r))
            b.grid(row=i // cols, column=i % cols, sticky="ew", padx=3, pady=3)
        for c in range(cols):
            root_frame.columnconfigure(c, weight=1)

        extra_row = (len(self.root_steps) - 1) // cols + 1
        self.backup_btn = ttk.Button(root_frame, text="Back up all partitions",
                                     command=self.backup_partitions, state=tk.DISABLED)
        self.backup_btn.grid(row=extra_row, column=0, columnspan=2, sticky="ew", padx=3, pady=(6, 2))
        self.patch_btn = ttk.Button(root_frame, text="Patch with Magisk (on device)",
                                    command=self.patch_with_magisk, state=tk.DISABLED)
        self.patch_btn.grid(row=extra_row, column=2, columnspan=2, sticky="ew", padx=3, pady=(6, 2))
        ttk.Button(root_frame, text="Guide / Notes", command=self.show_root_guide).grid(
            row=extra_row, column=4, columnspan=1, sticky="ew", padx=3, pady=(6, 2))

        self.aio_btn = ttk.Button(root_frame, text="★ Auto Magisk  (download latest + install + patch)",
                                  command=self.auto_magisk, state=tk.DISABLED)
        self.aio_btn.grid(row=extra_row + 1, column=0, columnspan=cols, sticky="ew", padx=3, pady=(2, 2))

        self.flash_img_btn = ttk.Button(
            root_frame, text="⤓ Flash patched image → partition (dd)",
            command=self.flash_patched_image, state=tk.DISABLED)
        self.flash_img_btn.grid(row=extra_row + 2, column=0, columnspan=3,
                                sticky="ew", padx=3, pady=(2, 2))
        self.restore_stock_btn = ttk.Button(
            root_frame, text="↩ Restore stock image (from SD /Download)",
            command=self.restore_stock_image, state=tk.DISABLED)
        self.restore_stock_btn.grid(row=extra_row + 2, column=3, columnspan=2,
                                    sticky="ew", padx=3, pady=(2, 2))

    def _build_launcher_tab(self, parent):
        launcher_frame = ttk.LabelFrame(parent, text="Launcher Helper (set a permanent home launcher)", padding="6")
        launcher_frame.pack(fill=tk.X)

        # Package name used by Disable / Enable (editable + remembered)
        pkgrow = ttk.Frame(launcher_frame)
        pkgrow.grid(row=0, column=0, columnspan=4, sticky="ew", padx=3, pady=(2, 6))
        ttk.Label(pkgrow, text="Launcher/package:").pack(side=tk.LEFT, padx=(2, 4))
        ttk.Entry(pkgrow, textvariable=self.launcher_pkg_var, width=40).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=2)
        ttk.Label(pkgrow, text="(e.g. com.google.android.tvlauncher)",
                  foreground="gray").pack(side=tk.LEFT, padx=6)

        self.list_launchers_btn = ttk.Button(launcher_frame, text="List Launchers", command=self.list_launchers, state=tk.DISABLED)
        self.list_launchers_btn.grid(row=1, column=0, sticky="ew", padx=3, pady=3)
        self.set_home_btn = ttk.Button(launcher_frame, text="Set Default Home", command=self.set_default_home, state=tk.DISABLED)
        self.set_home_btn.grid(row=1, column=1, sticky="ew", padx=3, pady=3)
        self.disable_pkg_btn = ttk.Button(launcher_frame, text="Disable Package", command=self.disable_package, state=tk.DISABLED)
        self.disable_pkg_btn.grid(row=1, column=2, sticky="ew", padx=3, pady=3)
        self.enable_pkg_btn = ttk.Button(launcher_frame, text="Enable Package", command=self.enable_package, state=tk.DISABLED)
        self.enable_pkg_btn.grid(row=1, column=3, sticky="ew", padx=3, pady=3)
        for c in range(4):
            launcher_frame.columnconfigure(c, weight=1)

    def _build_adb_tab(self, parent):
        adb_frame = ttk.LabelFrame(parent, text="ADB Platform-Tools", padding="8")
        adb_frame.pack(fill=tk.X)

        btnrow = ttk.Frame(adb_frame)
        btnrow.pack(fill=tk.X, pady=(0, 6))
        self.install_btn = ttk.Button(btnrow, text="Install ADB", command=self.install_adb)
        self.install_btn.pack(side=tk.LEFT, padx=2)
        self.update_btn = ttk.Button(btnrow, text="Update ADB", command=self.update_adb, state=tk.DISABLED)
        self.update_btn.pack(side=tk.LEFT, padx=2)
        self.setpath_btn = ttk.Button(btnrow, text="Set ADB Path", command=self.set_adb_path)
        self.setpath_btn.pack(side=tk.LEFT, padx=2)

        self.adb_path_lbl = ttk.Label(adb_frame, text="", foreground="gray", wraplength=820, justify=tk.LEFT)
        self.adb_path_lbl.pack(fill=tk.X, anchor=tk.W)
        ttk.Label(adb_frame,
                  text="Install downloads Google's platform-tools locally. Set ADB Path lets you "
                       "point to an existing adb.exe. Wireless pairing needs ADB 1.0.41+.",
                  foreground="gray", wraplength=820, justify=tk.LEFT).pack(fill=tk.X, anchor=tk.W, pady=(4, 0))

    # ── rooting helpers ─────────────────────────────────────────────────────────
    def insert_root_cmd(self, cmd, run):
        # Give the terminal focus and drop the command onto the input line.
        # Destructive steps (dd/flash) are inserted, NOT auto-run, on purpose.
        self.terminal.send_text(cmd, run=run)
        self.status_bar.config(text=f"Inserted: {cmd}")

    def _part(self):
        """Current target boot partition name (falls back to init_boot)."""
        return (self.part_var.get().strip() or "init_boot")

    def _workdir(self):
        """On-device folder for images (falls back to /data/local/tmp)."""
        return (self.workdir_var.get().strip().rstrip("/") or "/data/local/tmp")

    def detect_sd(self):
        """Find the removable SD card mount and set it as the image folder."""
        if not self.current_device:
            messagebox.showerror("Not Connected", "Connect to the box first.")
            return
        adb = self._find_adb()
        if not adb:
            messagebox.showerror("ADB Missing", "ADB not found.")
            return
        self.detect_sd_btn.config(state=tk.DISABLED, text="Detecting...")
        self.status_bar.config(text="Looking for removable SD card...")
        threading.Thread(target=self._detect_sd_thread,
                         args=(adb, self.current_device), daemon=True).start()

    def _detect_sd_thread(self, adb, device):
        t = self.terminal
        t.write("\n[sd] Searching for a removable SD card mount...\n", "sys")
        # Removable cards mount under /storage/<UUID> (e.g. 3439-3138) or /mnt/media_rw/<UUID>
        rc, out = self._adb_capture(adb, device, "ls /storage/", timeout=20, root=False)
        candidates = []
        for name in out.split():
            n = name.strip()
            if n in ("self", "emulated", "sdcard0", "") or n.startswith("["):
                continue
            candidates.append(n)

        chosen = ""
        for n in candidates:
            path = f"/storage/{n}"
            # confirm it is writable by trying to touch a temp file
            rc, chk = self._adb_capture(
                adb, device,
                f"touch {path}/.adbwifi_test 2>/dev/null && echo OK && rm -f {path}/.adbwifi_test",
                timeout=20, root=False)
            if "OK" in chk:
                chosen = path
                break

        if chosen:
            # Use the SD card's Download folder (create it if missing)
            target = f"{chosen}/Download"
            self._adb_capture(adb, device, f"mkdir -p {target}", timeout=20, root=False)
            t.write(f"[sd] Found writable removable storage: {chosen}\n", "ok")
            t.write(f"[sd] Dumps/patches will now target: {target}\n", "ok")
            self.root.after(0, lambda: self.workdir_var.set(target))
            self.root.after(0, lambda: self.status_bar.config(text=f"SD card: {target}"))
        else:
            t.write("[sd] No writable removable SD mount found under /storage/.\n", "err")
            if candidates:
                t.write(f"[sd] Saw these mounts: {' '.join(candidates)} "
                        "(none were writable without root — try after 'adb root').\n", "sys")
            t.write("[sd] Tip: on-device Magisk patching reads the image from the SD "
                    "fine, but the Magisk *app* often crashes patching from a removable "
                    "card (scoped storage). Use the 'Patch with Magisk (on device)' "
                    "button instead — it runs magiskboot directly, no app needed.\n", "sys")
            self.root.after(0, lambda: self.status_bar.config(text="No SD card found"))

        self.root.after(0, lambda: self.detect_sd_btn.config(state=tk.NORMAL, text="Detect SD"))

    def detect_partition(self):
        """Read the active slot and pick the right boot partition to dump/flash."""
        if not self.current_device:
            messagebox.showerror("Not Connected", "Connect to the box first.")
            return
        adb = self._find_adb()
        if not adb:
            messagebox.showerror("ADB Missing", "ADB not found.")
            return
        self.detect_btn.config(state=tk.DISABLED, text="Detecting...")
        self.status_bar.config(text="Detecting boot partition...")
        threading.Thread(target=self._detect_partition_thread,
                         args=(adb, self.current_device), daemon=True).start()

    def _detect_partition_thread(self, adb, device):
        t = self.terminal
        t.write("\n[detect] Reading slot suffix and partition table...\n", "sys")

        rc, out = self._adb_capture(adb, device, "getprop ro.boot.slot_suffix",
                                    timeout=15, root=False)
        suffix = out.strip().splitlines()[-1].strip() if out.strip() else ""
        t.write(f"[detect] Active slot suffix: '{suffix or '(none — not an A/B device)'}'\n", "ok")

        rc, listing = self._adb_capture(adb, device, "ls /dev/block/by-name/",
                                        timeout=20, root=True)
        entries = set(listing.split()) if rc == 0 else set()
        if not entries or "denied" in listing.lower() or "not found" in listing.lower():
            # try without root – by-name is often world-readable for listing
            rc2, listing2 = self._adb_capture(adb, device, "ls /dev/block/by-name/",
                                              timeout=20, root=False)
            if rc2 == 0:
                entries = set(listing2.split())

        chosen = ""
        # Prefer init_boot (Android 13+ GKI), else boot; honour slot suffix if present.
        for base in ("init_boot", "boot"):
            for cand in ((base + suffix) if suffix else base, base):
                if cand in entries:
                    chosen = cand
                    break
            if chosen:
                break

        if not chosen:
            # nothing readable — make a best guess from suffix
            chosen = ("init_boot" + suffix) if suffix else "init_boot"
            t.write("[detect] Could not read by-name listing (needs root). "
                    f"Guessing '{chosen}'.\n", "err")
            if entries:
                t.write(f"[detect] Entries seen: {' '.join(sorted(entries))}\n", "sys")
        else:
            boot_like = sorted(e for e in entries
                               if e.startswith(("boot", "init_boot", "vendor_boot")))
            t.write(f"[detect] Boot-type partitions: {' '.join(boot_like)}\n", "sys")
            t.write(f"[detect] Selected target: {chosen}\n", "ok")

        self.root.after(0, lambda: self.part_var.set(chosen))
        self.root.after(0, lambda: self.detect_btn.config(state=tk.NORMAL, text="Detect"))
        self.root.after(0, lambda: self.status_bar.config(text=f"Target partition: {chosen}"))

    # ── critical-partition backup ────────────────────────────────────────────────
    #  Small, safe-to-dump partitions worth having a copy of before flashing.
    BACKUP_PARTITIONS = ["boot", "init_boot", "dtbo", "vbmeta",
                         "vbmeta_system", "recovery", "vendor_boot"]

    def backup_partitions(self):
        if not self.current_device:
            messagebox.showerror("Not Connected", "Connect to the box first.")
            return
        adb = self._find_adb()
        if not adb:
            messagebox.showerror("ADB Missing", "ADB not found.")
            return
        if not messagebox.askyesno(
                "Back up critical partitions",
                "This dumps the small boot-type partitions (boot, init_boot, dtbo,\n"
                "vbmeta, recovery, vendor_boot) for the active slot to /data/local/tmp,\n"
                "then pulls them to a folder on this PC.\n\n"
                "It needs root (su) on the box. Continue?"):
            return
        dest = filedialog.askdirectory(title="Choose a folder to save partition backups")
        if not dest:
            return
        self.backup_btn.config(state=tk.DISABLED, text="Backing up...")
        self.status_bar.config(text="Backing up partitions...")
        threading.Thread(target=self._backup_thread, args=(adb, self.current_device, dest),
                         daemon=True).start()

    def _raw_shell(self, adb, device, inner, timeout=120):
        try:
            r = subprocess.run([adb, "-s", device, "shell", inner],
                               capture_output=True, text=True, timeout=timeout,
                               creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
            return r.returncode, (r.stdout or "") + (r.stderr or "")
        except subprocess.TimeoutExpired:
            return 124, "[timed out]"
        except Exception as exc:
            return 1, f"[error: {exc}]"

    def _root_method(self, adb, device):
        """Detect (and cache) how to get root on this box. Returns one of:
        'direct'  – adbd already runs as root (adb root); no su needed
        'su_c'    – Magisk-style:  su -c '<cmd>'
        'su_0'    – AOSP/userdebug: su 0 sh -c '<cmd>'
        'su_root' – AOSP/userdebug: su root sh -c '<cmd>'
        'none'    – no working root path found
        """
        if getattr(self, "_root_method_cache", None):
            return self._root_method_cache
        method = "none"
        rc, out = self._raw_shell(adb, device, "id", timeout=15)
        if "uid=0" in out:
            method = "direct"
        else:
            # Try each su syntax until one reports uid=0. Cheap phones often ship
            # the AOSP `su` (which uses `su WHO CMD`, NOT `su -c`).
            probes = [("su_c", "su -c id"),
                      ("su_0", "su 0 id"),
                      ("su_root", "su root id")]
            for name, probe in probes:
                rc, out = self._raw_shell(adb, device, probe, timeout=15)
                if "uid=0" in out:
                    method = name
                    break
        self._root_method_cache = method
        return method

    @staticmethod
    def _sq(cmd):
        """Escape a command for wrapping inside single quotes."""
        return cmd.replace("'", "'\\''")

    def su_wrap(self, cmd, method=None):
        """Return the device-side command string that runs `cmd` as root, using
        whichever su form this box supports (auto-detected + cached)."""
        if method is None:
            adb = self._find_adb()
            dev = self.current_device
            method = self._root_method(adb, dev) if (adb and dev) else "none"
        if method == "direct":
            return cmd
        if method == "su_0":
            return f"su 0 sh -c '{self._sq(cmd)}'"
        if method == "su_root":
            return f"su root sh -c '{self._sq(cmd)}'"
        # su_c and none both fall back to the Magisk-style form
        return f"su -c '{self._sq(cmd)}'"

    def _adb_capture(self, adb, device, shell_cmd, timeout=120, root=True):
        """Run a shell command on the device and return (returncode, output).

        When root is requested, use whichever root path actually works on this
        box: 'direct' if adbd is already root (adb root on dev builds), else the
        detected su form (Magisk `su -c` or AOSP `su 0/root`).
        """
        if not root:
            return self._raw_shell(adb, device, shell_cmd, timeout)
        method = self._root_method(adb, device)
        inner = self.su_wrap(shell_cmd, method=method)
        return self._raw_shell(adb, device, inner, timeout)

    def _backup_thread(self, adb, device, dest):
        t = self.terminal
        t.write(f"\n[backup] Saving to: {dest}\n", "ok")

        # active slot
        rc, out = self._adb_capture(adb, device, "getprop ro.boot.slot_suffix",
                                    timeout=15, root=False)
        suffix = out.strip().splitlines()[-1].strip() if out.strip() else ""
        t.write(f"[backup] Active slot suffix: '{suffix or '(none)'}'\n", "sys")

        # list available by-name entries
        rc, listing = self._adb_capture(adb, device, "ls /dev/block/by-name/",
                                        timeout=20, root=True)
        if rc != 0 or "denied" in listing.lower() or "not found" in listing.lower():
            t.write("[backup] Could not read /dev/block/by-name/ as root.\n", "err")
            t.write("         The box likely isn't rooted yet (su failed). "
                    "Backup needs root.\n", "err")
            t.write(f"         Output: {listing.strip()}\n", "err")
            self.root.after(0, lambda: self.backup_btn.config(state=tk.NORMAL, text="Back up all partitions"))
            self.root.after(0, lambda: self.status_bar.config(text="Backup failed (no root)"))
            return
        available = set(listing.split())

        saved = 0
        for base in self.BACKUP_PARTITIONS:
            # prefer the slotted name, fall back to the bare name
            candidates = [base + suffix, base] if suffix else [base]
            part = next((c for c in candidates if c in available), None)
            if not part:
                t.write(f"[backup] skip {base}: no matching partition\n", "sys")
                continue

            remote = f"/data/local/tmp/{part}.img"
            t.write(f"[backup] dumping {part} ...\n", "sys")
            rc, out = self._adb_capture(
                adb, device,
                f"dd if=/dev/block/by-name/{part} of={remote} && chmod 666 {remote}",
                timeout=300, root=True)
            if rc != 0:
                t.write(f"[backup] dd failed for {part}: {out.strip()}\n", "err")
                continue

            local = os.path.join(dest, f"{part}.img")
            t.write(f"[backup] pulling {part}.img ...\n", "sys")
            try:
                r = subprocess.run([adb, "-s", device, "pull", remote, local],
                                   capture_output=True, text=True, timeout=300,
                                   creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
                t.write((r.stdout or "").strip() + "\n", "sys")
                if r.returncode == 0 and os.path.exists(local):
                    saved += 1
                else:
                    t.write(f"[backup] pull failed: {(r.stderr or '').strip()}\n", "err")
            except Exception as exc:
                t.write(f"[backup] pull error for {part}: {exc}\n", "err")
            # clean up the on-device temp copy
            self._adb_capture(adb, device, f"rm -f {remote}", timeout=30, root=True)

        t.write(f"[backup] Done. {saved} partition image(s) saved to {dest}\n", "ok")
        self.root.after(0, lambda: self.backup_btn.config(state=tk.NORMAL, text="Back up all partitions"))
        self.root.after(0, lambda s=saved: self.status_bar.config(text=f"Backup done ({s} images)"))
        if saved:
            self.root.after(0, lambda: messagebox.showinfo(
                "Backup complete",
                f"{saved} partition image(s) saved to:\n{dest}\n\n"
                "Keep these safe — they're your recovery images."))

    # ── launcher helper ──────────────────────────────────────────────────────────
    def _require_device(self):
        if not self.current_device:
            messagebox.showerror("Not Connected", "Connect to the box first.")
            return None
        adb = self._find_adb()
        if not adb:
            messagebox.showerror("ADB Missing", "ADB not found.")
            return None
        return adb

    def list_launchers(self):
        adb = self._require_device()
        if not adb:
            return
        threading.Thread(target=self._list_launchers_thread,
                         args=(adb, self.current_device), daemon=True).start()

    def _list_launchers_thread(self, adb, device):
        t = self.terminal
        t.write("\n[launchers] Installed HOME activities (package/activity):\n", "sys")
        rc, out = self._adb_capture(
            adb, device,
            "cmd package query-activities --brief -a android.intent.action.MAIN "
            "-c android.intent.category.HOME",
            timeout=30, root=False)
        # keep only lines that look like package/activity
        lines = [ln.strip() for ln in out.splitlines() if "/" in ln and " " not in ln.strip()]
        t.write(("\n".join(lines) if lines else out.strip()) + "\n", "sys")
        rc, cur = self._adb_capture(
            adb, device,
            "cmd package resolve-activity --brief -a android.intent.action.MAIN "
            "-c android.intent.category.HOME",
            timeout=20, root=False)
        cur_line = [ln.strip() for ln in cur.splitlines() if "/" in ln]
        t.write("[launchers] Current default: " +
                (cur_line[-1] if cur_line else cur.strip()) + "\n", "ok")
        t.write("[launchers] Tip: use 'Set Default Home' with a package/activity "
                "from the list above.\n", "sys")

    def set_default_home(self):
        adb = self._require_device()
        if not adb:
            return
        comp = simpledialog.askstring(
            "Set Default Home",
            "Enter the launcher component as package/activity\n"
            "(copy one from 'List Launchers'):",
            initialvalue="com.example.launcher/.MainActivity", parent=self.root)
        if not comp:
            return

        def worker():
            rc, out = self._adb_capture(
                adb, self.current_device,
                f"cmd package set-home-activity '{comp}'", timeout=20, root=False)
            self.terminal.write(f"[launchers] set-home-activity {comp}\n{out.strip()}\n",
                               "ok" if rc == 0 and "success" in out.lower() else "err")
        threading.Thread(target=worker, daemon=True).start()

    def disable_package(self):
        adb = self._require_device()
        if not adb:
            return
        pkg = self.launcher_pkg_var.get().strip()
        if not pkg:
            messagebox.showerror("No package",
                                 "Type a package name in the 'Launcher/package' box first.")
            return
        if not messagebox.askyesno("Confirm",
                                   f"Disable '{pkg}' for the current user?\n"
                                   "If this is the only launcher, home may go blank."):
            return

        def worker():
            rc, out = self._adb_capture(
                adb, self.current_device,
                f"pm disable-user --user 0 {pkg}", timeout=20, root=False)
            self.terminal.write(f"[launchers] disable-user {pkg}\n{out.strip()}\n",
                               "ok" if "new state" in out.lower() or rc == 0 else "err")
        threading.Thread(target=worker, daemon=True).start()

    def enable_package(self):
        adb = self._require_device()
        if not adb:
            return
        pkg = self.launcher_pkg_var.get().strip()
        if not pkg:
            messagebox.showerror("No package",
                                 "Type a package name in the 'Launcher/package' box first.")
            return

        def worker():
            rc, out = self._adb_capture(
                adb, self.current_device, f"pm enable {pkg}", timeout=20, root=False)
            self.terminal.write(f"[launchers] enable {pkg}\n{out.strip()}\n",
                               "ok" if "new state" in out.lower() or rc == 0 else "err")
        threading.Thread(target=worker, daemon=True).start()

    # ── on-device Magisk patch ───────────────────────────────────────────────────
    def patch_with_magisk(self):
        adb = self._require_device()
        if not adb:
            return
        apk = filedialog.askopenfilename(
            title="Select the Magisk APK",
            filetypes=[("Magisk APK", "*.apk"), ("All files", "*.*")])
        if not apk:
            return
        img = simpledialog.askstring(
            "Boot image to patch",
            "On-device path of the image to patch\n"
            "(use the one you dumped/backed up):",
            initialvalue=f"{self._workdir()}/{self._part()}.img", parent=self.root)
        if not img:
            return
        save = filedialog.asksaveasfilename(
            title="Save the patched image on this PC as...",
            defaultextension=".img", initialfile="magisk_patched.img",
            filetypes=[("Disk image", "*.img"), ("All files", "*.*")])
        if not save:
            return
        self.patch_btn.config(state=tk.DISABLED, text="Patching...")
        self.status_bar.config(text="Patching with Magisk...")
        threading.Thread(target=self._patch_thread,
                         args=(adb, self.current_device, apk, img, save), daemon=True).start()

    def _patch_thread(self, adb, device, apk, img, save):
        ok = self._do_patch(adb, device, apk, img, save)
        img_dir = img.rsplit("/", 1)[0] if "/" in img else "/data/local/tmp"
        if ok:
            self.root.after(0, lambda: messagebox.showinfo(
                "Patch complete",
                "Patched image created.\n\n"
                f"On device: {img_dir}/magisk_patched.img\n"
                f"On PC: {save}\n\n"
                "Next: use '⤓ Flash patched image' (needs root) or fastboot to write "
                "it, then reboot and open the Magisk app."))
        self.root.after(0, lambda: self.patch_btn.config(
            state=tk.NORMAL, text="Patch with Magisk (on device)"))
        self.root.after(0, lambda: self.status_bar.config(text="Patch finished"))

    def _do_patch(self, adb, device, apk, img, save):
        """Core: patch `img` on-device using the tools inside `apk`. Returns bool."""
        t = self.terminal
        workdir = "/data/local/tmp/magisk_patch"
        tmpdir = tempfile.mkdtemp(prefix="magisk_")
        try:
            t.write(f"\n[patch] Reading {os.path.basename(apk)} ...\n", "ok")
            to_push = []
            with zipfile.ZipFile(apk) as z:
                names = z.namelist()
                libs = [n for n in names
                        if n.startswith("lib/arm64-v8a/") and n.endswith(".so")]
                assets = [n for n in names
                          if n.startswith("assets/")
                          and not n.endswith("/")
                          and "/" not in n[len("assets/"):]]
                if not libs:
                    t.write("[patch] No arm64-v8a libraries found in this APK. "
                            "Is this a real Magisk APK (not a split/xapk)?\n", "err")
                    return False
                # Each native tool ships as lib<NAME>.so → extract as <NAME>
                for n in libs:
                    base = os.path.basename(n)          # libmagiskboot.so
                    tool = base[3:-3]                   # magiskboot
                    dst = os.path.join(tmpdir, tool)
                    with z.open(n) as src, open(dst, "wb") as f:
                        shutil.copyfileobj(src, f)
                    to_push.append((dst, tool))
                # boot_patch.sh, util_functions.sh, addon.d.sh, stub.apk, etc.
                for n in assets:
                    base = os.path.basename(n)
                    dst = os.path.join(tmpdir, base)
                    with z.open(n) as src, open(dst, "wb") as f:
                        shutil.copyfileobj(src, f)
                    to_push.append((dst, base))

            tools = [name for _, name in to_push]
            if "boot_patch.sh" not in tools:
                t.write("[patch] boot_patch.sh not found in APK assets — cannot patch.\n", "err")
                return False
            t.write(f"[patch] Extracted {len(to_push)} files "
                    f"(tools: {', '.join(sorted(n for _, n in to_push if not n.endswith('.sh')))}).\n",
                    "sys")

            # stage on device
            self._adb_capture(adb, device, f"rm -rf {workdir}; mkdir -p {workdir}",
                              timeout=20, root=False)
            t.write("[patch] Pushing patcher to the box ...\n", "sys")
            for dst, name in to_push:
                r = subprocess.run([adb, "-s", device, "push", dst, f"{workdir}/{name}"],
                                   capture_output=True, text=True, timeout=120,
                                   creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
                if r.returncode != 0:
                    t.write(f"[patch] push failed for {name}: {(r.stderr or '').strip()}\n", "err")
                    return False

            # verify the target image exists on device; if not, dump it now
            rc, chk = self._adb_capture(adb, device, f"ls -l {img}", timeout=20, root=False)
            if "No such" in chk or rc != 0:
                part = self._part()
                t.write(f"[patch] Image not found: {img}\n", "sys")
                t.write(f"[patch] Auto-dumping /dev/block/by-name/{part} → {img} "
                        "(needs root)...\n", "sys")
                method = self._root_method(adb, device)
                if method == "none":
                    t.write("[patch] No root available to dump the partition. "
                            "Click 'adb root' (or get su working), then retry.\n", "err")
                    return False
                # make sure the destination folder exists
                img_dir = img.rsplit("/", 1)[0] if "/" in img else "/data/local/tmp"
                self._adb_capture(adb, device, f"mkdir -p {img_dir}", timeout=20, root=True)
                rc, dout = self._adb_capture(
                    adb, device,
                    f"dd if=/dev/block/by-name/{part} of={img} && chmod 666 {img}",
                    timeout=180, root=True)
                t.write((dout.strip() or "(no output)") + "\n", "sys")
                rc, chk = self._adb_capture(adb, device, f"ls -l {img}", timeout=20, root=False)
                if "No such" in chk or rc != 0:
                    t.write(f"[patch] Auto-dump failed — could not create {img}.\n", "err")
                    t.write("        Check the partition name (Detect) and that root works.\n", "err")
                    return False
                t.write(f"[patch] Dumped stock image: {chk.strip()}\n", "ok")

            t.write("[patch] Running boot_patch.sh on the box "
                    "(magiskboot runs on-device, arm64) ...\n", "sys")
            rc, out = self._adb_capture(
                adb, device,
                f"cd {workdir} && chmod 755 * && "
                f"KEEPVERITY=true KEEPFORCEENCRYPT=true sh boot_patch.sh '{img}'",
                timeout=300, root=False)
            t.write(out.strip() + "\n", "sys")

            rc, chk = self._adb_capture(adb, device, f"ls -l {workdir}/new-boot.img",
                                        timeout=20, root=False)
            if "No such" in chk or rc != 0:
                t.write("[patch] Patch failed — new-boot.img was not produced.\n", "err")
                t.write("        If you see 'Permission denied' running magiskboot, "
                        "/data/local/tmp may be mounted noexec on this box; "
                        "use the Magisk app to patch instead.\n", "err")
                return False

            # Place magisk_patched.img next to the source image (the work folder /
            # SD card the 'Flash patched' step reads from), plus keep a copy in
            # /data/local/tmp as a reliable fallback.
            img_dir = img.rsplit("/", 1)[0] if "/" in img else "/data/local/tmp"
            self._adb_capture(adb, device,
                              f"cp {workdir}/new-boot.img {img_dir}/magisk_patched.img",
                              timeout=30, root=False)
            if img_dir != "/data/local/tmp":
                self._adb_capture(adb, device,
                                  f"cp {workdir}/new-boot.img /data/local/tmp/magisk_patched.img",
                                  timeout=30, root=False)
            t.write(f"[patch] Pulling patched image → {save}\n", "sys")
            r = subprocess.run([adb, "-s", device, "pull", f"{workdir}/new-boot.img", save],
                               capture_output=True, text=True, timeout=120,
                               creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
            t.write((r.stdout or "").strip() + "\n", "sys")

            t.write(f"[patch] Done. On device: {img_dir}/magisk_patched.img "
                    "(ready for the 'Flash patched' button).\n", "ok")
            return True
        except Exception as exc:
            t.write(f"[patch] error: {exc}\n", "err")
            return False
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    # ── flash a patched image onto the partition with dd ──────────────────────────
    def flash_patched_image(self):
        """Write a patched image (from the SD card, the device, or a PC file)
        onto /dev/block/by-name/<part> using dd. Requires root."""
        adb = self._require_device()
        if not adb:
            return
        part = self._part()

        # source selection: PC file (push first) or an on-device/SD path
        choice = messagebox.askyesnocancel(
            "Flash patched image (dd)",
            "Where is the patched image?\n\n"
            "Yes  = a file on this PC (I'll push it to the device first)\n"
            "No   = a path already on the device / removable SD\n"
            "Cancel = abort")
        if choice is None:
            return

        if choice:  # PC file
            local = filedialog.askopenfilename(
                title="Select the patched image on this PC",
                filetypes=[("Disk image", "*.img"), ("All files", "*.*")])
            if not local:
                return
            device_path = f"{self._workdir()}/magisk_patched.img"
        else:       # already on device / SD
            local = None
            device_path = simpledialog.askstring(
                "On-device image path",
                "Full path of the patched image on the device / SD card:",
                initialvalue=f"{self._workdir()}/magisk_patched.img", parent=self.root)
            if not device_path:
                return

        if not messagebox.askyesno(
                "Confirm flash (dd)",
                f"This will OVERWRITE the partition:\n\n"
                f"    dd if={device_path} \\\n"
                f"       of=/dev/block/by-name/{part}\n\n"
                f"Target partition: {part}\n"
                f"A wrong partition name can BRICK the box.\n"
                f"Make sure you have a backup of the stock image.\n\n"
                f"Proceed?"):
            return

        self.flash_img_btn.config(state=tk.DISABLED, text="Flashing...")
        self.status_bar.config(text="Flashing patched image...")
        threading.Thread(
            target=self._flash_img_thread,
            args=(adb, self.current_device, local, device_path, part,
                  "flash", "patched",
                  self.flash_img_btn,
                  "⤓ Flash patched image → partition (dd)"),
            daemon=True).start()

    def restore_stock_image(self):
        """dd the stock backup from the image folder (SD /Download) back onto
        the target partition. Defaults to <workdir>/<part>.img."""
        adb = self._require_device()
        if not adb:
            return
        part = self._part()
        default_path = f"{self._workdir()}/{part}.img"

        # Allow override if the stock file was saved under a different name
        device_path = simpledialog.askstring(
            "Restore stock image",
            "On-device path of the STOCK backup to restore\n"
            "(defaults to the dump in your image folder / SD Download):",
            initialvalue=default_path, parent=self.root)
        if not device_path:
            return

        if not messagebox.askyesno(
                "Confirm restore stock (dd)",
                f"This will OVERWRITE the partition with the STOCK image:\n\n"
                f"    dd if={device_path} \\\n"
                f"       of=/dev/block/by-name/{part}\n\n"
                f"Target partition: {part}\n"
                f"Use this to undo Magisk / recover a bad flash.\n"
                f"A wrong partition name can BRICK the box.\n\n"
                f"Proceed?"):
            return

        self.restore_stock_btn.config(state=tk.DISABLED, text="Restoring...")
        self.status_bar.config(text="Restoring stock image...")
        threading.Thread(
            target=self._flash_img_thread,
            args=(adb, self.current_device, None, device_path, part,
                  "restore", "stock",
                  self.restore_stock_btn,
                  "↩ Restore stock image (from SD /Download)"),
            daemon=True).start()

    def _flash_img_thread(self, adb, device, local, device_path, part,
                          log_tag="flash", kind="image", btn=None, btn_text=""):
        t = self.terminal
        try:
            # 1) push from PC if needed
            if local:
                t.write(f"\n[{log_tag}] Pushing {os.path.basename(local)} → {device_path} ...\n", "sys")
                r = subprocess.run([adb, "-s", device, "push", local, device_path],
                                   capture_output=True, text=True, timeout=300,
                                   creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
                t.write((r.stdout or r.stderr or "").strip() + "\n", "sys")
                if r.returncode != 0:
                    t.write(f"[{log_tag}] Push failed — aborting.\n", "err")
                    return

            # 2) confirm the source image exists on the device
            rc, chk = self._adb_capture(adb, device, f"ls -l {device_path}",
                                        timeout=20, root=False)
            if "No such" in chk or rc != 0:
                t.write(f"[{log_tag}] Image not found on device: {device_path}\n", "err")
                if log_tag == "restore":
                    t.write("         Dump the stock partition first (step 4), or "
                            "point Detect SD at the card that holds the backup.\n", "err")
                return
            t.write(f"[{log_tag}] Source ({kind}): {chk.strip()}\n", "sys")

            # 3) make sure we actually have root
            method = self._root_method(adb, device)
            if method == "none":
                t.write(f"[{log_tag}] No root available (needs 'adb root' or a working su).\n", "err")
                t.write("         Cannot dd to /dev/block/by-name without root.\n", "err")
                return
            t.write(f"[{log_tag}] Root method: {method}\n", "sys")

            # 4) resolve the partition symlink so we log the real block device
            rc, real = self._adb_capture(
                adb, device, f"readlink -f /dev/block/by-name/{part}", timeout=20, root=True)
            real = (real.strip().splitlines()[-1].strip() if real.strip() else "")
            if real:
                t.write(f"[{log_tag}] /dev/block/by-name/{part} -> {real}\n", "sys")

            # 5) the dd write
            t.write(f"[{log_tag}] Writing {kind} image to /dev/block/by-name/{part} ...\n", "sys")
            rc, out = self._adb_capture(
                adb, device,
                f"dd if={device_path} of=/dev/block/by-name/{part} && sync",
                timeout=300, root=True)
            t.write(out.strip() + "\n", "sys")
            if rc == 0 and ("denied" not in out.lower()):
                t.write(f"[{log_tag}] Done. Reboot the box to boot the {kind} image.\n", "ok")
                self.root.after(0, lambda: messagebox.showinfo(
                    f"{'Restore' if log_tag == 'restore' else 'Flash'} complete",
                    f"Wrote the {kind} image to /dev/block/by-name/{part}.\n\n"
                    "Reboot the box (Step 9) to boot it."))
            else:
                t.write(f"[{log_tag}] dd reported a problem — do NOT reboot until you "
                        "confirm the write succeeded.\n", "err")
        except Exception as exc:
            t.write(f"[{log_tag}] error: {exc}\n", "err")
        finally:
            if btn is not None and btn_text:
                self.root.after(0, lambda: btn.config(state=tk.NORMAL, text=btn_text))
            self.root.after(0, lambda: self.status_bar.config(
                text=("Restore finished" if log_tag == "restore" else "Flash finished")))

    # ── AIO: download latest Magisk, install app, patch ───────────────────────────
    MAGISK_PKG = "com.topjohnwu.magisk"

    def _get_latest_magisk_apk_url(self):
        """Return (download_url, tag) for the newest Magisk .apk on GitHub."""
        url = "https://api.github.com/repos/topjohnwu/Magisk/releases/latest"
        req = urllib.request.Request(
            url, headers={"User-Agent": "adb-wifi-tool",
                          "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
        tag = data.get("tag_name", "latest")
        for asset in data.get("assets", []):
            name = asset.get("name", "")
            if name.lower().endswith(".apk"):
                return asset.get("browser_download_url"), tag
        return None, tag

    @staticmethod
    def _vtuple(s):
        """Parse a version string like 'v30.7' / '30.7' into a comparable tuple."""
        import re as _re
        nums = _re.findall(r"\d+", s or "")
        return tuple(int(n) for n in nums) if nums else (0,)

    def _get_installed_magisk(self, adb, device):
        """Return (versionName, apk_path) for the installed Magisk, or (None, None)."""
        rc, listed = self._adb_capture(
            adb, device, f"pm list packages {self.MAGISK_PKG}", timeout=20, root=False)
        if self.MAGISK_PKG not in listed:
            return None, None
        rc, ver = self._adb_capture(
            adb, device,
            f"dumpsys package {self.MAGISK_PKG} | grep -m1 versionName",
            timeout=20, root=False)
        version = ""
        if "versionName=" in ver:
            version = ver.split("versionName=", 1)[1].strip().splitlines()[0].strip()
        rc, path = self._adb_capture(
            adb, device, f"pm path {self.MAGISK_PKG}", timeout=20, root=False)
        apk_path = ""
        for ln in path.splitlines():
            ln = ln.strip()
            if ln.startswith("package:") and ("base.apk" in ln or not apk_path):
                apk_path = ln[len("package:"):]
                if "base.apk" in ln:
                    break
        return (version or None), (apk_path or None)

    def _ask_sync(self, title, msg):
        """Show a yes/no dialog on the UI thread and block until answered."""
        result = {"v": False}
        ev = threading.Event()

        def ask():
            result["v"] = messagebox.askyesno(title, msg)
            ev.set()
        self.root.after(0, ask)
        ev.wait()
        return result["v"]

    def auto_magisk(self):
        adb = self._require_device()
        if not adb:
            return
        if not messagebox.askyesno(
                "Auto Magisk",
                "This will:\n"
                "  1. Check the Magisk version already on the box\n"
                "  2. Only download/install if it's missing or you choose to update\n"
                "  3. Auto-dump the partition if needed, then patch the boot image\n\n"
                "You still flash the result yourself (Flash patched / fastboot).\n\n"
                "Continue?"):
            return
        img = simpledialog.askstring(
            "Boot image to patch",
            "On-device path of the image to patch\n"
            "(dump/back it up first if needed):",
            initialvalue=f"{self._workdir()}/{self._part()}.img", parent=self.root)
        if not img:
            return
        save = filedialog.asksaveasfilename(
            title="Save the patched image on this PC as...",
            defaultextension=".img", initialfile="magisk_patched.img",
            filetypes=[("Disk image", "*.img"), ("All files", "*.*")])
        if not save:
            return
        self.aio_btn.config(state=tk.DISABLED, text="Working...")
        self.status_bar.config(text="Auto Magisk running...")
        threading.Thread(target=self._auto_magisk_thread,
                         args=(adb, self.current_device, img, save), daemon=True).start()

    def _auto_magisk_thread(self, adb, device, img, save):
        t = self.terminal
        img_dir = img.rsplit("/", 1)[0] if "/" in img else "/data/local/tmp"
        tmpdir = tempfile.mkdtemp(prefix="magiskdl_")
        try:
            # 1) what is the latest release on GitHub?
            t.write("\n[auto] Checking latest Magisk release on GitHub...\n", "ok")
            try:
                apk_url, tag = self._get_latest_magisk_apk_url()
            except Exception as exc:
                apk_url, tag = None, None
                t.write(f"[auto] Could not query GitHub: {exc}\n", "err")
            if tag:
                t.write(f"[auto] Latest release: {tag}\n", "sys")

            # 2) is Magisk already installed on the box, and what version?
            inst_ver, inst_apk = self._get_installed_magisk(adb, device)
            if inst_ver:
                t.write(f"[auto] Installed on box: Magisk {inst_ver} ({inst_apk})\n", "sys")
            else:
                t.write("[auto] Magisk app is not installed on the box.\n", "sys")

            # 3) decide whether to download+install, or reuse the installed APK
            apk_for_patch = None       # local PC path to the APK we patch with
            do_download = False

            if not inst_ver:
                do_download = True     # nothing installed → must fetch
            else:
                latest_newer = (apk_url and tag and
                                self._vtuple(tag) > self._vtuple(inst_ver))
                if latest_newer:
                    if self._ask_sync(
                            "Update Magisk?",
                            f"Magisk {inst_ver} is installed, but {tag} is available.\n\n"
                            "Update to the latest version?\n\n"
                            "Yes = download + install the new one, then patch\n"
                            "No  = keep the installed version and patch with it"):
                        do_download = True
                    else:
                        t.write("[auto] Keeping installed version.\n", "sys")
                else:
                    t.write("[auto] Installed Magisk is up to date — no download needed.\n", "ok")

            if do_download:
                if not apk_url:
                    t.write("[auto] No downloadable APK available and nothing usable "
                            "installed — aborting.\n", "err")
                    return
                t.write("[auto] Downloading APK...\n", "sys")
                apk_for_patch = os.path.join(tmpdir, f"Magisk-{tag}.apk")
                req = urllib.request.Request(apk_url, headers={"User-Agent": "adb-wifi-tool"})
                with urllib.request.urlopen(req, timeout=180) as resp, open(apk_for_patch, "wb") as f:
                    shutil.copyfileobj(resp, f)
                t.write(f"[auto] Downloaded {os.path.getsize(apk_for_patch) // 1024} KB → "
                        f"{os.path.basename(apk_for_patch)}\n", "sys")

                t.write("[auto] Installing the Magisk app on the box (adb install -r)...\n", "sys")
                r = subprocess.run([adb, "-s", device, "install", "-r", apk_for_patch],
                                   capture_output=True, text=True, timeout=180,
                                   creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
                install_out = ((r.stdout or "") + (r.stderr or "")).strip()
                t.write(install_out + "\n", "sys")
                if "Success" not in install_out:
                    t.write("[auto] App install did not report Success "
                            "(continuing to patch anyway).\n", "err")
            else:
                # reuse the APK already on the device
                if not inst_apk:
                    t.write("[auto] Could not locate the installed APK path.\n", "err")
                    return
                t.write("[auto] Pulling the installed Magisk APK from the box...\n", "sys")
                apk_for_patch = os.path.join(tmpdir, "Magisk-installed.apk")
                r = subprocess.run([adb, "-s", device, "pull", inst_apk, apk_for_patch],
                                   capture_output=True, text=True, timeout=180,
                                   creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
                t.write((r.stdout or r.stderr or "").strip() + "\n", "sys")
                if not os.path.exists(apk_for_patch) or os.path.getsize(apk_for_patch) == 0:
                    t.write("[auto] Failed to pull the installed APK.\n", "err")
                    return

            # 4) patch (auto-dumps the partition if the image isn't present yet)
            ok = self._do_patch(adb, device, apk_for_patch, img, save)
            if ok:
                shown = tag if do_download else (inst_ver or "installed")
                self.root.after(0, lambda: messagebox.showinfo(
                    "Auto Magisk complete",
                    f"Magisk {shown} used to patch the boot image.\n\n"
                    f"On device: {img_dir}/magisk_patched.img\n"
                    f"On PC: {save}\n\n"
                    "Next: '⤓ Flash patched image' (needs root) or fastboot, then "
                    "reboot and open the Magisk app to finish."))
        except Exception as exc:
            t.write(f"[auto] error: {exc}\n", "err")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
            self.root.after(0, lambda: self.aio_btn.config(
                state=tk.NORMAL, text="★ Auto Magisk  (download latest + install + patch)"))
            self.root.after(0, lambda: self.status_bar.config(text="Auto Magisk finished"))

    def show_root_guide(self):
        messagebox.showinfo(
            "R69 Plus root guide (Android 14, Allwinner H728)",
            "Read every command before running it. dd to a wrong partition can brick the box.\n\n"
            "0) Get root first: click 'adb root' (dev builds) OR make 'su' work.\n"
            "   'Test root' tells you which one this box allows. If neither works,\n"
            "   you need the fastboot/firmware route — there is no su on stock.\n\n"
            "1) Slot suffix:  getprop ro.boot.slot_suffix  → blank means NO A/B slots,\n"
            "   so the partition is 'init_boot' (no _a/_b). Use 'Detect' to fill it in.\n\n"
            "2) Confirm the name:  su -c ls -l /dev/block/by-name/\n"
            "   On Android 14 you usually patch init_boot, not boot.\n\n"
            "3) Choose an image folder. 'Detect SD' points dumps at the removable\n"
            "   card; or use /data/local/tmp. Steps below use whatever is selected.\n\n"
            "4) Dump:   dd if=/dev/block/by-name/<part> of=<folder>/<part>.img\n"
            "5) Patch on-device: 'Patch with Magisk (on device)' — runs magiskboot\n"
            "   directly (NO Magisk app), so it works even from the SD card.\n"
            "   (The Magisk *app* often crashes patching a file on a removable card.)\n"
            "6) Flash:   dd if=<folder>/magisk_patched.img of=/dev/block/by-name/<part>\n"
            "7) reboot, install the Magisk app, open it, follow prompts, reboot again.\n\n"
            "KEEP a copy of the original <part>.img off-device as your recovery image."
        )

    # ── help popups ──────────────────────────────────────────────────────────────
    def show_pair_help(self):
        messagebox.showinfo(
            "Pairing Port",
            "This is the port shown when you tap\n"
            "'Pair device with pairing code' on your Android TV.\n"
            "Use it together with the 6‑digit code for 'adb pair'."
        )

    def show_connect_help(self):
        messagebox.showinfo(
            "Connect Port",
            "This is the port shown in the main Wireless debugging screen\n"
            "under 'Connect to this device'.\n"
            "Use it for 'adb connect' after pairing."
        )

    # ── logging into the terminal ────────────────────────────────────────────────
    def log(self, message, tag="sys"):
        self.terminal.write(message.rstrip("\n") + "\n", tag)

    def set_status(self, connected, paired=None):
        if connected:
            self.status_var.set("Connected")
            self.connect_btn.config(state=tk.DISABLED)
            self.pair_connect_btn.config(state=tk.DISABLED)
            self.disconnect_btn.config(state=tk.NORMAL)
            self.root_mode_chk.config(state=tk.NORMAL)
            self.adbroot_btn.config(state=tk.NORMAL)
            self.adbunroot_btn.config(state=tk.NORMAL)
            self.testroot_btn.config(state=tk.NORMAL)
            self.backup_btn.config(state=tk.NORMAL)
            self.patch_btn.config(state=tk.NORMAL)
            self.aio_btn.config(state=tk.NORMAL)
            self.flash_img_btn.config(state=tk.NORMAL)
            self.restore_stock_btn.config(state=tk.NORMAL)
            self.detect_btn.config(state=tk.NORMAL)
            self.detect_sd_btn.config(state=tk.NORMAL)
            self.list_launchers_btn.config(state=tk.NORMAL)
            self.set_home_btn.config(state=tk.NORMAL)
            self.disable_pkg_btn.config(state=tk.NORMAL)
            self.enable_pkg_btn.config(state=tk.NORMAL)
            self.status_bar.config(text="Connected")
            self._root_method_cache = None
            self.terminal.set_ready(True)
        else:
            self.status_var.set("Not connected")
            self.connect_btn.config(state=tk.NORMAL)
            self.pair_connect_btn.config(state=tk.NORMAL if self.adb_supports_pair else tk.DISABLED)
            self.disconnect_btn.config(state=tk.DISABLED)
            self.root_mode_chk.config(state=tk.DISABLED)
            self.adbroot_btn.config(state=tk.DISABLED)
            self.adbunroot_btn.config(state=tk.DISABLED)
            self.testroot_btn.config(state=tk.DISABLED)
            self.backup_btn.config(state=tk.DISABLED)
            self.patch_btn.config(state=tk.DISABLED)
            self.aio_btn.config(state=tk.DISABLED)
            self.flash_img_btn.config(state=tk.DISABLED)
            self.restore_stock_btn.config(state=tk.DISABLED)
            self.detect_btn.config(state=tk.DISABLED)
            self.detect_sd_btn.config(state=tk.DISABLED)
            self._root_method_cache = None
            self.list_launchers_btn.config(state=tk.DISABLED)
            self.set_home_btn.config(state=tk.DISABLED)
            self.disable_pkg_btn.config(state=tk.DISABLED)
            self.enable_pkg_btn.config(state=tk.DISABLED)
            self.status_bar.config(text="Disconnected")
            if getattr(self, "terminal", None):
                self.terminal.set_ready(False)
            self.current_device = None

        if paired is not None:
            if paired:
                self.pair_status_var.set("Paired")
                self.pair_btn.config(state=tk.DISABLED)
                self.status_bar.config(text="Paired")
            else:
                self.pair_status_var.set("Not paired")
                self.pair_btn.config(state=tk.NORMAL if self.adb_supports_pair else tk.DISABLED)

    # ── root controls ─────────────────────────────────────────────────────────────
    def _run(self, args, timeout=25):
        """Run a host command list, return (returncode, combined_output)."""
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                               creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
            return r.returncode, (r.stdout or "") + (r.stderr or "")
        except subprocess.TimeoutExpired:
            return 124, "[timed out]"
        except Exception as exc:
            return 1, f"[error: {exc}]"

    def adb_root(self):
        adb = self._require_device()
        if not adb:
            return
        self.adbroot_btn.config(state=tk.DISABLED)
        threading.Thread(target=self._adb_root_thread, args=(adb, self.current_device),
                         daemon=True).start()

    def _adb_root_thread(self, adb, dev):
        t = self.terminal
        t.write("\n[adb root] restarting adbd as root...\n", "sys")
        rc, out = self._run([adb, "-s", dev, "root"], timeout=25)
        t.write(out.strip() + "\n", "sys")
        time.sleep(2)
        # over Wi-Fi the socket usually needs a reconnect after adbd restarts
        self._run([adb, "connect", dev], timeout=15)
        time.sleep(1)
        rc, idout = self._run([adb, "-s", dev, "shell", "id"], timeout=15)
        is_root = "uid=0" in idout
        self._root_method_cache = "direct" if is_root else None
        t.write(f"[adb root] id -> {idout.strip()}\n", "ok" if is_root else "err")
        if is_root:
            t.write("[adb root] SUCCESS: the plain adb shell is now root. "
                    "You can run dd etc. in Normal mode (no 'su' needed).\n", "ok")
            self.root.after(0, lambda: self.terminal.set_root_mode(False, announce=False))
        else:
            t.write("[adb root] Not root. This build likely blocks 'adb root' "
                    "(only eng/userdebug allow it). Try the 'su' toggle, or use "
                    "the fastboot/firmware route.\n", "err")
        self.root.after(0, lambda: self.adbroot_btn.config(state=tk.NORMAL))

    def adb_unroot(self):
        adb = self._require_device()
        if not adb:
            return

        def worker():
            self.terminal.write("\n[adb unroot] restarting adbd as non-root...\n", "sys")
            rc, out = self._run([adb, "-s", self.current_device, "unroot"], timeout=20)
            self.terminal.write(out.strip() + "\n", "sys")
            self._root_method_cache = None
            time.sleep(2)
            self._run([adb, "connect", self.current_device], timeout=15)
        threading.Thread(target=worker, daemon=True).start()

    def test_root(self):
        adb = self._require_device()
        if not adb:
            return

        def worker():
            t = self.terminal
            dev = self.current_device
            # Force a fresh probe of every su syntax this box might use.
            self._root_method_cache = None
            rc, idn = self._run([adb, "-s", dev, "shell", "id"], timeout=15)
            t.write(f"\n[test] adb shell id -> {idn.strip()}\n", "sys")
            for label, probe in (("su -c id", "su -c id"),
                                 ("su 0 id", "su 0 id"),
                                 ("su root id", "su root id")):
                rc, so = self._run([adb, "-s", dev, "shell", probe], timeout=15)
                t.write(f"[test] {label:<10} -> {so.strip()}\n",
                        "ok" if "uid=0" in so else "err")
            method = self._root_method(adb, dev)   # detects + caches best form
            if method == "direct":
                t.write("[test] adbd is already ROOT -> use Normal mode; dd works "
                        "with no su.\n", "ok")
            elif method == "su_c":
                t.write("[test] Magisk-style su works (su -c). Root mode will use it.\n", "ok")
            elif method == "su_0":
                t.write("[test] AOSP su works (su 0 sh -c). Root mode will use it "
                        "automatically — this box does NOT accept 'su -c'.\n", "ok")
            elif method == "su_root":
                t.write("[test] AOSP su works (su root sh -c). Root mode will use it.\n", "ok")
            else:
                t.write("[test] No root yet. Try 'adb root' (best for this dev build), "
                        "or use the fastboot/firmware route.\n", "err")
        threading.Thread(target=worker, daemon=True).start()

    # ── privilege & ADB checks ───────────────────────────────────────────────────
    def check_admin(self):
        try:
            is_admin = False
            if os.name == 'nt':
                import ctypes
                is_admin = ctypes.windll.shell32.IsUserAnAdmin() != 0
            else:
                is_admin = os.geteuid() == 0
            if not is_admin:
                self.log("Not running as administrator/root – some operations may fail.", "err")
                self.status_bar.config(text="Not admin")
        except Exception:
            pass

    def check_adb_and_capabilities(self):
        adb_cmd = self._find_adb()
        if adb_cmd is None:
            self.log("ADB not found in PATH or local.", "err")
            self.log("Click 'Install ADB' to download it, or 'Set ADB Path' to point "
                     "to an existing adb.")
            self.status_bar.config(text="ADB missing")
            self.pair_btn.config(state=tk.DISABLED)
            self.pair_connect_btn.config(state=tk.DISABLED)
            self.connect_btn.config(state=tk.DISABLED)
            self.install_btn.config(state=tk.NORMAL)
            self.update_btn.config(state=tk.DISABLED)
            self.adb_path = None
            self._update_adb_path_label()
            return

        self.adb_path = adb_cmd
        self.install_btn.config(state=tk.DISABLED)
        self.update_btn.config(state=tk.NORMAL)
        self._update_adb_path_label()

        version = self._get_adb_version(adb_cmd)
        self.adb_version = version
        self.log(f"ADB found: {adb_cmd}", "ok")
        self.log(f"Version: {version}")

        try:
            result = subprocess.run([adb_cmd, "pair"], capture_output=True, text=True, timeout=3)
            if "usage" in result.stderr.lower() or "pair" in result.stderr.lower():
                self.adb_supports_pair = True
                self.log("This ADB supports wireless pairing (adb pair).", "ok")
                self.pair_btn.config(state=tk.NORMAL)
                self.pair_connect_btn.config(state=tk.NORMAL)
                self.pair_port_entry.config(state=tk.NORMAL)
                self.code_entry.config(state=tk.NORMAL)
                self.pair_status_var.set("Ready")
            else:
                self.adb_supports_pair = False
                self.log("This ADB does NOT support 'adb pair' (old version).", "err")
                self.log("Update to 1.0.41+ for Android 11+ wireless debugging.")
                self.pair_btn.config(state=tk.DISABLED)
                self.pair_connect_btn.config(state=tk.DISABLED)
                self.pair_port_entry.config(state=tk.DISABLED)
                self.code_entry.config(state=tk.DISABLED)
                self.pair_status_var.set("Unavailable")
        except Exception as e:
            self.log(f"Could not determine ADB capabilities: {e}", "err")

        self.connect_btn.config(state=tk.NORMAL)
        self.status_bar.config(text=f"ADB {version}")

    def _find_adb(self):
        # 1) explicit user-chosen path wins
        if self.user_adb_path and os.path.isfile(self.user_adb_path):
            return self.user_adb_path
        # 2) local copy downloaded by this tool
        local_adb = self._get_local_adb_path()
        if local_adb and os.path.isfile(local_adb) and os.access(local_adb, os.X_OK):
            return local_adb
        # 3) anything on PATH
        adb_name = "adb.exe" if os.name == 'nt' else "adb"
        for path in os.environ.get("PATH", "").split(os.pathsep):
            full = os.path.join(path, adb_name)
            if os.path.isfile(full) and os.access(full, os.X_OK):
                return full
        return None

    def _get_local_adb_path(self):
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "adb-bin")
        if os.name == 'nt':
            return os.path.join(base, "platform-tools", "adb.exe")
        return os.path.join(base, "platform-tools", "adb")

    def _get_adb_version(self, adb_cmd):
        try:
            result = subprocess.run([adb_cmd, "version"], capture_output=True, text=True, timeout=3)
            output = result.stdout.strip()
            match = re.search(r'version\s+(\d+\.\d+\.\d+)', output, re.IGNORECASE)
            if match:
                return match.group(1)
            return output.splitlines()[0] if output else "unknown"
        except Exception:
            return "unknown"

    # ── kill / refresh ───────────────────────────────────────────────────────────
    def kill_server(self):
        adb_cmd = self._find_adb()
        if not adb_cmd:
            messagebox.showerror("ADB Missing", "ADB not found.")
            return
        self.log("Killing ADB server...")
        self.kill_btn.config(state=tk.DISABLED, text="Killing...")
        threading.Thread(target=self._kill_thread, args=(adb_cmd,), daemon=True).start()

    def _kill_thread(self, adb_cmd):
        try:
            subprocess.run([adb_cmd, "kill-server"], capture_output=True, text=True, timeout=5)
            self.log("ADB server killed.", "ok")
            self.root.after(0, lambda: self.status_bar.config(text="Server killed"))
            self.root.after(0, lambda: self.set_status(connected=False))
        except Exception as e:
            self.log(f"Kill error: {e}", "err")
        finally:
            self.root.after(0, lambda: self.kill_btn.config(state=tk.NORMAL, text="Kill ADB Server"))

    def refresh_devices(self):
        adb_cmd = self._find_adb()
        if not adb_cmd:
            messagebox.showerror("ADB Missing", "ADB not found.")
            return
        self.log("Refreshing device list...")
        self.refresh_btn.config(state=tk.DISABLED, text="Refreshing...")
        threading.Thread(target=self._refresh_thread, args=(adb_cmd,), daemon=True).start()

    def _refresh_thread(self, adb_cmd):
        try:
            result = subprocess.run([adb_cmd, "devices", "-l"], capture_output=True, text=True, timeout=5)
            self.log("--- Connected devices ---")
            self.log(result.stdout.strip())
            if "device" in result.stdout:
                self.log("Your TV box might be in the list above.", "ok")
            else:
                self.log("No devices found. Make sure you're connected to the same Wi-Fi.")
        except Exception as e:
            self.log(f"Refresh error: {e}", "err")
        finally:
            self.root.after(0, lambda: self.refresh_btn.config(state=tk.NORMAL, text="Refresh Devices"))

    # ── download / extract ADB ───────────────────────────────────────────────────
    def _download_and_extract_adb(self):
        system = platform.system().lower()
        if system == "windows":
            url = "https://dl.google.com/android/repository/platform-tools-latest-windows.zip"
        elif system == "darwin":
            url = "https://dl.google.com/android/repository/platform-tools-latest-darwin.zip"
        elif system == "linux":
            url = "https://dl.google.com/android/repository/platform-tools-latest-linux.zip"
        else:
            raise Exception(f"Unsupported OS: {system}")

        self.log(f"Downloading from {url} ...")
        with tempfile.NamedTemporaryFile(delete=False, suffix=".zip") as tmp:
            tmp_path = tmp.name
            urllib.request.urlretrieve(url, tmp_path)
        self.log("Download complete. Extracting...")

        base_dir = os.path.dirname(os.path.abspath(__file__))
        extract_to = os.path.join(base_dir, "adb-bin")
        if os.path.exists(extract_to):
            shutil.rmtree(extract_to)
        os.makedirs(extract_to, exist_ok=True)

        with zipfile.ZipFile(tmp_path, 'r') as zip_ref:
            zip_ref.extractall(extract_to)
        os.unlink(tmp_path)

        platform_tools_dir = os.path.join(extract_to, "platform-tools")
        os.environ["PATH"] = platform_tools_dir + os.pathsep + os.environ.get("PATH", "")

        if os.name == 'nt':
            if messagebox.askyesno("Add to User PATH",
                                   "Do you also want to add this folder to your user PATH permanently?\n"
                                   "This will let you use 'adb' from any terminal."):
                self._add_to_user_path_windows(platform_tools_dir)

        self.log(f"ADB installed/updated to {platform_tools_dir}", "ok")
        self.log("Added to PATH for this session.")
        if os.name != 'nt':
            self.log("To make it permanent, add this line to your ~/.bashrc or ~/.zshrc:")
            self.log(f'export PATH="{platform_tools_dir}:$PATH"')
        return True

    def _add_to_user_path_windows(self, folder):
        try:
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE)
            try:
                current_path, _ = winreg.QueryValueEx(key, "PATH")
            except FileNotFoundError:
                current_path = ""
            if folder.lower() not in [p.lower() for p in current_path.split(os.pathsep)]:
                new_path = current_path + os.pathsep + folder if current_path else folder
                winreg.SetValueEx(key, "PATH", 0, winreg.REG_EXPAND_SZ, new_path)
                self.log("Added to user PATH permanently.", "ok")
                subprocess.run(["setx", "PATH", new_path], capture_output=True)
            else:
                self.log("Folder already in user PATH.")
            winreg.CloseKey(key)
        except Exception as e:
            self.log(f"Could not add to user PATH permanently: {e}", "err")

    # ── set a custom ADB path ─────────────────────────────────────────────────────
    def set_adb_path(self):
        default_name = "adb.exe" if os.name == "nt" else "adb"
        chosen = filedialog.askopenfilename(
            title="Select your adb executable",
            filetypes=([("ADB executable", "adb.exe")] if os.name == "nt"
                       else [("ADB executable", "adb")]) + [("All files", "*.*")])
        if not chosen:
            return
        if os.path.basename(chosen).lower() not in (default_name, "adb", "adb.exe"):
            if not messagebox.askyesno(
                    "Confirm",
                    f"'{os.path.basename(chosen)}' doesn't look like an adb binary.\n"
                    "Use it anyway?"):
                return
        self.user_adb_path = chosen
        self._save_config()
        self.log(f"Using custom ADB path: {chosen}", "ok")
        self.check_adb_and_capabilities()

    def _update_adb_path_label(self):
        path = self._find_adb()
        if not path:
            self.adb_path_lbl.config(text="ADB: (not found)")
        else:
            src = "custom" if path == self.user_adb_path else \
                  ("local" if path == self._get_local_adb_path() else "PATH")
            self.adb_path_lbl.config(text=f"ADB [{src}]: {path}")

    # ── install / update ─────────────────────────────────────────────────────────
    def install_adb(self):
        if self._find_adb() is not None:
            messagebox.showinfo("Already Installed", "ADB is already available.")
            return
        if not messagebox.askyesno("Install ADB",
                                   "This will download the official Android Platform-Tools (~10 MB) "
                                   "and set it up locally.\n\nContinue?"):
            return
        self.install_btn.config(state=tk.DISABLED, text="Installing...")
        self.status_bar.config(text="Installing ADB...")
        self.log("Starting ADB installation...")
        threading.Thread(target=self._install_update_thread, daemon=True).start()

    def update_adb(self):
        if self._find_adb() is None:
            messagebox.showerror("ADB Missing", "No ADB found. Please install first.")
            return
        if not messagebox.askyesno("Update ADB",
                                   f"Current version: {self.adb_version}\n\n"
                                   "This will download the latest Platform-Tools and replace the local copy.\n"
                                   "Continue?"):
            return
        self.update_btn.config(state=tk.DISABLED, text="Updating...")
        self.status_bar.config(text="Updating ADB...")
        self.log(f"Updating ADB from version {self.adb_version} to latest...")
        threading.Thread(target=self._install_update_thread, daemon=True).start()

    def _install_update_thread(self):
        try:
            self._download_and_extract_adb()
            self.root.after(0, lambda: self.status_bar.config(text="Done"))
            self.root.after(0, self.check_adb_and_capabilities)
        except Exception as e:
            self.log(f"Operation failed: {e}", "err")
            self.root.after(0, lambda: self.status_bar.config(text="Error"))
            self.root.after(0, lambda: messagebox.showerror("Error", str(e)))
        finally:
            self.root.after(0, lambda: self.install_btn.config(text="Install ADB", state=tk.NORMAL if self._find_adb() is None else tk.DISABLED))
            self.root.after(0, lambda: self.update_btn.config(text="Update ADB", state=tk.NORMAL))

    # ── pairing ──────────────────────────────────────────────────────────────────
    def pair_device(self):
        adb_cmd = self._find_adb()
        if not adb_cmd:
            messagebox.showerror("ADB Missing", "ADB not found. Please install it first.")
            return
        if not self.adb_supports_pair:
            messagebox.showerror("Unsupported", "Your ADB version does not support 'adb pair'.\nPlease update ADB.")
            return

        ip = self.ip_var.get().strip()
        port = self.pair_port_var.get().strip()
        code = self.pair_code_var.get().strip()
        if not ip or not port or not code:
            messagebox.showerror("Missing Data", "IP, Pairing Port and Code are required.")
            return
        if not port.isdigit() or not code.isdigit():
            messagebox.showerror("Invalid Input", "Port and code must be numeric.")
            return

        target = f"{ip}:{port}"
        self.log(f"Pairing with {target} (code: {code}) ...")
        self.pair_btn.config(state=tk.DISABLED)
        self.pair_connect_btn.config(state=tk.DISABLED)
        self.status_bar.config(text="Pairing...")
        threading.Thread(target=self._pair_thread, args=(adb_cmd, target, code), daemon=True).start()

    def _pair_thread(self, adb_cmd, target, code):
        try:
            result = subprocess.run([adb_cmd, "pair", target, code], capture_output=True, text=True, timeout=20)
            output = result.stdout + result.stderr
            self.log(output.strip())
            if "success" in output.lower():
                self.root.after(0, lambda: self.set_status(connected=False, paired=True))
                self.root.after(0, lambda: self.status_bar.config(text="Paired successfully"))
                self.root.after(0, lambda: messagebox.showinfo("Pairing", "Pairing succeeded! You can now connect."))
                self.root.after(0, lambda: self.pair_connect_btn.config(state=tk.NORMAL))
            else:
                self.root.after(0, lambda: self.set_status(connected=False, paired=False))
                self.root.after(0, lambda: self.status_bar.config(text="Pairing failed"))
                self.root.after(0, lambda: messagebox.showerror("Pairing Failed", "Check IP, port and code."))
        except subprocess.TimeoutExpired:
            self.log("Pairing timed out.", "err")
            self.root.after(0, lambda: self.set_status(connected=False, paired=False))
            self.root.after(0, lambda: self.status_bar.config(text="Timeout"))
        except Exception as e:
            self.log(f"Pairing error: {e}", "err")
            self.root.after(0, lambda: self.set_status(connected=False, paired=False))
            self.root.after(0, lambda: self.status_bar.config(text="Error"))
        finally:
            self.root.after(0, lambda: self.pair_btn.config(state=tk.NORMAL if self.pair_status_var.get() != "Paired" else tk.DISABLED))
            self.root.after(0, lambda: self.pair_connect_btn.config(state=tk.NORMAL if self.pair_status_var.get() == "Paired" else tk.DISABLED))

    # ── connect ──────────────────────────────────────────────────────────────────
    def connect_adb(self):
        adb_cmd = self._find_adb()
        if not adb_cmd:
            messagebox.showerror("ADB Missing", "ADB not found. Please install it first.")
            return

        ip = self.ip_var.get().strip()
        port = self.connect_port_var.get().strip()
        if not ip or not port:
            messagebox.showerror("Error", "IP and Connect Port are required.")
            return
        if not port.isdigit():
            messagebox.showerror("Error", "Port must be numeric.")
            return

        target = f"{ip}:{port}"
        self.log(f"Connecting to {target} ...")
        self.connect_btn.config(state=tk.DISABLED)
        self.pair_connect_btn.config(state=tk.DISABLED)
        self.status_bar.config(text="Connecting...")
        threading.Thread(target=self._connect_thread, args=(adb_cmd, target), daemon=True).start()

    def _connect_thread(self, adb_cmd, target):
        try:
            result = subprocess.run([adb_cmd, "connect", target], capture_output=True, text=True, timeout=20)
            output = result.stdout + result.stderr
            self.log(output.strip())
            if "connected" in output.lower() or "already connected" in output.lower():
                self.current_device = target
                self.root.after(0, lambda: self.set_status(connected=True))
                self.root.after(0, lambda: self.status_bar.config(text="Connected"))
            else:
                self.root.after(0, lambda: self.set_status(connected=False))
                self.root.after(0, lambda: self.status_bar.config(text="Connection failed"))
                self.log("Make sure you're using the correct Connect Port (not the Pairing Port).")
        except subprocess.TimeoutExpired:
            self.log("Connect timed out – device may be unreachable or port wrong.", "err")
            self.root.after(0, lambda: self.set_status(connected=False))
            self.root.after(0, lambda: self.status_bar.config(text="Timeout"))
        except Exception as e:
            self.log(f"Connect error: {e}", "err")
            self.root.after(0, lambda: self.set_status(connected=False))
            self.root.after(0, lambda: self.status_bar.config(text="Error"))
        finally:
            self.root.after(0, lambda: self.connect_btn.config(state=tk.NORMAL if self.status_var.get() == "Not connected" else tk.DISABLED))
            self.root.after(0, lambda: self.pair_connect_btn.config(state=tk.NORMAL if self.status_var.get() == "Not connected" and self.pair_status_var.get() == "Paired" else tk.DISABLED))

    # ── combined pair & connect ──────────────────────────────────────────────────
    def pair_and_connect(self):
        if not self.adb_supports_pair:
            messagebox.showerror("Unsupported", "Your ADB version does not support pairing.\nPlease update ADB.")
            return
        self.log("Starting Pair & Connect sequence...")
        self.pair_connect_btn.config(state=tk.DISABLED)
        threading.Thread(target=self._pair_and_connect_thread, daemon=True).start()

    def _pair_and_connect_thread(self):
        adb_cmd = self._find_adb()
        if not adb_cmd:
            self.root.after(0, lambda: messagebox.showerror("ADB Missing", "ADB not found."))
            self.root.after(0, lambda: self.pair_connect_btn.config(state=tk.NORMAL))
            return

        ip = self.ip_var.get().strip()
        pair_port = self.pair_port_var.get().strip()
        code = self.pair_code_var.get().strip()
        connect_port = self.connect_port_var.get().strip()

        if not ip or not pair_port or not code or not connect_port:
            self.root.after(0, lambda: messagebox.showerror("Missing Data", "All fields must be filled."))
            self.root.after(0, lambda: self.pair_connect_btn.config(state=tk.NORMAL))
            return

        pair_target = f"{ip}:{pair_port}"
        self.log(f"Pairing with {pair_target} ...")
        try:
            result = subprocess.run([adb_cmd, "pair", pair_target, code], capture_output=True, text=True, timeout=20)
            output = result.stdout + result.stderr
            self.log(output.strip())
            if "success" not in output.lower():
                self.log("Pairing failed – aborting connect.", "err")
                self.root.after(0, lambda: self.set_status(connected=False, paired=False))
                self.root.after(0, lambda: self.status_bar.config(text="Pairing failed"))
                self.root.after(0, lambda: messagebox.showerror("Pairing Failed", "Check IP, port and code."))
                self.root.after(0, lambda: self.pair_connect_btn.config(state=tk.NORMAL))
                return
            else:
                self.root.after(0, lambda: self.set_status(connected=False, paired=True))
                self.root.after(0, lambda: self.status_bar.config(text="Paired – connecting..."))
                self.log("Pairing succeeded. Now connecting...", "ok")
        except Exception as e:
            self.log(f"Pairing error: {e}", "err")
            self.root.after(0, lambda: self.pair_connect_btn.config(state=tk.NORMAL))
            return

        connect_target = f"{ip}:{connect_port}"
        self.log(f"Connecting to {connect_target} ...")
        try:
            result = subprocess.run([adb_cmd, "connect", connect_target], capture_output=True, text=True, timeout=20)
            output = result.stdout + result.stderr
            self.log(output.strip())
            if "connected" in output.lower() or "already connected" in output.lower():
                self.current_device = connect_target
                self.root.after(0, lambda: self.set_status(connected=True))
                self.root.after(0, lambda: self.status_bar.config(text="Connected"))
                self.root.after(0, lambda: messagebox.showinfo("Success", "Connected! Click 'Start Shell' to open the terminal."))
            else:
                self.root.after(0, lambda: self.set_status(connected=False))
                self.root.after(0, lambda: self.status_bar.config(text="Connection failed"))
                self.log("Make sure you're using the correct Connect Port.")
        except Exception as e:
            self.log(f"Connect error: {e}", "err")
            self.root.after(0, lambda: self.set_status(connected=False))
            self.root.after(0, lambda: self.status_bar.config(text="Error"))
        finally:
            self.root.after(0, lambda: self.pair_connect_btn.config(state=tk.NORMAL if self.status_var.get() == "Not connected" else tk.DISABLED))

    # ── disconnect ───────────────────────────────────────────────────────────────
    def disconnect_adb(self):
        adb_cmd = self._find_adb()
        if not adb_cmd:
            messagebox.showerror("ADB Missing", "ADB not found.")
            return
        self.terminal.stop()
        ip = self.ip_var.get().strip()
        port = self.connect_port_var.get().strip()
        target = f"{ip}:{port}" if port else ip
        self.log(f"Disconnecting from {target} ...")
        self.disconnect_btn.config(state=tk.DISABLED)
        self.status_bar.config(text="Disconnecting...")
        threading.Thread(target=self._disconnect_thread, args=(adb_cmd, target), daemon=True).start()

    def _disconnect_thread(self, adb_cmd, target):
        try:
            result = subprocess.run([adb_cmd, "disconnect", target], capture_output=True, text=True, timeout=5)
            output = result.stdout + result.stderr
            self.log(output.strip())
            self.current_device = None
            self.root.after(0, lambda: self.set_status(connected=False))
            self.root.after(0, lambda: self.status_bar.config(text="Disconnected"))
        except Exception as e:
            self.log(f"Disconnect error: {e}", "err")
            self.root.after(0, lambda: self.status_bar.config(text="Disconnect error"))
            self.root.after(0, lambda: self.disconnect_btn.config(state=tk.NORMAL))
        finally:
            self.root.after(0, lambda: self.disconnect_btn.config(state=tk.NORMAL if self.status_var.get() == "Connected" else tk.DISABLED))


def main():
    root = tk.Tk()
    app = AdbWiFiGUI(root)
    # User declined the disclaimer (or window was destroyed during init).
    try:
        if not root.winfo_exists():
            return
    except tk.TclError:
        return

    def on_close():
        try:
            app._save_config()
        except Exception:
            pass
        try:
            app.terminal.stop()
        except Exception:
            pass
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
