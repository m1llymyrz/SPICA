# SPICA Observing Console

A simple window for running the **SPICA** camera from your computer.

SPICA is a small homemade astronomy camera:

- **Arduino Uno**: the brain
- **OV7670 camera**: takes the pictures (160 × 120 pixels, black and white)
- **DS3231 clock**: stamps each picture with the time

The console lets you **see** what the camera sees, **focus** on a star,
and **save** pictures as FITS files (the usual file type for astronomy images).

---

## What you need

**Python packages:**

```bash
pip install numpy pyserial astropy
```

(Tkinter is also needed. It usually comes with Python. On Ubuntu/WSL:
`sudo apt install python3-tk`.)

**Hardware:** the SPICA Arduino plugged in by USB, running the
`SPICAcam` firmware.

---

## How to start it

```bash
python3 spica_console.py
```

Then click **Connect**.

That's it. Pictures should start showing up after a few seconds.

---

## Using it on WSL (Windows + Linux)

WSL can't see USB devices on its own. The console handles this for you:

- When you click **Connect**, it plugs the Arduino into WSL automatically
  (using `usbipd`).
- When you close the console, it hands the Arduino back to Windows,
  so you can use the Arduino IDE again.

**One-time setup** (if you get a "Permission denied" message):

```bash
sudo usermod -aG dialout $USER
```

Then run `wsl --shutdown` in Windows and open WSL again.

---

## The window, piece by piece

### 🖼️ Preview (left)

The live picture from the camera.

| Control | What it does |
|---|---|
| **Crosshair** | Shows a red cross in the middle |
| **Rotate 180°** | Flips the picture upside down (on by default) |
| **Pause preview** | Freezes the picture so it doesn't jump around while you move the camera. The numbers keep updating. |

### 📊 Telemetry (under the preview)

| Item | Meaning |
|---|---|
| **Max** | Brightest pixel. Turns **red** if it's too bright (saturated). |
| **Mean** | Average brightness |
| **UTC** | Time from the camera's clock |
| **JD** | Same time as a Julian Date |

### 🔌 Connection

| Control | What it does |
|---|---|
| **Port** | Which USB port the Arduino is on |
| **Connect / Disconnect** | Start or stop talking to the camera |
| **Sync RTC to PC clock** | Sets the camera's clock to your computer's time. Use this if the time looks wrong (see [Fixing the clock](#-fixing-the-clock)). |

### 📷 Camera

| Control | What it does |
|---|---|
| **Exposure (s)** | How long each picture collects light, in seconds |
| **Gain** | Brightness boost (0–255) |
| **Apply** | Sends the new settings to the camera |

The line underneath shows what the camera is **actually** using.

> After you change settings, the next 3 pictures are skipped
> (they might be half old, half new).

### 💾 FITS Capture

| Control | What it does |
|---|---|
| **Object** | Name of what you're looking at (e.g. `Vega`) |
| **Frames** | How many pictures to save |
| **Out dir** | Folder to save them in (click **...** to pick one) |
| **Start Capture** | Begin saving. Click again to cancel. |

The counter (e.g. `[05/20]`) shows how many are saved so far.

### 📝 Log

Messages from the console and the Arduino. Check here if something
seems wrong.

### 🎯 Focus (right)

Helps you get stars sharp.

1. Point at a bright star.
2. The console finds the star and shows a zoomed-in view.
3. Turn the focus knob slowly.
4. Watch the **HFD** number. **Smaller = sharper.**
5. The graph shows HFD over time. The green dashed line is your best so far.
6. Click **Reset** to start over.

> If HFD turns **red** and says **SATURATED**, the star is too bright.
> Shorten the exposure.

---

## The saved files

Each picture is saved as:

```
SPICA_<object>_<time>_<number>.fits
```

Example: `SPICA_Vega_1795233723_0001.fits`

Inside each file's header:

| Keyword | Meaning |
|---|---|
| `OBJECT` | Target name |
| `DATE-OBS` | Time (UTC) from the camera clock |
| `UNIXTIME` | Same time as a Unix timestamp |
| `JD` | Same time as a Julian Date |
| `EXPTIME` | Exposure time in seconds |
| `EXPROWS` | Exposure in sensor rows (the raw camera setting) |
| `EXPREG`, `GAINREG` | Raw camera register values |

Files are never overwritten.

---

## How the code is organized

Everything is in `spica_console.py`. The main pieces, top to bottom:

| Piece | Job |
|---|---|
| **Constants** | Image size, serial speed, exposure math, focus settings |
| `PacketParser` | Reads the raw bytes from the Arduino and splits them into pictures and messages |
| `write_fits()` | Saves one picture as a FITS file |
| `measure_star()` | Finds the brightest star and measures how sharp it is (HFD) |
| `fake_stream()` | Makes fake camera data, for testing without the Arduino |
| `SerialReader` | Runs in the background, reading from the Arduino and sending commands |
| `SpicaConsole` | The window itself: buttons, pictures, graph |

### How data flows

```
Arduino ──USB──▶ SerialReader ──▶ PacketParser ──▶ pictures + messages
                                                        │
                          ┌─────────────────────────────┼──────────────┐
                          ▼                             ▼              ▼
                      Preview                     FITS files          Log
```

---

## Good to know

- **Speed:** about 1 picture per second.
- **Exposure in seconds** is worked out from the camera's clock speed
  (0.98 ms per sensor row). It hasn't been checked against a real light
  source yet.
- **Settings are sent between pictures.** The Arduino can only listen
  right after it finishes sending a picture, so commands wait for that
  moment.

---

## 🕒 Fixing the clock

The camera's clock (the DS3231) has a small **coin battery**. It keeps
the time while SPICA is unplugged. If the battery is dead, loose, or
missing, the clock loses the time every time you unplug SPICA.

### How to tell if the clock is wrong

Don't look for one exact wrong date. Just check whether the time is right:

1. Click **Connect** and wait for pictures.
2. Look at the **UTC** line under the preview.
3. Compare it to the real UTC time (for example, search "UTC time now").

If they're more than a few seconds apart, the clock is wrong.

**Quick fix:** click **Sync RTC to PC clock**. That fixes it until the
next time you unplug SPICA. If the time is wrong again after you plug
it back in, the battery is the problem. Follow the steps below.

### How to replace the battery

1. **Unplug** SPICA from USB.
2. **Find the coin battery** on the clock board (a small round silver
   battery in a holder).
3. **Check which kind it is.** The type is printed on the battery
   (usually `CR2032` or `LIR2032`). Get a new one of the **same kind**.
4. **Pop the old one out.** Slide it out of the holder, or lift it
   gently with a fingernail or a plastic tool.
5. **Put the new one in** with the **`+` side** (the flat side with
   the writing) facing **up/out**, the same way the old one was.
   Make sure it sits firmly in the holder.
6. **Plug SPICA back in**, click **Connect**, then click
   **Sync RTC to PC clock**.

### Check that it worked

1. Close the console and **unplug SPICA for a minute or two**.
2. Plug it back in and click **Connect**.
3. Compare the **UTC** line to the real time again.

✅ Still right? The battery is working.
❌ Wrong again? See the tip below.

> **Tip:** Some DS3231 boards (often labeled **ZS-042**) try to
> *charge* the battery. That's fine for a rechargeable `LIR2032`, but
> it can drain or damage a regular `CR2032`. If a new `CR2032` stops
> working quickly, this is a likely cause. Use an `LIR2032` instead.
