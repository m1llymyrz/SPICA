#!/usr/bin/python3
"""SPICA Observing Console.

Tkinter replacement for the Java ArduImageCapture viewer.
Arduino Uno + OV7670 + DS3231 RTC, 160x120 8-bit grayscale over serial.


"""
import os
import queue
import subprocess
from collections import deque
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog

import numpy as np
import serial
import serial.tools.list_ports
from astropy.io import fits
from astropy.time import Time

# ---------------------------------------------------------------- constants
WIDTH, HEIGHT = 160, 120
FRAME_BYTES = WIDTH * HEIGHT          # 19,200
BAUD = 500000

# WSL: the console attaches the Uno itself via usbipd-win on Connect and
# hands it back to Windows on exit (so the Arduino IDE can upload).
USBIPD = "/mnt/c/Program Files/usbipd-win/usbipd.exe"
ARDUINO_HWID = "2341:0043"            # Arduino Uno VID:PID
WSL_PORT = "/dev/ttyACM0"
ON_WSL = os.path.exists(USBIPD)


def usbipd(action):
    """Run 'usbipd attach' or 'usbipd detach' for the Uno; returns output."""
    cmd = [USBIPD, action, "--hardware-id", ARDUINO_HWID]
    if action == "attach":
        cmd.insert(2, "--wsl")
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    return (r.stdout + r.stderr).strip()
SCALE = 3                             # preview zoom -> 480 x 360
SATURATION_WARN = 254
SETTLE_FRAMES = 3                     # frames to discard after T/G change

# Exposure time = AEC rows x row time.  Row time comes from the clocks:
#   XCLK 8 MHz (Uno Timer2, LiveOV7670 lib) / (CLKRC prescaler 4 + 1)
#   = 1.6 MHz internal clock; one sensor row = 784 pixels x 2 clocks (YUV)
# -> 0.98 ms per row.  Change CLKRC_PRESCALER if SPICAcam.cpp's
# CameraOV7670(..., 4) changes.
XCLK_HZ = 8_000_000
CLKRC_PRESCALER = 4
T_ROW = 784 * 2 * (CLKRC_PRESCALER + 1) / XCLK_HZ
MAX_EXP_ROWS = 65535                  # 16-bit AEC -> ~64 s
DEFAULT_EXP_ROWS = 256                # firmware boot value: AECH 0x40 << 2

# focus aid
FOCUS_BOX = 24                        # zoom crop around the star (px)
FOCUS_ZOOM = 8                        # -> 192 x 192 zoom window
HFD_RADIUS = 10                       # aperture radius for HFD (px)
FOCUS_HISTORY = 60                    # frames shown in the HFD graph

CMD_MARKER = 0x00
COMMAND_NEW_FRAME = 0x11
COMMAND_DEBUG_DATA = 0x13


# Packet parser

class PacketParser:
    """Turns raw serial bytes into events.

    feed(data) is called repeatedly with whatever chunk of bytes the serial
    port returned (could be 1 byte, could be 5000; packets and frames can be
    split across chunks).  It returns a list of events found in that chunk:

        ("frame", frame, ts)   frame: np.ndarray (120, 160) uint8
                               ts:    int Unix time from the most recent
                                      "TS:" debug message (None if none yet)
        ("debug", text)        text:  str, every 0x13 debug message
                                      (including TS:, SET_EXPROWS:, Vsync ...)

    Protocol reminder:
        0x00 is ALWAYS a command marker (never a pixel).
        packet = [0x00][length][payload x length][checksum = XOR of payload]
        payload[0] == 0x11 -> new frame: collect next 19,200 non-command bytes
        payload[0] == 0x13 -> debug text in payload[1:]
    """

    def __init__(self):
        self.last_ts = None
        self.buf = bytearray()   # received but not yet processed
        self.pixels = None       # bytearray while collecting a frame, else None

    def feed(self, data):
        events = []
        self.buf += data
        buf = self.buf
        i = 0
        n = len(buf)
        while i < n:
            if buf[i] == CMD_MARKER:
                if i + 1 >= n:                  # length byte not here yet
                    break
                length = buf[i + 1]
                end = i + 2 + length + 1        # marker, len, payload, checksum
                if end > n:                     # packet not complete yet
                    break
                payload = bytes(buf[i + 2:end - 1])
                checksum = buf[end - 1]
                i = end

                chk = 0
                for b in payload:
                    chk ^= b
                if length == 0 or chk != checksum:
                    events.append(("debug", "bad packet checksum, skipped"))
                    continue

                cmd = payload[0]
                if cmd == COMMAND_NEW_FRAME:
                    if self.pixels:
                        events.append(("debug", f"incomplete frame dropped "
                                       f"({len(self.pixels)} bytes)"))
                    self.pixels = bytearray()
                elif cmd == COMMAND_DEBUG_DATA:
                    text = payload[1:].decode("ascii", errors="replace")
                    if text.startswith("TS:"):
                        try:
                            self.last_ts = int(text[3:].strip())
                        except ValueError:
                            pass
                    events.append(("debug", text))
            else:
                # run of pixel bytes up to the next marker (or end of buffer)
                j = buf.find(CMD_MARKER, i)
                if j == -1:
                    j = n
                if self.pixels is not None:
                    need = FRAME_BYTES - len(self.pixels)
                    self.pixels += buf[i:min(j, i + need)]
                    if len(self.pixels) == FRAME_BYTES:
                        frame = np.frombuffer(bytes(self.pixels), dtype=np.uint8)
                        events.append(("frame", frame.reshape(HEIGHT, WIDTH),
                                       self.last_ts))
                        self.pixels = None
                i = j
        del buf[:i]
        return events


