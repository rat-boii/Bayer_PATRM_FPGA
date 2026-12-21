"""PATRM ZedBoard presentation app. Run with python scripts/demo/jtag_demo_gui.py."""
import csv
import ipaddress
import re
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, ttk

import numpy as np
from PIL import Image, ImageOps, ImageTk

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from model import patrm, regs
from model.gen_images import rgb_to_rggb
from model.gen_transforms import load as load_transforms
from scripts.board import run_job
from scripts.eth import eth_link as eth
from scripts.eth.video_stream import IMAGE_EXT, Streamer, preview_rgb, transform_list, verify_frame

MODES = {"Grayscale": "gray", "Bayer A": "bayer_a"}
LINKS = {"JTAG": "jtag", "Ethernet": "eth"}
ENGINES = ("FPGA", "ARM")
TRANSFORMS = {
    "Rotate 15 deg" if t["name"] == "rot15" else
    "Rotate 37 deg" if t["name"] == "rot37" else
    "Identity" if t["name"] == "identity" else t["name"]: t["name"]
    for t in load_transforms()
}
BUNDLES = {
    "JTAG": {"Standard (no OLED)": "rev_d", "JTAG with OLED": "rev_d_oled"},
    "Ethernet": {"Standard (no OLED)": "rev_d", "Ethernet with OLED": "rev_d_eth_oled"},
}
CUSTOM_FILES = "Custom Files"
ARTIFACTS = ROOT / "results" / "hw" / "bayer_a"
PLAYBACK_LOG = ROOT / "build" / "playback_fpga_fps.csv"
FILE_TYPES = [("Images", "*.png *.jpg *.jpeg *.bmp"), ("All files", "*.*")]
BACKGROUND = "#eef3f6"
LINE = "#ccd8df"
FIELD = "#f4f7f9"
WHITE = "#ffffff"
INK = "#172d3f"
MUTED = "#4d6070"
ACCENT = "#096e63"
PASS_BG = "#e3f4ec"
PASS_FG = "#146245"
FAIL_BG = "#fceae9"
FAIL_FG = "#972d28"


@dataclass(frozen=True)
class Frame:
    pixels: bytes
    width: int
    height: int
    mode: str


@dataclass(frozen=True)
class EngineTiming:
    cycles: int
    seconds: float


@dataclass(frozen=True)
class JobResult:
    expected: bytes
    output: bytes
    timing: EngineTiming | None
    passed: bool
    log: str


@dataclass(frozen=True)
class PlaybackFrame:
    number: int
    source: Frame
    output: bytes
    cycles: int
    fps: float


def cycle_label(engine, cycles):
    estimate = "~" if engine == "ARM" else ""
    return f"{estimate}{cycles:,} {engine} cycles"


def engine_timing(engine, result):
    if engine == "FPGA":
        cycles = result["cycles"]
        if cycles <= 0:
            raise RuntimeError("The job returned no valid FPGA cycle count.")
        return EngineTiming(cycles, cycles / run_job.RF.PL_CLOCK_HZ)

    if not result["flags"] & run_job.J.JOB_FLAG_SW or any(
            result[k] for k in ("status", "cycles", "bytes_rd", "bytes_wr")):
        raise RuntimeError("The board did not run the ARM baseline. Load a PATRM ELF with ARM support.")
    ns, timer_hz = result["engine_ns_avg"], result["timer_hz"]
    if not 0 < ns < 0xFFFFFFFF or timer_hz <= 0:
        raise RuntimeError("The job returned no valid ARM transform time.")
    seconds = ns / 1e9
    # The Zynq-7000 Cortex-A9 global timer runs at half the CPU clock (UG585).
    return EngineTiming(round(seconds * 2 * timer_hz), seconds)


def check_frame_size(width, height, mode):
    patrm.check_size(width, height, "gray" if mode == "gray" else "bayer")
    if max(width, height) > regs.MAX_SIZE:
        raise ValueError(f"Width and height must be at most {regs.MAX_SIZE}.")


def prepare_image(image, width, height, mode):
    check_frame_size(width, height, mode)
    resized = ImageOps.fit(image.convert("L" if mode == "gray" else "RGB"), (width, height))
    data = resized.tobytes() if mode == "gray" else rgb_to_rggb(np.asarray(resized)).tobytes()
    return Frame(data, width, height, mode)


def frame_image(data, frame):
    pixels = np.frombuffer(data, dtype=np.uint8).reshape(frame.height, frame.width)
    if frame.mode == "bayer_a":
        pixels = preview_rgb(pixels)
    return Image.fromarray(pixels)


def program_board(link, ip, bit, init, elf):
    for path, suffix in ((bit, ".bit"), (init, ".tcl"), (elf, ".elf")):
        if not path.is_file() or path.suffix.lower() != suffix:
            raise ValueError(f"Select an existing {suffix} file: {path}")
    args = ["--bit", bit, "--init", init, "--elf", elf]
    if link == "eth":
        args.append("--check-mdio")
    log = eth.run_xsdb(ROOT / "scripts/board/load_run.tcl", args)
    if "load_run: DONE" not in log.splitlines():
        raise RuntimeError(log or "XSDB did not confirm that the FPGA and ELF were loaded.")
    if link == "eth":
        try:
            wait = eth.wait_ready(ip)
        except eth.LinkError as error:
            raise RuntimeError(f"{log.rstrip()}\n{error}") from error
        log += f"\nEthernet job service ready at {ip} after {wait:.1f} s.\n"
    return log