# fits writer

def write_fits(frame, ts, obj, exp_rows, gain_reg, out_dir, index):
    """Write one frame to out_dir and return the full path written.

    filename: SPICA_<OBJECT>_<UNIXTIME>_<0001>.fits
              (UNIXTIME = this frame's ts, index is 1-based, 4 digits)
    header:   INSTRUME, OBJECT, DATE-OBS, UNIXTIME, JD, EXPTIME, EXPROWS,
              EXPREG, GAINREG
    """
    if ts is None:
        raise ValueError("no TS: timestamp received from the RTC yet")
    ts = int(ts)
    t = Time(ts, format="unix")

    hdr = fits.Header()
    hdr["INSTRUME"] = ("SPICA", "instrument")
    hdr["OBJECT"] = (obj, "target name")
    hdr["DATE-OBS"] = (t.isot, "UTC from DS3231 RTC")
    hdr["UNIXTIME"] = (ts, "Unix timestamp from RTC")
    hdr["JD"] = (t.jd, "Julian Date")
    exp_rows = int(exp_rows)
    hdr["EXPTIME"] = (round(exp_rows * T_ROW, 6), "[s] exposure time (AEC rows x row time)")
    hdr["EXPROWS"] = (exp_rows, "OV7670 AEC[15:0] exposure in sensor rows")
    hdr["EXPREG"] = ((exp_rows >> 2) & 0xFF, "OV7670 reg 0x10 AECH = AEC[9:2]")
    hdr["GAINREG"] = (int(gain_reg), "OV7670 reg 0x00 GAIN")

    name = f"SPICA_{obj}_{ts}_{index:04d}.fits"
    path = os.path.join(out_dir, name)
    fits.PrimaryHDU(data=frame, header=hdr).writeto(path)  # won't overwrite
    return path


#  Focus aid: find the brightest star, measure its half-flux diameter

def measure_star(frame, radius=HFD_RADIUS):
    """Return dict(x, y, hfd, peak, bg, saturated) or None if no star.

    HFD = 2 * sum(I_i * r_i) / sum(I_i) over background-subtracted pixels
    within `radius` of the centroid (the usual autofocus metric: smaller
    is sharper, and it still works on an out-of-focus donut).
    """
    img = frame.astype(np.float32)
    bg = float(np.median(img))
    noise = max(1.4826 * float(np.median(np.abs(img - bg))), 1.0)

    # 3x3 median filter so a single hot pixel can't win
    s = np.median(np.stack([img[dy:HEIGHT - 2 + dy, dx:WIDTH - 2 + dx]
                            for dy in range(3) for dx in range(3)]), axis=0)
    yy, xx = np.unravel_index(np.argmax(s), s.shape)
    yy, xx = int(yy) + 1, int(xx) + 1
    peak = float(img[yy - 1:yy + 2, xx - 1:xx + 2].max())
    if peak - bg < max(5 * noise, 10):
        return None

    y0, y1 = max(0, yy - radius), min(HEIGHT, yy + radius + 1)
    x0, x1 = max(0, xx - radius), min(WIDTH, xx + radius + 1)
    sub = img[y0:y1, x0:x1] - bg
    sub[sub < 3 * noise] = 0          # drop background noise, it inflates HFD
    ys, xs = np.mgrid[y0:y1, x0:x1]
    tot = sub.sum()
    cy, cx = (sub * ys).sum() / tot, (sub * xs).sum() / tot
    r = np.hypot(xs - cx, ys - cy)
    inside = r <= radius
    hfd = 2 * (sub[inside] * r[inside]).sum() / sub[inside].sum()
    return {"x": float(cx), "y": float(cy), "hfd": float(hfd),
            "peak": peak, "bg": bg, "saturated": peak >= SATURATION_WARN}


#  Test helper

def _packet(payload):
    chk = 0
    for b in payload:
        chk ^= b
    return bytes([CMD_MARKER, len(payload)]) + bytes(payload) + bytes([chk])


def fake_stream(n_frames=2, start_ts=1763500000):
    """Return (bytes, list_of_true_frames) for testing PacketParser offline.

    Each frame is: TS: debug packet, NEW_FRAME packet, Vsync debug packet
    injected partway through the pixels, then the pixel bytes.
    """
    rng = np.random.default_rng(0)
    out = b""
    frames = []
    for i in range(n_frames):
        frame = rng.integers(1, 256, size=(HEIGHT, WIDTH), dtype=np.uint8)
        frames.append(frame)
        px = frame.tobytes()
        out += _packet(b"\x13" + f"TS:{start_ts + i}".encode())
        out += _packet(bytes([COMMAND_NEW_FRAME, 0, 0, 0]))
        out += px[:100] + _packet(b"\x13Vsync") + px[100:]
        out += _packet(b"\x13" + f"Frame {i}".encode())
    return out, frames


#  Serial reader thread

class SerialReader(threading.Thread):
    def __init__(self, port, display_q, capture_q, log_q, capturing, settle):
        super().__init__(daemon=True)
        self.port = port
        self.display_q = display_q      # maxsize=1, latest frame only
        self.capture_q = capture_q      # unbounded, never drop
        self.log_q = log_q
        self.capturing = capturing      # threading.Event
        self.settle = settle            # dict {"n": frames left to discard}
        self.stop_event = threading.Event()
        self.ser = None
        self.parser = PacketParser()
        self._pending = {}              # kind -> text, e.g. {"camera": ..}
        self._cmd_lock = threading.Lock()

    def send(self, text, kind="camera"):
        """Queue a command. It is written right after the next "Frame N"
        message, the only moment the Arduino has interrupts on and is
        listening; bytes sent mid-frame would be lost.  A newer command of
        the same kind replaces an unsent older one."""
        with self._cmd_lock:
            self._pending[kind] = text

    def _flush_command(self):
        with self._cmd_lock:
            pending, self._pending = self._pending, {}
        if not pending or self.ser is None or not self.ser.is_open:
            return
        if "rtc" in pending:
            # stamp the PC's UTC clock at the moment of writing
            # (rounded: DS3231 has 1 s resolution)
            t = round(time.time())
            self.ser.write(f"S{t}\n".encode("ascii"))
            self.log_q.put(f"Sent RTC sync S{t}")
        if "camera" in pending:
            cmd = pending["camera"]
            self.ser.write(cmd.encode("ascii"))
            self.settle["n"] = SETTLE_FRAMES
            self.log_q.put(f"Sent {cmd.split()} (discarding next "
                           f"{SETTLE_FRAMES} frames)")

    def _attach_if_needed(self):
        """On WSL, attach the Uno with usbipd if its port isn't here yet."""
        if not ON_WSL or self.port != WSL_PORT or os.path.exists(self.port):
            return
        self.log_q.put("Attaching Arduino to WSL (usbipd)...")
        try:
            out = usbipd("attach")
        except (OSError, subprocess.TimeoutExpired) as e:
            self.log_q.put(f"usbipd attach failed: {e}")
            return
        for _ in range(40):                       # wait up to 10 s
            if os.path.exists(self.port):
                time.sleep(0.5)                   # let udev set permissions
                return
            time.sleep(0.25)
        self.log_q.put(f"{self.port} did not appear. usbipd said: {out}")

    def stop(self):
        self.stop_event.set()

    def run(self):
        self._attach_if_needed()
        try:
            self.ser = serial.Serial(self.port, BAUD, timeout=0.1)
        except serial.SerialException as e:
            self.log_q.put(f"ERROR opening {self.port}: {e}")
            if "Permission denied" in str(e):
                self.log_q.put("Fix once: sudo usermod -aG dialout $USER, "
                               "then 'wsl --shutdown' and reopen")
            self.log_q.put("__DISCONNECTED__")
            return
        self.log_q.put(f"Opened {self.port}; waiting for Arduino reset...")
        time.sleep(2.5)
        self.ser.reset_input_buffer()
        self.log_q.put("Ready.")

        try:
            while not self.stop_event.is_set():
                data = self.ser.read(self.ser.in_waiting or 1)
                if not data:
                    continue
                for event in self.parser.feed(data):
                    self._route(event)
        except NotImplementedError as e:
            self.log_q.put(f"ERROR: {e}")
        except serial.SerialException as e:
            self.log_q.put(f"Serial error: {e}")
        finally:
            self.ser.close()
            self.log_q.put("__DISCONNECTED__")

    def _route(self, event):
        if event[0] == "debug":
            if event[1].startswith("Frame "):
                self._flush_command()
            self.log_q.put(event[1])
            return
        _, frame, ts = event
        if self.settle["n"] > 0:
            self.settle["n"] -= 1
            settling = True
        else:
            settling = False
        if self.capturing.is_set() and not settling:
            self.capture_q.put((frame, ts))
        # display: keep only the newest frame
        try:
            self.display_q.get_nowait()
        except queue.Empty:
            pass
        self.display_q.put((frame, ts))