def run_frame(frame, transform, link, ip, engine="FPGA"):
    # Reuse the CLI in a child process with its own output directory. A failed
    # run cannot pick up a prior output, and no demo images are left in the repo.
    # The Windows XSDB launcher uses delayed expansion, which strips ! from
    # some Windows temporary paths. Keep the scratch directory under build/.
    scratch = ROOT / "build"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="patrm-demo-", dir=scratch) as temp:
        folder = Path(temp)
        raw = folder / "input.raw"
        raw.write_bytes(frame.pixels)
        args = [sys.executable, str(Path(__file__).resolve()), "--board-worker", str(folder),
                str(raw), transform, str(frame.width), str(frame.height),
                "--rev", "d", "--mode", frame.mode, "--link", link]
        software = engine == "ARM"
        if software:
            args.append("--sw")
        if link == "eth":
            args += ["--ip", ip]
        proc = subprocess.run(args, cwd=ROOT, capture_output=True, text=True,
                              errors="replace", timeout=180,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        log = proc.stdout + proc.stderr
        lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        outcome = lines[-1] if lines else ""
        if not ((proc.returncode == 0 and outcome == "JOB PASS") or
                (proc.returncode == 1 and outcome.startswith("JOB FAIL:"))):
            raise RuntimeError(log.strip() or f"Board runner exited with code {proc.returncode}.")
        prefix = run_job.run_prefix(software, link, frame.mode)
        output_dir = folder / f"{prefix}_input_{transform}_{frame.width}x{frame.height}"
        expected = (output_dir / "expected.raw").read_bytes()
        output = (output_dir / "output.raw").read_bytes()
        if len(expected) != len(frame.pixels) or len(output) != len(frame.pixels):
            raise RuntimeError("Readback or reference has the wrong size.")
        result = run_job.J.decode_result((output_dir / "result.bin").read_bytes())
        passed = proc.returncode == 0
        timing = engine_timing(engine, result) if passed else None
        return JobResult(expected, output, timing, passed, log)


def prepare_folder(files, dimensions, mode, pause, progress):
    scratch = ROOT / "build"
    scratch.mkdir(exist_ok=True)
    begin = time.perf_counter()
    # Store packed raw frames on disk so large folders do not fill RAM.
    data = tempfile.TemporaryFile(mode="w+b", dir=scratch)
    try:
        for number, file in enumerate(files, 1):
            if pause.is_set():
                break
            try:
                with Image.open(file) as image:
                    frame = prepare_image(ImageOps.exif_transpose(image), *dimensions, mode)
                data.write(frame.pixels)
            except (OSError, ValueError) as error:
                raise RuntimeError(f"Could not prepare {file.name}: {error}") from error
            progress.append(number)
        if not pause.is_set():
            data.flush()
            return data, time.perf_counter() - begin
    except BaseException:
        data.close()
        raise
    data.close()
    return None


def play_frames(files, data, start, count, dimensions, mode, transform, board, pause, latest, engine="FPGA"):
    width, height = dimensions
    link, ip = board
    stream_mode = "gray" if mode == "gray" else "bayer"
    recent_seconds = deque(maxlen=12)
    matched = 0
    total_cycles = 0
    total_seconds = 0.0
    streamer = None
    frame_bytes = width * height
    data.seek(start * frame_bytes)
    try:
        if link == "eth" and not pause.is_set():
            b = transform_list(transform, 1, width, height, mode=stream_mode)[0]
            streamer = Streamer(width, height, engine=engine.lower(), ip=ip, mode=stream_mode)

        for index in range(start, start + count):
            if pause.is_set():
                break
            file = files[index]
            pixels = data.read(frame_bytes)
            if len(pixels) != frame_bytes:
                raise RuntimeError(f"Prepared data is incomplete for {file.name}. Prepare the folder again.")
            frame = Frame(pixels, width, height, mode)
            if streamer is None:
                result = run_frame(frame, transform, link, ip, engine=engine)
                if not result.passed:
                    raise RuntimeError(f"Playback failed on {file.name}.\n{result.log or 'JOB FAIL'}")
                output, timing = result.output, result.timing
            else:
                samples = np.frombuffer(frame.pixels, dtype=np.uint8).reshape(height, width)
                pixels, result, _ = streamer.frame(samples, b)
                output = pixels.tobytes()
                _, differing = verify_frame(index, frame.pixels, width, height, b, output, stream_mode)
                if differing:
                    raise RuntimeError(f"Playback failed on {file.name}.\nJOB FAIL: {differing:,} differing bytes")
                timing = engine_timing(engine, result)
            recent_seconds.append(timing.seconds)
            fps = len(recent_seconds) / sum(recent_seconds)
            latest.append(PlaybackFrame(index + 1, frame, output, timing.cycles, fps))
            matched += 1
            total_cycles += timing.cycles
            total_seconds += timing.seconds
        return matched, total_cycles, total_seconds
    finally:
        if streamer is not None:
            streamer.close()


class Preview(ttk.Frame):
    def __init__(self, parent, title):
        super().__init__(parent, style="Card.TFrame", padding=10)
        self.title = ttk.Label(self, text=title, style="CardTitle.TLabel")
        self.title.pack(anchor="w")
        self.image = None
        self.photo = None
        self.surface = tk.Label(self, bg=FIELD, fg=MUTED, text="", width=1, height=1,
                                font=("Segoe UI", 10), bd=0)
        self.surface.pack(fill="both", expand=True, pady=(8, 0))
        self.surface.bind("<Configure>", self._draw)

    def _draw(self, _event=None):
        if self.image is None or self.surface.winfo_width() < 4 or self.surface.winfo_height() < 4:
            return
        bounds = (self.surface.winfo_width() - 4, self.surface.winfo_height() - 4)
        self.photo = ImageTk.PhotoImage(ImageOps.contain(self.image, bounds))
        self.surface.configure(image=self.photo, text="")

    def show(self, image=None, placeholder=""):
        self.image = image
        if image is None:
            self.photo = None
            self.surface.configure(image="", text=placeholder)
        else:
            self._draw()


class Demo:
    def __init__(self, root):
        self.root = root
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.future = None
        self.finished = None
        self.board = None
        self.original = None
        self.prepared = None
        self.result = None
        self.verified = False
        self.playback_files = ()
        self.playback_index = 0
        self.playback_active = False
        self.playback_preparing = False
        self.prepared_playback = None
        self.preparation_progress = deque(maxlen=1)
        self.pause_playback = threading.Event()
        self.latest_frame = deque(maxlen=1)
        self.controls = {}
        self.entries = []
        self.status = tk.StringVar(value="Select matching build files, or use a board already launched in Vitis.")
        self.board_status = tk.StringVar(value="Board idle")
        self.single_status = tk.StringVar(value="Choose an image to begin.")
        self.link = tk.StringVar(value="JTAG")
        self.engine = tk.StringVar(value="FPGA")
        self.bundle = tk.StringVar(value="JTAG with OLED")
        self.ip = tk.StringVar(value=eth.BOARD_IP)
        self.paths = {key: tk.StringVar() for key in ("Bitstream", "PS initialization", "ARM ELF")}
        self.image_path = tk.StringVar(value="No image selected")
        self.mode = tk.StringVar(value="Grayscale")
        self.transform = tk.StringVar(value="Rotate 15 deg")
        self.width, self.height = tk.StringVar(value="128"), tk.StringVar(value="96")
        self.playback_folder = tk.StringVar(value="No folder selected")
        self.playback_status = tk.StringVar(value="Choose a folder of numbered JPG or PNG frames.")
        self.playback_fps = tk.StringVar(value="FPGA FPS: --")
        self.playback_mode = tk.StringVar(value="Grayscale")
        self.playback_transform = tk.StringVar(value="Rotate 15 deg")
        self.playback_width, self.playback_height = tk.StringVar(value="128"), tk.StringVar(value="96")
        self._layout()
        self._select_bundle()
        for value in (self.mode, self.width, self.height):
            value.trace_add("write", self._invalidate_input)
        self.transform.trace_add("write", self._invalidate_result)
        self.engine.trace_add("write", self._select_engine)
        for value in (self.ip, *self.paths.values()):
            value.trace_add("write", self._invalidate_board)
        self.ip.trace_add("write", lambda *_: self._refresh())
        for value in (self.playback_mode, self.playback_width, self.playback_height):
            value.trace_add("write", self._invalidate_playback_inputs)
        self.playback_transform.trace_add("write", self._reset_playback)
        self._refresh()
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        self.root.after(12, self._tick)

    def _layout(self):
        self.root.title("PATRM | ZedBoard Demo")
        width = min(1120, self.root.winfo_screenwidth() - 48)
        height = min(790, self.root.winfo_screenheight() - 88)
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(795, 565)
        self.root.configure(bg=BACKGROUND)
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(".", font=("Segoe UI", 10))
        style.configure("TFrame", background=BACKGROUND)
        style.configure("TLabel", background=BACKGROUND, foreground=INK)
        style.configure("Card.TFrame", background=WHITE)
        style.configure("Card.TLabel", background=WHITE, foreground=INK)
        style.configure("CardTitle.TLabel", background=WHITE, foreground=INK,
                        font=("Segoe UI Semibold", 12))
        style.configure("CardCaption.TLabel", background=WHITE, foreground=MUTED)
        style.configure("TButton", background=WHITE, foreground=INK, bordercolor=LINE,
                        lightcolor=WHITE, darkcolor=WHITE, padding=(10, 5))
        style.map("TButton", background=[("disabled", FIELD), ("active", "#e5eef3")],
                  foreground=[("disabled", "#788996")],
                  bordercolor=[("focus", ACCENT), ("active", "#9eb1bd")])
        style.configure("Accent.TButton", background=ACCENT, foreground=WHITE, bordercolor=ACCENT,
                        lightcolor=ACCENT, darkcolor=ACCENT, padding=(10, 5))
        style.map("Accent.TButton", background=[("disabled", FIELD), ("active", "#07594f")],
                  foreground=[("disabled", "#788996")],
                  bordercolor=[("disabled", LINE), ("focus", "#073f39")])
        for field in ("TEntry", "TCombobox"):
            style.configure(field, fieldbackground=WHITE, foreground=INK,
                            bordercolor=LINE, lightcolor=WHITE, darkcolor=WHITE, padding=3)
            style.map(field, fieldbackground=[("disabled", FIELD), ("readonly", WHITE)],
                      bordercolor=[("focus", ACCENT)], foreground=[("disabled", "#788996")])
        style.configure("TCombobox", selectbackground=WHITE, selectforeground=INK,
                        background=FIELD, arrowcolor=MUTED)
        style.configure("TNotebook", background=BACKGROUND, borderwidth=0, tabmargins=(0, 0, 0, 0))
        style.configure("TNotebook.Tab", background="#dfe8ee", foreground=MUTED,
                        bordercolor=LINE, padding=(15, 7), font=("Segoe UI Semibold", 10))
        style.map("TNotebook.Tab", background=[("selected", WHITE), ("active", FIELD)],
                  foreground=[("selected", ACCENT)], expand=[("selected", (0, 0, 0, 0))])
        style.configure("Status.TLabel", foreground=MUTED)
        header = tk.Frame(self.root, bg=INK, padx=18, pady=10)
        header.pack(fill="x")
        tk.Label(header, text="PATRM Board Demo", bg=INK, fg=WHITE,
                 font=("Segoe UI Semibold", 19)).pack(side="left")
        tk.Label(header, text="ZedBoard", bg=INK, fg="#bdd5df",
                 font=("Segoe UI", 10)).pack(side="right")
        body = ttk.Frame(self.root, padding=(14, 10))
        body.pack(fill="both", expand=True)
        self._board_panel(body)
        tabs = ttk.Notebook(body)
        tabs.pack(fill="both", expand=True, pady=(9, 0))
        single = ttk.Frame(tabs, padding=10, style="Card.TFrame")
        tabs.add(single, text="Single Image")
        self._single_panel(single)
        playback = ttk.Frame(tabs, padding=10, style="Card.TFrame")
        tabs.add(playback, text="Playback")
        self._playback_panel(playback)
        logs = ttk.Frame(tabs, padding=10)
        tabs.add(logs, text="Operation Log")
        log_scroll = ttk.Scrollbar(logs)
        log_scroll.pack(side="right", fill="y")
        self.log = tk.Text(logs, height=6, wrap="word", font=("Consolas", 9),
                           background=WHITE, foreground=INK, state="disabled",
                           yscrollcommand=log_scroll.set, bd=0, padx=9, pady=6)
        self.log.pack(fill="both", expand=True)
        log_scroll.configure(command=self.log.yview)
        ttk.Label(body, textvariable=self.status, style="Status.TLabel", wraplength=830).pack(
            anchor="w", pady=(7, 0))

    def _style_feedback(self, *_):
        text = self.single_status.get()
        if text.startswith("JOB PASS"):
            bg, fg = PASS_BG, PASS_FG
        elif text.startswith("JOB FAIL"):
            bg, fg = FAIL_BG, FAIL_FG
        else:
            bg, fg = FIELD, MUTED
        self.single_feedback.configure(bg=bg, fg=fg)

    def _button(self, parent, key, text, action, primary=False):
        widget = ttk.Button(parent, text=text, command=action,
                            style="Accent.TButton" if primary else "TButton")
        self.controls[key] = widget
        return widget

    def _combo(self, parent, variable, values, width, callback=None):
        widget = ttk.Combobox(parent, textvariable=variable, values=tuple(values),
                              width=width, state="readonly")
        self.entries.append((widget, "readonly"))
        if callback:
            widget.bind("<<ComboboxSelected>>", callback)
        return widget

    def _entry(self, parent, variable, width=None):
        widget = ttk.Entry(parent, textvariable=variable, width=width)
        self.entries.append((widget, "normal"))
        return widget

    def _board_panel(self, body):
        box = ttk.Frame(body, style="Card.TFrame", padding=(11, 8))
        box.pack(fill="x")
        box.columnconfigure(1, weight=1)
        header = ttk.Frame(box, style="Card.TFrame")
        header.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 7))
        ttk.Label(header, text="Board setup", style="CardTitle.TLabel").pack(side="left")
        self.board_badge = tk.Label(header, textvariable=self.board_status, bg=FIELD, fg=MUTED,
                                    font=("Segoe UI Semibold", 9), padx=9, pady=3)
        self.board_badge.pack(side="right")
        row = ttk.Frame(box, style="Card.TFrame")
        row.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(0, 5))
        ttk.Label(row, text="Connection", style="Card.TLabel").pack(side="left", padx=(0, 5))
        self._combo(row, self.link, LINKS, 10, self._select_link).pack(side="left", padx=(0, 14))
        ttk.Label(row, text="Board IP", style="Card.TLabel").pack(side="left", padx=(0, 5))
        self.ip_entry = self._entry(row, self.ip, 16)
        self.ip_entry.pack(side="left", padx=(0, 14))
        ttk.Label(row, text="Build preset", style="Card.TLabel").pack(side="left", padx=(0, 5))
        self.bundle_combo = self._combo(
            row, self.bundle, (*BUNDLES[self.link.get()], CUSTOM_FILES), 20, self._select_bundle)
        self.bundle_combo.pack(side="left", padx=(0, 14))
        ttk.Label(row, text="Engine", style="Card.TLabel").pack(side="left", padx=(0, 5))
        self._combo(row, self.engine, ENGINES, 7).pack(side="left")
        for number, (key, suffix) in enumerate(
                (("Bitstream", ".bit"), ("PS initialization", ".tcl"), ("ARM ELF", ".elf")), 2):
            ttk.Label(box, text=key, style="Card.TLabel").grid(row=number, column=0, sticky="w", padx=(0, 8))
            self._entry(box, self.paths[key]).grid(row=number, column=1, sticky="ew", pady=2)
            self._button(box, key, f"Browse {suffix}",
                         lambda k=key, s=suffix: self._browse_build(k, s)).grid(
                             row=number, column=2, sticky="ew", padx=(7, 0))
        actions = ttk.Frame(box, style="Card.TFrame")
        actions.grid(row=5, column=1, columnspan=2, sticky="w", pady=(5, 1))
        self._button(actions, "program", "Program Board", self._program, True).pack(side="left", padx=(0, 7))
        self._button(actions, "reuse", "Use Running Board", self._reuse).pack(side="left")

    def _single_panel(self, parent):
        row = ttk.Frame(parent, style="Card.TFrame")
        row.pack(fill="x", pady=(0, 7))
        self._button(row, "image", "Browse Image...", self._browse_image).pack(side="left", padx=(0, 8))
        ttk.Label(row, textvariable=self.image_path, style="CardCaption.TLabel").pack(side="left")
        settings = ttk.Frame(parent, style="Card.TFrame")
        settings.pack(fill="x", pady=(0, 7))
        ttk.Label(settings, text="Mode", style="Card.TLabel").pack(side="left", padx=(0, 5))
        self.single_mode_combo = self._combo(settings, self.mode, MODES, 12)
        self.single_mode_combo.pack(side="left", padx=(0, 12))
        ttk.Label(settings, text="Image size", style="Card.TLabel").pack(side="left", padx=(0, 5))
        self._entry(settings, self.width, 6).pack(side="left")
        ttk.Label(settings, text="x", style="CardCaption.TLabel").pack(side="left", padx=5)
        self._entry(settings, self.height, 6).pack(side="left", padx=(0, 12))
        ttk.Label(settings, text="Transform", style="Card.TLabel").pack(side="left", padx=(0, 5))
        self._combo(settings, self.transform, TRANSFORMS, 17).pack(side="left")
        actions = ttk.Frame(parent, style="Card.TFrame")
        actions.pack(fill="x", pady=(0, 7))
        for key, label, action in (
                ("prepare", "Prepare Input", self._prepare),
                ("run", "Run One Frame", self._run),
                ("verify", "Verify Output", self._verify),
                ("save", "Save Output As...", self._save)):
            self._button(actions, key, label, action, key == "run").pack(side="left", padx=(0, 7))
        self.single_feedback = tk.Label(parent, textvariable=self.single_status, anchor="w",
                                        bg=FIELD, fg=MUTED, padx=10, pady=6,
                                        font=("Segoe UI Semibold", 10))
        self.single_feedback.pack(fill="x", pady=(0, 7))
        self.single_status.trace_add("write", self._style_feedback)
        self.single_views = self._previews(parent, ("Input", "Expected", "FPGA Output"))
        for view, hint in zip(self.single_views, ("Browse for an image", "Verify the output", "Run a frame")):
            view.show(placeholder=hint)

    def _playback_panel(self, parent):
        row = ttk.Frame(parent, style="Card.TFrame")
        row.pack(fill="x", pady=(0, 7))
        self._button(row, "frames", "Browse Frame Folder...", self._browse_frames).pack(side="left", padx=(0, 8))
        ttk.Label(row, textvariable=self.playback_folder, style="CardCaption.TLabel").pack(side="left")

        settings = ttk.Frame(parent, style="Card.TFrame")
        settings.pack(fill="x", pady=(0, 7))
        ttk.Label(settings, text="Mode", style="Card.TLabel").pack(side="left", padx=(0, 5))
        self.playback_mode_combo = self._combo(settings, self.playback_mode, MODES, 12)
        self.playback_mode_combo.pack(side="left", padx=(0, 12))
        ttk.Label(settings, text="Frame size", style="Card.TLabel").pack(side="left", padx=(0, 5))
        self._entry(settings, self.playback_width, 6).pack(side="left")
        ttk.Label(settings, text="x", style="CardCaption.TLabel").pack(side="left", padx=5)
        self._entry(settings, self.playback_height, 6).pack(side="left", padx=(0, 12))
        ttk.Label(settings, text="Transform", style="Card.TLabel").pack(side="left", padx=(0, 5))
        self._combo(settings, self.playback_transform, TRANSFORMS, 17).pack(side="left")

        actions = ttk.Frame(parent, style="Card.TFrame")
        actions.pack(fill="x", pady=(0, 7))
        self._button(actions, "prepare_folder", "Prepare Folder", self._prepare_playback).pack(
            side="left", padx=(0, 7))
        self._button(actions, "play", "Play", lambda: self._play(False), True).pack(side="left", padx=(0, 7))
        self._button(actions, "pause", "Pause", self._pause).pack(side="left", padx=(0, 7))
        self._button(actions, "next", "Next Frame", lambda: self._play(True)).pack(side="left")
        tk.Label(actions, textvariable=self.playback_fps, bg=FIELD, fg=ACCENT,
                 padx=10, pady=6, font=("Segoe UI Semibold", 10)).pack(side="right")
        ttk.Label(parent, textvariable=self.playback_status, style="CardCaption.TLabel").pack(
            anchor="w", pady=(0, 7))
        self.playback_views = self._previews(parent, ("Input Frame", "FPGA Output Frame"))
        for view in self.playback_views:
            view.show(placeholder="Waiting for a frame")

    def _previews(self, parent, labels):
        row = ttk.Frame(parent, style="Card.TFrame")
        row.pack(fill="both", expand=True)
        row.rowconfigure(0, weight=1)
        views = []
        for index, label in enumerate(labels):
            row.columnconfigure(index, weight=1, uniform="preview")
            view = Preview(row, label)
            view.grid(row=0, column=index, sticky="nsew", padx=(0, 7 if index < len(labels) - 1 else 0))
            views.append(view)
        return views

    def _select_bundle(self, _event=None):
        preset = self.bundle.get()
        if preset == CUSTOM_FILES:
            for path in self.paths.values():
                path.set("")
            self.status.set("Browse for the bitstream, PS initialization script, and matching ARM ELF.")
        else:
            folder = ARTIFACTS / BUNDLES[self.link.get()][preset]
            executable = "patrm_eth.elf" if self.link.get() == "Ethernet" else "patrm_app.elf"
            for key, filename in zip(self.paths, ("patrm_bayer_a.bit", "ps7_init.tcl", executable)):
                self.paths[key].set(str(folder / filename))
            self.status.set("Review the build files, then program the board or use a running board.")
        self._invalidate_board()

    def _select_link(self, _event=None):
        self.bundle_combo.configure(values=(*BUNDLES[self.link.get()], CUSTOM_FILES))
        if self.bundle.get() == CUSTOM_FILES:
            required_elf = "patrm_eth.elf" if self.link.get() == "Ethernet" else "patrm_app.elf"
            self.status.set(f"Custom files kept. Use the {required_elf} build for this connection.")
            self._invalidate_board()
        else:
            # Default to the tested Ethernet release, or the OLED-enabled JTAG release.
            self.bundle.set("Standard (no OLED)" if self.link.get() == "Ethernet" else "JTAG with OLED")
            self._select_bundle()

    def _select_engine(self, *_):
        engine = self.engine.get()
        modes = ("Grayscale",) if engine == "ARM" else tuple(MODES)
        self.single_mode_combo.configure(values=modes)
        self.playback_mode_combo.configure(values=modes)
        self.single_views[2].title.configure(text=f"{engine} Output")
        self.playback_views[1].title.configure(text=f"{engine} Output Frame")
        if self.mode.get() not in modes:
            self.mode.set("Grayscale")
        else:
            self._invalidate_result()
        if self.playback_mode.get() not in modes:
            self.playback_mode.set("Grayscale")
        else:
            self._reset_playback()
        self.status.set("ARM selected. The software baseline supports grayscale images." if engine == "ARM"
                        else "FPGA selected. Choose Grayscale or Bayer A.")

    def _config(self):
        link = LINKS[self.link.get()]
        ip = str(ipaddress.IPv4Address(self.ip.get().strip())) if link == "eth" else ""
        return link, ip

    def _invalidate_board(self, *_):
        self.board = None
        self.board_status.set("Board idle")
        self.board_badge.configure(bg=FIELD, fg=MUTED)
        self._refresh()

    def _invalidate_input(self, *_):
        self.prepared = None
        if self.original is not None:
            self.single_views[0].show(self.original)
            self.single_status.set("Click Prepare Input to apply the current image settings.")
        self._invalidate_result()

    def _invalidate_result(self, *_):
        self.result = None
        self.verified = False
        if self.prepared is not None:
            self.single_status.set(f"Prepared {self.prepared.width} x {self.prepared.height} | "
                                   f"{len(self.prepared.pixels):,} bytes")
        self.single_views[1].show(placeholder="Verify the output")
        self.single_views[2].show(placeholder="Run a frame")
        self._refresh()

    def _refresh(self):
        busy = self.future is not None
        ethernet = self.link.get() == "Ethernet"
        for widget, default in self.entries:
            enabled = not busy and (widget is not self.ip_entry or ethernet)
            widget.configure(state=default if enabled else "disabled")
        enabled = {
            "program": all(path.get().strip() for path in self.paths.values()),
            "prepare": self.original is not None, "run": self.prepared is not None and self.board is not None,
            "verify": self.result is not None, "save": self.verified,
            "prepare_folder": bool(self.playback_files),
            "play": self.board is not None and bool(self.playback_files),
            "next": self.board is not None and self.playback_index < len(self.playback_files),
        }
        for key, widget in self.controls.items():
            if key == "pause":
                active = (self.playback_active or self.playback_preparing) and not self.pause_playback.is_set()
            else:
                active = not busy and enabled.get(key, True)
            widget.configure(state="normal" if active else "disabled")

    def _browse_build(self, key, suffix):
        path = filedialog.askopenfilename(parent=self.root, title=f"Select {key}",
                                          filetypes=[(suffix, f"*{suffix}"), ("All files", "*.*")])
        if path:
            self.paths[key].set(path)

    def _submit(self, message, work, finished):
        self.status.set(message)
        self.finished = finished
        self.future = self.worker.submit(work)
        self._refresh()

    def _program(self):
        config = self._config()
        paths = [Path(var.get()).expanduser().resolve() for var in self.paths.values()]
        self._invalidate_board()
        self._submit("Programming and starting the ARM application...",
                     lambda: program_board(*config, *paths),
                     lambda log: self._board_ready(config, log))

    def _reuse(self):
        config = self._config()
        self._invalidate_board()
        if config[0] == "eth":
            self._submit("Checking the running Ethernet job service...", lambda: eth.wait_ready(config[1], timeout=25),
                         lambda _: self._board_ready(config, "Connected to the Ethernet job service."))
        else:
            self._board_ready(config, "Using the app already launched on the board. The first JTAG job checks readiness.")

    def _board_ready(self, config, log):
        self.board = config
        self.board_status.set(f"{self.link.get()} board selected")
        self.board_badge.configure(bg=PASS_BG, fg=PASS_FG)
        self.status.set("Board selected. Run a single image or play a frame folder.")
        if self.playback_files and self.playback_index == 0:
            self._reset_playback()
        self._log(log)
        self._refresh()

    def _browse_image(self):
        path = filedialog.askopenfilename(parent=self.root, title="Select an input image", filetypes=FILE_TYPES)
        if path:
            with Image.open(path) as source:
                self.original = ImageOps.exif_transpose(source).convert("RGB")
            self.image_path.set(Path(path).name)
            self._invalidate_input()

    def _prepare(self):
        self._invalidate_result()
        self.prepared = None
        self.prepared = prepare_image(self.original, int(self.width.get()), int(self.height.get()),
                                      MODES[self.mode.get()])
        self.single_views[0].show(frame_image(self.prepared.pixels, self.prepared))
        self._invalidate_result()
        self.status.set("Input prepared. Click Run One Frame.")

    def _run(self):
        frame, config, transform = self.prepared, self.board, TRANSFORMS[self.transform.get()]
        self._invalidate_result()
        engine = self.engine.get()
        self.single_status.set(f"Waiting for the {engine} readback...")
        self._submit(f"Sending the image and reading the {engine} result...",
                     lambda: run_frame(frame, transform, *config, engine=engine), self._frame_ready)

    def _frame_ready(self, result):
        self.result = result
        self._log(result.log)
        self.single_views[2].show(frame_image(result.output, self.prepared))
        self.single_status.set(f"{self.engine.get()} readback received{self._single_timing_text()}")
        self.status.set("Click Verify Output to reveal the reference and the comparison.")

    def _single_timing_text(self):
        timing = self.result.timing
        if timing is None:
            return ""
        label = cycle_label(self.engine.get(), timing.cycles)
        return f" | {label} | {1 / timing.seconds:.2f} FPS"

    def _verify(self):
        frame, result = self.prepared, self.result
        output = np.frombuffer(result.output, dtype=np.uint8)
        expected = np.frombuffer(result.expected, dtype=np.uint8)
        diff = int(np.count_nonzero(output != expected))
        self.single_views[1].show(frame_image(result.expected, frame))
        self.verified = True
        verdict = "JOB PASS" if result.passed and diff == 0 else "JOB FAIL"
        self.single_status.set(f"{verdict} | {diff:,} differing bytes{self._single_timing_text()}")
        self.status.set("Output verified. Save a PNG or run another image." if verdict == "JOB PASS" else
                        "The job failed one or more checks. See Operation Log for details.")
        self._refresh()

    def _save(self):
        path = filedialog.asksaveasfilename(parent=self.root, title="Save FPGA output",
                                            defaultextension=".png", filetypes=[("PNG image", "*.png")])
        if path:
            frame_image(self.result.output, self.prepared).save(path, format="PNG")
            self.status.set(f"Saved {path}")

    def _browse_frames(self):
        folder = filedialog.askdirectory(parent=self.root, title="Choose a folder of image frames")
        if folder:
            path = Path(folder)
            files = tuple(sorted(
                (file for file in path.iterdir() if file.is_file() and file.suffix.lower() in IMAGE_EXT),
                key=lambda file: file.name.casefold()))
            if not files:
                raise ValueError("This folder contains no supported image frames.")
            self.playback_files = files
            self.playback_folder.set(f"{path.name} | {len(files):,} frames")
            self._invalidate_playback_inputs()

    def _invalidate_playback_inputs(self, *_):
        if self.prepared_playback is not None:
            self.prepared_playback.close()
            self.prepared_playback = None
        self._reset_playback()

    def _reset_playback(self, *_):
        self.playback_index = 0
        self.playback_fps.set(f"{self.engine.get()} FPS: --")
        if not self.playback_files:
            hint = "Choose a folder of numbered JPG or PNG frames."
        elif self.prepared_playback is None:
            hint = "Choose Prepare Folder, or let Play prepare the folder first."
        elif self.board is None:
            hint = "Folder prepared. Program the board or choose Use Running Board."
        else:
            hint = "Folder prepared. Click Play or Next Frame."
        self.playback_status.set(hint)
        for view in self.playback_views:
            view.show(placeholder="Waiting for a frame")
        self._refresh()

    def _prepare_playback(self, after=None):
        size = int(self.playback_width.get()), int(self.playback_height.get())
        mode = MODES[self.playback_mode.get()]
        check_frame_size(*size, mode)
        self._invalidate_playback_inputs()
        self.pause_playback.clear()
        self.preparation_progress.clear()
        self.playback_preparing = True
        files = self.playback_files
        self.playback_status.set(f"Preparing 0 of {len(files):,} frames...")
        self._submit("Preparing the playback folder...",
                     lambda: prepare_folder(files, size, mode, self.pause_playback, self.preparation_progress),
                     lambda result: self._playback_prepared(result, after))

    def _playback_prepared(self, result, after):
        if result is None or self.pause_playback.is_set():
            if result is not None:
                result[0].close()
            self.playback_status.set("Preparation canceled. Choose Prepare Folder or Play to start again.")
            self.status.set("Playback preparation canceled.")
            return
        self.prepared_playback, seconds = result
        count = len(self.playback_files)
        message = f"Prepared {count:,} frames in {seconds:.2f} s."
        self.playback_status.set(f"{message} Select a board to play." if self.board is None else message)
        self.status.set(message)
        self._log(f"{self.playback_files[0].parent} | {message}")
        if after is not None:
            after()

    def _play(self, single):
        if self.prepared_playback is None:
            self._prepare_playback(lambda: self._play(single))
            return
        size = int(self.playback_width.get()), int(self.playback_height.get())
        mode = MODES[self.playback_mode.get()]
        transform = TRANSFORMS[self.playback_transform.get()]
        if self.playback_index == len(self.playback_files):
            self._reset_playback()
        start = self.playback_index
        count = 1 if single else len(self.playback_files) - start
        board = self.board
        link_label = self.link.get()
        engine = self.engine.get()
        self.pause_playback.clear()
        self.playback_active = True
        self.playback_fps.set(f"{engine} FPS: --")
        self.playback_status.set(f"{link_label} | Processing frame {start + 1} of {len(self.playback_files)}...")
        files, data = self.playback_files, self.prepared_playback
        self._submit(f"Running playback over {link_label}...",
                     lambda: play_frames(files, data, start, count, size, mode, transform, board,
                                         self.pause_playback, self.latest_frame, engine=engine),
                     lambda summary: self._playback_done(single, summary, files[start].parent,
                                                         link_label, mode, size, transform, count))

    def _pause(self):
        self.pause_playback.set()
        self.status.set("Canceling folder preparation." if self.playback_preparing
                        else "Pausing after the current frame.")
        self._refresh()

    def _show_playback(self, result):
        self.playback_index = result.number
        self.playback_views[0].show(frame_image(result.source.pixels, result.source))
        self.playback_views[1].show(frame_image(result.output, result.source))
        engine = self.engine.get()
        self.playback_fps.set(f"{engine} FPS: {result.fps:.2f}")
        self.playback_status.set(
            f"{self.link.get()} | Frame {result.number} of {len(self.playback_files)} | "
            f"{cycle_label(engine, result.cycles)}")

    def _playback_done(self, single, summary, folder, link, mode, size, transform, requested):
        if self.playback_index == len(self.playback_files):
            status = "Playback complete."
        elif single:
            status = "Frame complete. Click Next Frame or Play to continue."
        else:
            status = "Playback paused."
        self.playback_status.set(status)
        matched, total_cycles, total_seconds = summary
        if not single and matched:
            engine = self.engine.get()
            fpga = engine == "FPGA"
            log_path = PLAYBACK_LOG if fpga else PLAYBACK_LOG.with_name("playback_arm_fps.csv")
            fps = matched / total_seconds
            run_status = "Complete" if matched == requested else "Paused"
            columns = ("timestamp", "connection", "mode", "width", "height", "transform",
                       "folder", "requested_frames", "matched_frames",
                       "fpga_cycles" if fpga else "estimated_arm_cycles",
                       f"{engine.lower()}_seconds", f"average_{engine.lower()}_fps", "status")
            row = (datetime.now().astimezone().isoformat(timespec="seconds"), link, mode, *size, transform,
                   str(folder), requested, matched, total_cycles, f"{total_seconds:.9f}", f"{fps:.2f}", run_status)
            self.playback_fps.set(f"Average {engine} FPS: {fps:.2f}")
            message = (f"{link} | {mode} | {size[0]} x {size[1]} | {transform} | "
                       f"{matched}/{requested} frames matched | {fps:.2f} average {engine} FPS")
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with log_path.open("a", encoding="utf-8", newline="") as stream:
                    writer = csv.writer(stream)
                    if stream.tell() == 0:
                        writer.writerow(columns)
                    writer.writerow(row)
            except OSError as error:
                self._log(f"{message}\nCould not save {log_path}: {error}")
                self.status.set(f"{status} FPS available in Operation Log.")
                return
            self._log(f"{message}\nSaved to {log_path}")
        self.status.set(status)

    def _log(self, message):
        self.log.configure(state="normal")
        self.log.insert("end", message.rstrip() + "\n\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _error(self, error):
        message = str(error).strip() or type(error).__name__
        self._log(message)
        lines = message.splitlines()
        reason = next((line for line in reversed(lines) if "ERROR" in line), lines[-1])
        self.status.set(reason[:185] + "  See Operation Log.")
        self._refresh()

    def report_callback_exception(self, _kind, error, _trace):
        self._error(error)

    def _tick(self):
        done = self.future is not None and self.future.done()
        if self.latest_frame:
            self._show_playback(self.latest_frame.pop())
        if self.preparation_progress:
            completed = self.preparation_progress.pop()
            self.playback_status.set(f"Preparing {completed:,} of {len(self.playback_files):,} frames...")
        if done:
            future, callback = self.future, self.finished
            was_playing = self.playback_active
            was_preparing = self.playback_preparing
            self.future = self.finished = None
            self.playback_active = self.playback_preparing = False
            self.preparation_progress.clear()
            try:
                callback(future.result())
            except Exception as error:
                if was_preparing:
                    self.playback_status.set("Folder preparation failed. See Operation Log.")
                elif was_playing:
                    self.playback_status.set("Playback failed. See Operation Log.")
                elif self.single_status.get().startswith("Waiting for the"):
                    self.single_status.set(f"No {self.engine.get()} output received for this run.")
                self._error(error)
            self._refresh()
        self.root.after(12, self._tick)

    def _close(self):
        if self.future is not None:
            if self.playback_active or self.playback_preparing:
                self._pause()
            else:
                self.status.set("Wait for the active operation to finish before closing.")
            return
        if self.prepared_playback is not None:
            self.prepared_playback.close()
        self.worker.shutdown()
        self.root.destroy()


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "--board-worker":
        run_job.RF.RUN_ROOT = Path(sys.argv[2])
        return run_job.main(sys.argv[3:])
    root = tk.Tk()
    demo = Demo(root)
    root.report_callback_exception = demo.report_callback_exception
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