#  GUI

class SpicaConsole(tk.Tk):
    POLL_MS = 30

    def __init__(self):
        super().__init__()
        self.title("SPICA Observing Console")
        self.resizable(False, False)

        self.display_q = queue.Queue(maxsize=1)
        self.capture_q = queue.Queue()
        self.log_q = queue.Queue()
        self.capturing = threading.Event()
        self.settle = {"n": 0}
        self.reader = None

        self.exp_rows = DEFAULT_EXP_ROWS
        self.gain_reg = 0
        self.cap_done = 0
        self.cap_total = 0
        self.cap_obj = ""
        self.cap_dir = ""
        self._photo = None
        self._zoom_photo = None
        self.paused = False
        self.hfd_hist = deque(maxlen=FOCUS_HISTORY)
        self.best_hfd = None

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(self.POLL_MS, self._poll)

    # ------------------------------------------------------------ layout
    def _build_ui(self):
        pad = {"padx": 4, "pady": 2}

        # preview canvas
        left = ttk.Frame(self)
        left.grid(row=0, column=0, sticky="n", padx=6, pady=6)
        cw, ch = WIDTH * SCALE, HEIGHT * SCALE
        self.canvas = tk.Canvas(left, width=cw, height=ch, bg="black",
                                highlightthickness=0)
        self.canvas.grid(row=0, column=0)
        self.img_item = self.canvas.create_image(0, 0, anchor="nw")
        self.cross = [
            self.canvas.create_line(cw // 2, 0, cw // 2, ch, fill="red"),
            self.canvas.create_line(0, ch // 2, cw, ch // 2, fill="red"),
        ]
        self.star_box = self.canvas.create_rectangle(
            0, 0, 0, 0, outline="lime", state="hidden")
        self.paused_text = self.canvas.create_text(
            cw // 2, 16, text="PREVIEW PAUSED", fill="yellow",
            font=("TkDefaultFont", 14, "bold"), state="hidden")

        row = ttk.Frame(left)
        row.grid(row=1, column=0, sticky="ew")
        self.show_cross = tk.BooleanVar(value=True)
        ttk.Checkbutton(row, text="Crosshair", variable=self.show_cross,
                        command=self._toggle_cross).pack(side="left")
        self.btn_pause = ttk.Button(row, text="Pause preview",
                                    command=self._toggle_pause)
        self.btn_pause.pack(side="right")

        self.rotate = tk.BooleanVar(value=True)
        ttk.Checkbutton(row, text="Rotate 180°", variable=self.rotate).pack(side="left")

        # telemetry
        tel = ttk.LabelFrame(left, text="Telemetry")
        tel.grid(row=2, column=0, sticky="ew", pady=4)
        self.lbl_max = tk.Label(tel, text="Max: ---", width=10, anchor="w")
        self.lbl_mean = ttk.Label(tel, text="Mean: ---", width=12)
        self.lbl_utc = ttk.Label(tel, text="UTC: ---", width=30)
        self.lbl_jd = ttk.Label(tel, text="JD: ---", width=22)
        self.lbl_max.grid(row=0, column=0, **pad)
        self.lbl_mean.grid(row=0, column=1, **pad)
        self.lbl_utc.grid(row=1, column=0, columnspan=2, sticky="w", **pad)
        self.lbl_jd.grid(row=2, column=0, columnspan=2, sticky="w", **pad)
        self._max_bg = self.lbl_max.cget("bg")

        right = ttk.Frame(self)
        right.grid(row=0, column=1, sticky="n", padx=6, pady=6)

        # connection
        con = ttk.LabelFrame(right, text="Connection")
        con.grid(row=0, column=0, sticky="ew", pady=4)
        ttk.Label(con, text="Port").grid(row=0, column=0, **pad)
        ports = [p.device for p in serial.tools.list_ports.comports()]
        if ON_WSL:
            ports = [WSL_PORT] + [p for p in ports if p != WSL_PORT]
        self.port_var = tk.StringVar(value=ports[0] if ports else "COM3")
        self.port_box = ttk.Combobox(con, textvariable=self.port_var,
                                     values=ports, width=14)
        self.port_box.grid(row=0, column=1, **pad)
        self.btn_connect = ttk.Button(con, text="Connect",
                                      command=self._toggle_connect)
        self.btn_connect.grid(row=0, column=2, **pad)
        ttk.Button(con, text="Sync RTC to PC clock",
                   command=self._sync_rtc).grid(row=1, column=0,
                                                 columnspan=3, sticky="w",
                                                 **pad)

        # camera
        cam = ttk.LabelFrame(right, text="Camera")
        cam.grid(row=1, column=0, sticky="ew", pady=4)
        ttk.Label(cam, text="Exposure (s)").grid(row=0, column=0,
                                                 sticky="w", **pad)
        self.exp_var = tk.StringVar(value=f"{self.exp_rows * T_ROW:.3f}")
        ttk.Entry(cam, textvariable=self.exp_var, width=8).grid(
            row=0, column=1, **pad)
        self.lbl_exp_actual = ttk.Label(cam, text="")
        self.lbl_exp_actual.grid(row=2, column=0, columnspan=3, sticky="w",
                                 **pad)
        self._update_exp_label()
        ttk.Label(cam, text="Gain (0x00)").grid(row=1, column=0,
                                                sticky="w", **pad)
        self.gain_var = tk.IntVar(value=self.gain_reg)
        ttk.Spinbox(cam, from_=0, to=255, textvariable=self.gain_var,
                    width=6).grid(row=1, column=1, **pad)
        ttk.Button(cam, text="Apply", command=self._apply_camera).grid(
            row=0, column=2, rowspan=2, **pad)

        # capture
        cap = ttk.LabelFrame(right, text="FITS Capture")
        cap.grid(row=2, column=0, sticky="ew", pady=4)
        ttk.Label(cap, text="Object").grid(row=0, column=0, sticky="w", **pad)
        self.obj_var = tk.StringVar(value="Vega")
        ttk.Entry(cap, textvariable=self.obj_var, width=16).grid(
            row=0, column=1, columnspan=2, sticky="w", **pad)
        ttk.Label(cap, text="Frames").grid(row=1, column=0, sticky="w", **pad)
        self.n_var = tk.IntVar(value=20)
        ttk.Spinbox(cap, from_=1, to=9999, textvariable=self.n_var,
                    width=6).grid(row=1, column=1, sticky="w", **pad)
        ttk.Label(cap, text="Out dir").grid(row=2, column=0, sticky="w", **pad)
        self.dir_var = tk.StringVar(value=os.getcwd())
        ttk.Entry(cap, textvariable=self.dir_var, width=22).grid(
            row=2, column=1, sticky="w", **pad)
        ttk.Button(cap, text="...", width=3, command=self._pick_dir).grid(
            row=2, column=2, **pad)
        self.btn_capture = ttk.Button(cap, text="Start Capture",
                                      command=self._toggle_capture)
        self.btn_capture.grid(row=3, column=0, columnspan=2, sticky="w", **pad)
        self.lbl_progress = ttk.Label(cap, text="[--/--]")
        self.lbl_progress.grid(row=3, column=2, **pad)

        # log
        logf = ttk.LabelFrame(right, text="Log")
        logf.grid(row=3, column=0, sticky="ew", pady=4)
        self.log = tk.Text(logf, width=40, height=10, state="disabled",
                           font=("TkFixedFont", 9))
        self.log.grid(row=0, column=0)

        # focus aid
        zs = FOCUS_BOX * FOCUS_ZOOM
        foc = ttk.LabelFrame(self, text="Focus")
        foc.grid(row=0, column=2, sticky="n", padx=6, pady=6)
        self.zoom_canvas = tk.Canvas(foc, width=zs, height=zs, bg="black",
                                     highlightthickness=0)
        self.zoom_canvas.grid(row=0, column=0, columnspan=2, **pad)
        self.zoom_img_item = self.zoom_canvas.create_image(0, 0, anchor="nw")
        self.zoom_circle = self.zoom_canvas.create_oval(
            0, 0, 0, 0, outline="lime", state="hidden")
        self.lbl_hfd = tk.Label(foc, text="HFD: ---",
                                font=("TkDefaultFont", 16, "bold"))
        self.lbl_hfd.grid(row=1, column=0, columnspan=2, sticky="w", **pad)
        self._hfd_fg = self.lbl_hfd.cget("fg")
        self.lbl_best = ttk.Label(foc, text="best: ---")
        self.lbl_best.grid(row=2, column=0, sticky="w", **pad)
        ttk.Button(foc, text="Reset", command=self._reset_focus).grid(
            row=2, column=1, sticky="e", **pad)
        self.lbl_star = ttk.Label(foc, text="")
        self.lbl_star.grid(row=3, column=0, columnspan=2, sticky="w", **pad)
        self.graph = tk.Canvas(foc, width=zs, height=100, bg="white",
                               highlightthickness=1,
                               highlightbackground="gray")
        self.graph.grid(row=4, column=0, columnspan=2, **pad)
        ttk.Label(foc, text="Turn focus until HFD is smallest.",
                  wraplength=zs).grid(row=5, column=0, columnspan=2,
                                      sticky="w", **pad)

    # ------------------------------------------------------------ actions
    def _log(self, msg):
        self.log.configure(state="normal")
        self.log.insert("end", msg + "\n")
        if int(self.log.index("end-1c").split(".")[0]) > 500:
            self.log.delete("1.0", "100.0")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _toggle_cross(self):
        state = "normal" if self.show_cross.get() else "hidden"
        for item in self.cross:
            self.canvas.itemconfigure(item, state=state)

    def _toggle_connect(self):
        if self.reader is None:
            self.reader = SerialReader(self.port_var.get(), self.display_q,
                                       self.capture_q, self.log_q,
                                       self.capturing, self.settle)
            self.reader.start()
            self.btn_connect.configure(text="Disconnect")
        else:
            self._stop_capture("disconnected")
            self.reader.stop()
            self.btn_connect.configure(state="disabled")  # until thread exits

    def _update_exp_label(self):
        rows = self.exp_rows
        frame_s = (510 + max(0, rows - 500)) * T_ROW
        self.lbl_exp_actual.configure(
            text=f"camera: {rows * T_ROW:.3f} s ({rows} rows), "
                 f"frame {frame_s:.2f} s")

    def _apply_camera(self):
        try:
            t = float(self.exp_var.get())
            g = int(self.gain_var.get())
        except (tk.TclError, ValueError):
            self._log("Exposure must be a number, Gain an integer")
            return
        rows = round(t / T_ROW)
        if not (1 <= rows <= MAX_EXP_ROWS and 0 <= g <= 255):
            self._log(f"Exposure must be {T_ROW:.4f}-{MAX_EXP_ROWS * T_ROW:.0f}"
                      f" s, Gain 0-255")
            return
        if self.reader is None:
            self._log("Not connected")
            return
        # EXPTIME/GAINREG headers only change when the Arduino acknowledges
        # with SET_EXPROWS:/SET_GAIN: (handled in _poll)
        self.reader.send(f"T{rows}\nG{g}\n")
        self._log(f"Queued {rows * T_ROW:.3f} s ({rows} rows), gain {g}")

    def _pick_dir(self):
        d = filedialog.askdirectory(initialdir=self.dir_var.get())
        if d:
            self.dir_var.set(d)

    def _toggle_capture(self):
        if self.capturing.is_set():
            self._stop_capture("cancelled")
            return
        if self.reader is None:
            self._log("Not connected")
            return
        obj = self.obj_var.get().strip().replace(" ", "_")
        out_dir = self.dir_var.get()
        if not obj or not os.path.isdir(out_dir):
            self._log("Need an object name and an existing output dir")
            return
        self.cap_obj, self.cap_dir = obj, out_dir
        self.cap_total = int(self.n_var.get())
        self.cap_done = 0
        while not self.capture_q.empty():
            self.capture_q.get_nowait()
        self.capturing.set()
        self.btn_capture.configure(text="Cancel Capture")
        self._update_progress()
        self._log(f"Capturing {self.cap_total} x {obj}")

    def _stop_capture(self, why):
        if self.capturing.is_set():
            self.capturing.clear()
            self._log(f"Capture {why} at {self.cap_done}/{self.cap_total}")
        self.btn_capture.configure(text="Start Capture")

    def _update_progress(self):
        w = max(2, len(str(self.cap_total)))
        self.lbl_progress.configure(
            text=f"[{self.cap_done:0{w}d}/{self.cap_total:0{w}d}]")

    # ------------------------------------------------------------ polling
    def _poll(self):
        # log / status
        while True:
            try:
                msg = self.log_q.get_nowait()
            except queue.Empty:
                break
            if msg == "__DISCONNECTED__":
                self.reader = None
                self._stop_capture("disconnected")
                self.btn_connect.configure(text="Connect", state="normal")
            elif not msg.startswith(("Vsync", "Frame ")):
                self._log(msg)
                try:
                    if msg.startswith("SET_EXPROWS:"):
                        self.exp_rows = int(msg[12:])
                        self._update_exp_label()
                    elif msg.startswith("SET_GAIN:"):
                        self.gain_reg = int(msg[9:])
                except ValueError:
                    pass

        # capture frames (never dropped)
        while self.capturing.is_set():
            try:
                frame, ts = self.capture_q.get_nowait()
            except queue.Empty:
                break
            self.cap_done += 1
            try:
                path = write_fits(frame, ts, self.cap_obj, self.exp_rows,
                                  self.gain_reg, self.cap_dir, self.cap_done)
            except Exception as e:
                self._log(f"write_fits failed: {e}")
                self.cap_done -= 1
                self._stop_capture("aborted")
                break
            self._log(f"saved {os.path.basename(path)}")
            self._update_progress()
            if self.cap_done >= self.cap_total:
                self._stop_capture("complete")

        # display (latest only)
        try:
            frame, ts = self.display_q.get_nowait()
        except queue.Empty:
            pass
        else:
            self._show_frame(frame, ts)

        self.after(self.POLL_MS, self._poll)

    def _toggle_pause(self):
        self.paused = not self.paused
        self.btn_pause.configure(
            text="Resume preview" if self.paused else "Pause preview")
        self.canvas.itemconfigure(
            self.paused_text, state="normal" if self.paused else "hidden")

    def _reset_focus(self):
        self.hfd_hist.clear()
        self.best_hfd = None
        self.lbl_best.configure(text="best: ---")
        self.graph.delete("all")

    def _show_frame(self, frame, ts):
        if self.rotate.get():
            frame = np.rot90(frame, 2)
        star = measure_star(frame)

        # images freeze while paused; numbers below keep updating
        if not self.paused:
            header = f"P5 {WIDTH} {HEIGHT} 255\n".encode()
            photo = tk.PhotoImage(data=header + frame.tobytes(), format="PPM")
            self._photo = photo.zoom(SCALE, SCALE)   # keep a reference
            self.canvas.itemconfigure(self.img_item, image=self._photo)
            self._show_zoom(frame, star)
        self._update_focus(star)

        vmax = int(frame.max())
        self.lbl_max.configure(
            text=f"Max: {vmax}",
            bg="red" if vmax >= SATURATION_WARN else self._max_bg)
        self.lbl_mean.configure(text=f"Mean: {frame.mean():.1f}")
        if ts is not None:
            t = Time(ts, format="unix")
            self.lbl_utc.configure(text=f"UTC: {t.isot}")
            self.lbl_jd.configure(text=f"JD: {t.jd:.6f}")

    def _show_zoom(self, frame, star):
        if star is None:
            self.zoom_canvas.itemconfigure(self.zoom_img_item, image="")
            self.zoom_canvas.itemconfigure(self.zoom_circle, state="hidden")
            self.canvas.itemconfigure(self.star_box, state="hidden")
            return
        h = FOCUS_BOX // 2
        x0 = min(max(int(round(star["x"])) - h, 0), WIDTH - FOCUS_BOX)
        y0 = min(max(int(round(star["y"])) - h, 0), HEIGHT - FOCUS_BOX)
        crop = frame[y0:y0 + FOCUS_BOX, x0:x0 + FOCUS_BOX].astype(np.float32)
        lo, hi = crop.min(), crop.max()
        stretched = ((crop - lo) / max(hi - lo, 1) * 254 + 1).astype(np.uint8)
        header = f"P5 {FOCUS_BOX} {FOCUS_BOX} 255\n".encode()
        photo = tk.PhotoImage(data=header + stretched.tobytes(), format="PPM")
        self._zoom_photo = photo.zoom(FOCUS_ZOOM, FOCUS_ZOOM)
        self.zoom_canvas.itemconfigure(self.zoom_img_item,
                                       image=self._zoom_photo)

        z = FOCUS_ZOOM
        zx, zy = (star["x"] - x0 + 0.5) * z, (star["y"] - y0 + 0.5) * z
        zr = star["hfd"] / 2 * z
        self.zoom_canvas.coords(self.zoom_circle, zx - zr, zy - zr,
                                zx + zr, zy + zr)
        self.zoom_canvas.itemconfigure(self.zoom_circle, state="normal")

        self.canvas.coords(self.star_box, x0 * SCALE, y0 * SCALE,
                           (x0 + FOCUS_BOX) * SCALE, (y0 + FOCUS_BOX) * SCALE)
        self.canvas.itemconfigure(self.star_box, state="normal")

    def _update_focus(self, star):
        if star is None:
            self.lbl_hfd.configure(text="HFD: no star", fg=self._hfd_fg)
            self.lbl_star.configure(text="")
            return
        hfd = star["hfd"]
        if star["saturated"]:
            # flattened core inflates HFD: show it, but keep it out of best/graph
            self.lbl_hfd.configure(text=f"HFD: {hfd:.2f} px", fg="red")
            self.lbl_star.configure(text="SATURATED: shorten exposure")
            return
        self.hfd_hist.append(hfd)
        if self.best_hfd is None or hfd < self.best_hfd:
            self.best_hfd = hfd
        self.lbl_hfd.configure(text=f"HFD: {hfd:.2f} px", fg=self._hfd_fg)
        self.lbl_best.configure(text=f"best: {self.best_hfd:.2f} px")
        self.lbl_star.configure(
            text=f"peak {star['peak']:.0f} ADU at "
                 f"({star['x']:.0f}, {star['y']:.0f})")
        self._draw_graph()

    def _draw_graph(self):
        g = self.graph
        g.delete("all")
        w, h, m = int(g["width"]), int(g["height"]), 8
        vals = list(self.hfd_hist)
        lo, hi = min(vals), max(vals)
        if hi - lo < 0.5:                       # keep small jitter readable
            mid = (hi + lo) / 2
            lo, hi = mid - 0.25, mid + 0.25

        def y(v):
            return m + (hi - v) / (hi - lo) * (h - 2 * m)

        yb = y(self.best_hfd)
        g.create_line(0, yb, w, yb, fill="green", dash=(4, 3))
        g.create_text(w - 3, yb - 2, text=f"best {self.best_hfd:.2f}",
                      anchor="se", fill="green", font=("TkDefaultFont", 8))
        step = (w - 2 * m) / max(FOCUS_HISTORY - 1, 1)
        pts = []
        for i, v in enumerate(vals):
            pts += [m + i * step, y(v)]
        if len(pts) >= 4:
            g.create_line(*pts, fill="black", width=2)
        g.create_oval(pts[-2] - 3, pts[-1] - 3, pts[-2] + 3, pts[-1] + 3,
                      fill="blue", outline="")

    def _sync_rtc(self):
        if self.reader is None:
            self._log("Not connected")
            return
        self.reader.send(None, kind="rtc")
        self._log("Queued RTC sync; sends after the current frame")

    def _on_close(self):
        if self.reader is not None:
            self.reader.stop()
            self.reader.join(timeout=2)
        if ON_WSL and os.path.exists(WSL_PORT):
            try:                         # hand the Uno back to Windows
                usbipd("detach")
            except (OSError, subprocess.TimeoutExpired):
                pass
        self.destroy()


if __name__ == "__main__":
    SpicaConsole().mainloop()
