# TFTBridge – BTT TFT touch screen for Klipper

Lets a BigTreeTech TFT touch screen (TFT28, TFT35, TFT43, TFT50, TFT70 … running the BTT
TFT firmware) work with **Klipper** in touch mode, over a serial cable from the Klipper
host (Raspberry Pi, Orange Pi, BTT CB1 …). The screen keeps its own UI and sends ordinary
Marlin G-code. The bridge passes it to Klipper's G-code pseudo-terminal (`klippy.serial`)
and answers the few Marlin queries that Klipper can't.

```
 BTT TFT  --UART-->  /dev/ttyS1  <-- tft_bridge.py (systemd) -->  klippy.serial  -->  Klipper
                                                   \---------->  klippy.sock (API, queries)
```

## What works

- temperatures, movement, fans, homing: display and control
- speed and flow percentage: display and adjustment
- Z tilt (`G34`), auto bed leveling menu (`G29` → `BED_MESH_CALIBRATE`); both are under
  *Move → Bed Leveling → ABL* (Z tilt = *Z Align*). *Move → Leveling* is manual corner leveling.
- motors off the Marlin way: `M84 X Y E` and `M18 S0 X Y Z`, which the TFT sends after
  leveling and Z Align, keep Z powered, so the bed doesn't sink on its lead screws
- BLTouch menu (`M280` → `BLTOUCH_DEBUG`)
- Probe Offset screen (*P Offset*): measures the probe's Z offset with the paper test. See
  [Probe offset](#probe-offset): the result is shown in the Klipper console, not applied.
- Level Corner (`G30` → `PROBE`, answered the Marlin way with `Bed X: Y: Z:`)
- bed mesh on/off (`M420 S0` → `BED_MESH_CLEAR`, `M420 S1` → load profile `default`)
- printer capabilities reported to the TFT, so it shows the right menus
- printing from Klipper's own file list with pause, resume and cancel
- printing from the TFT's SD card or USB stick: usable, with limits (see [Limitations](#limitations))

## Version 2

Version 1 (`tftbridge.py`) was a Klipper extra that ran two threads **inside** the Klipper
process. When a port was missing or failing, they spun at 100 % CPU, which can disturb
Klipper's timing. They also kept Klipper from shutting down cleanly, and the file in
`klipper/klippy/extras` made the Klipper repo "dirty" for Moonraker updates.

Version 2 (`tft_bridge.py`):

- runs as its own systemd service, **outside** Klipper, started and stopped with Klipper;
- sleeps in `select()` while nothing is sent (0 % CPU when idle);
- reads speed, flow and the Klipper version through Klipper's API socket;
- supports non-standard baud rates such as 250000 through pyserial. `socat` and `stty`
  can't set them, and `socat` even resets a custom rate to 0;
- adds nothing to the Klipper source tree;
- has its own config file, `tft_bridge.conf`, instead of a `[tftbridge]` section.

Upgrading from version 1: see [Upgrading from version 1](#upgrading-from-version-1).

## Files

| File | Purpose |
|---|---|
| `tft_bridge.py` | the bridge (Python 3 + pyserial, uses Klipper's virtualenv) |
| `tft_bridge.conf.example` | all settings with their defaults; `install.sh` copies it to `tft_bridge.conf` |
| `install.sh` | installs, updates or removes the `tft-bridge` systemd service |
| `tft_macros.cfg` | Klipper macros that translate TFT G-codes (`G29`, `G30`, `G34`, `M18`/`M84`, `M24`, `M25`, `M211`, `M280`, `M290`, `M420`, `M524`, `M851`) |
| `test/` | unit tests (`python3 -m unittest discover test`) |
| `supplements/` | captured TFT traffic and a working TFT43 `config.ini`, for reference |

## Requirements

- Klipper installed the usual way (KIAUH or similar) with `~/klippy-env`
- Klipper started with `-I ~/printer_data/comms/klippy.serial` (G-code pty) and
  `-a ~/printer_data/comms/klippy.sock` (API socket, also used by Moonraker). KIAUH does
  both by default: check `KLIPPER_ARGS` in `~/printer_data/systemd/klipper.env`.
- A free hardware UART on the host, wired to the TFT's serial port (TX↔RX, RX↔TX, GND)
- BTT TFT firmware with the serial port enabled at the same baud rate
- For the macros: `[pause_resume]` and `[virtual_sdcard]` (`M24`/`M25`), a `CANCEL_PRINT`
  macro (`M524`), `[bed_mesh]` (`G29`), `[z_tilt]` (`G34`), `[bltouch]` (`M280`), and
  `[respond]` for the TFT's "ABL Completed" message. Mainsail, Fluidd and Klippain
  configs include most of these.

## Step-by-step setup

### 1. Wire the TFT to the host

Connect the TFT's RS232/UART header (the one meant for the printer mainboard) to a UART
on the host: **TFT TX → host RX, TFT RX → host TX, GND → GND**. Don't connect 5 V when
both sides already have power. Both sides use 3.3 V logic.

Ideas for the hardware side: [K. Hui's original post](https://oldhui.wordpress.com/2024/01/28/using-btt-tft35-with-klipper-in-touch-mode/).

### 2. Enable the UART on the host

Find which UART you wired and make sure its device exists:

- **Armbian (Orange Pi, …):** add the UART overlay to `/boot/armbianEnv.txt`. Keep **all**
  overlays on **one** `overlays=` line, because a second `overlays=` line replaces the first:
  ```
  overlays=usbhost2 usbhost3 uart1
  ```
  Reboot. On H3/H5 boards `uart1` becomes `/dev/ttyS1`.
- **Raspberry Pi OS:** run `sudo raspi-config` → Interface Options → Serial Port. Answer
  **No** to "login shell over serial" and **Yes** to "serial port hardware enabled",
  then reboot. The device is `/dev/serial0` (→ `ttyAMA0` or `ttyS0`).

Check that the device exists, for example `ls -l /dev/ttyS1`.

### 3. Set the baud rate on the TFT

In the TFT menu (*Settings → Connection*), or in its `config.ini`, set the serial port the
host is wired to to the same baud rate the bridge uses. The default is **250000**
(`serial_port:P1:8` in `config.ini`).

### 4. Copy the bridge onto the host

Put this folder into your Klipper config directory, next to `printer.cfg`:

```sh
git clone https://github.com/hunterius-prime/TFTBridge.git ~/printer_data/config/tft-bridge
```

(or copy it there with `scp -r`).

### 5. Add the macros to your Klipper config

In `printer.cfg` (or your overrides file):

```ini
[include tft-bridge/tft_macros.cfg]
```

Delete the macros your printer has no hardware for: `G34` without `[z_tilt]`, `M280`
without `[bltouch]`, `G29` without `[bed_mesh]`.

### 6. Install the service

Run this as the user that runs Klipper (not root; the script uses `sudo` itself):

```sh
sh ~/printer_data/config/tft-bridge/install.sh
```

Other device or baud rate on the first install, or another Klipper service name (e.g. a
KIAUH multi-instance `klipper-1`):

```sh
TFT_DEVICE=/dev/ttyAMA0 TFT_BAUD=115200 KLIPPER_SERVICE=klipper sh ~/printer_data/config/tft-bridge/install.sh
```

The script:

1. creates `tft_bridge.conf` from the example, if it doesn't exist yet;
2. checks for Klipper's Python, the TFT device, the Klipper service, the pty and the API
   socket, and checks the config file;
3. installs pyserial into `~/klippy-env` if it's missing;
4. disables a login console on the TFT UART;
5. retires the version 1 `tftbridge.py` extra, if present;
6. writes `/etc/systemd/system/tft-bridge.service`, enables it and starts it.

### 7. Restart Klipper and check

```sh
sudo systemctl restart klipper
systemctl status tft-bridge
journalctl -u tft-bridge -f
```

You should see `bridging /dev/ttyS1 @250000 <-> …/klippy.serial (/dev/pts/N)`. Power-cycle
the TFT: it should connect and show live temperatures within a few seconds.

## Configuration

`tft_bridge.conf` sits next to `tft_bridge.py` and is read at start. It is optional:
missing values use the defaults shown in `tft_bridge.conf.example`. Typos in option names
stop the bridge with an error in the log. After a change:

```sh
sudo systemctl restart tft-bridge
```

| Section / option | Default | Purpose |
|---|---|---|
| `[bridge] tft_device` | `/dev/ttyS1` | serial port wired to the TFT |
| `tft_baud` | `250000` | must match the TFT's setting |
| `klipper_device` | `~/printer_data/comms/klippy.serial` | Klipper's G-code pty (`-I`) |
| `klipper_socket` | `~/printer_data/comms/klippy.sock` | Klipper's API socket (`-a`) |
| `wait` | `30` | seconds to wait for `klippy.serial` at start |
| `trace` | `no` | log every byte in both directions |
| `stub_commands` | `M92 M500 M503` | Marlin-only commands answered with a plain `ok` |
| `[printer] machine_type` | `3D Printer` | name shown on the TFT's info screen |
| `extruder_count` | `1` | reported in `M115` |
| `[capabilities]` | see the example | reported to the TFT as `Cap:<NAME>:<value>`; any Marlin capability can be added |

Command line options (`--tft`, `--baud`, `--klipper`, `--socket`, `--wait`, `--trace`)
override the file; `--check` only prints the resulting settings.

### What the bridge answers itself

| TFT sends | Bridge answers | Why |
|---|---|---|
| `M115` | `FIRMWARE_NAME:Klipper <version> …` plus the `Cap:` lines | Klipper's own reply has no capabilities, so the TFT would hide its probe and leveling menus and offer to save settings to an EEPROM Klipper doesn't have |
| `M220`, `M221` (no value) | `FR:<speed>%` / `E0 Flow: <flow>%`, read from Klipper | Klipper treats a bare `M220`/`M221` as "reset to 100 %" |
| `M92`, `M500`, `M503` | `ok` | Marlin-only; Klipper would log "Unknown command" each time the TFT sends them (on connect, after homing and leveling) |

In the other direction, Klipper's replies go to the TFT unchanged, except for the words
"Mesh Bed Leveling" (also "Auto …" / "Unified Bed Leveling"), which become "Bed mesh
calibration". The TFT looks for these words in every reply to detect the leveling type:
Klipper's "Mesh Bed Leveling Complete" after a mesh would switch the TFT from its ABL menu
(with Z Align) to manual mesh leveling until its next power-on.

Everything else from the TFT goes to Klipper unchanged (line numbers and checksums too). `M220 S…` and
`M221 S…` with a value still go to Klipper. If the API socket isn't reachable, the speed
and flow queries get a plain `ok`, so the values are never reset.

## Probe offset

The TFT's *P Offset* screen is Marlin's probe offset wizard. With the macros in
`tft_macros.cfg` it works like this:

1. Switch it **ON**. The TFT homes, clears the bed mesh, probes the bed center (`G30`) and
   puts the nozzle there at "probe offset + shim" height. *Shim* is the TFT's `level_z_pos`
   setting (default 0.2 mm, the thickness of a sheet of paper).
2. Jog the nozzle down with the arrows until the paper just drags. The large number is the
   probe offset in Marlin's sign (negative), the value Klipper calls `z_offset` without the
   minus sign.
3. Switch it **OFF** (homes again).

Klipper can't change `z_offset` while it runs, so every step is only shown in the Klipper
console:

```
// TFT probe offset: z_offset 1.480 (configured 1.540, not changed)
```

The last line is the result. To use it, put it into `z_offset` of your `[bltouch]` or
`[probe]` section and restart Klipper. Until then Klipper keeps the configured value, and
the TFT shows that value again when it next connects or starts the wizard. The *Save* button
does nothing (Klipper has no EEPROM).

`G30` (also used by *Level Corner*) needs `[bltouch]` or `[probe]`, and `RESPOND` needs
`[respond]`.

## Babystep

The TFT's *Babystep* screen (also on the print screen) sends `M290 Z<step>` for every tap.
The `M290` macro turns that into `SET_GCODE_OFFSET Z_ADJUST=<step>`: the nozzle moves right
away when Z is homed, and the console shows the total:

```
// TFT babystep: G-code Z offset -0.050
```

It's a G-code offset, so it isn't saved: a restart or a `SET_GCODE_OFFSET Z=0` in your start
macro resets it, and the TFT's *Save* button does nothing. To keep it, set
`z_offset = z_offset − babystep total` (babystep −0.05 with `z_offset: 1.54` gives 1.59) and
restart Klipper. `Z_OFFSET_APPLY_PROBE` + `SAVE_CONFIG` does the same, but only when `z_offset`
is in `printer.cfg` itself: Klipper refuses to `SAVE_CONFIG` a value that comes from an
included file (Klippain keeps it in `overrides.cfg`).

## Updating

```sh
cd ~/printer_data/config/tft-bridge && git pull && sh install.sh
```

Your `tft_bridge.conf` is not part of the repo, so updates keep it. Compare it with the
new `tft_bridge.conf.example` for new options.

## Upgrading from version 1

1. Note your `[tftbridge]` settings, then delete that section from your Klipper config.
   The old `tftbridge.cfg` with the macros is replaced by `tft_macros.cfg`: change the
   `[include tftbridge.cfg]` line to `[include tft-bridge/tft_macros.cfg]` and delete the
   old file.
2. Follow steps 4 and 6 above. `install.sh` moves the old `klippy/extras/tftbridge.py` to
   `~/tftbridge.py.bak`.
3. Carry your old settings over into `tft_bridge.conf`:

   | v1 `[tftbridge]` | v2 `tft_bridge.conf` |
   |---|---|
   | `tft_device`, `tft_baud`, `klipper_device` | same names in `[bridge]` |
   | `tft_timeout`, `klipper_timeout`, `klipper_baud` | not needed any more |
   | `machine_extruder_count` | `[printer] extruder_count` |
   | `machine_zprobe` | `[capabilities] Z_PROBE` |
   | `machine_autolevel` | `[capabilities] AUTOLEVEL` |
   | `machine_autoreport_pos`, `machine_autoreport_temp` | `[capabilities] AUTOREPORT_POS`, `AUTOREPORT_TEMP` (leave at 0) |

4. Restart Klipper (`sudo systemctl restart klipper`).

## Uninstall

```sh
sh ~/printer_data/config/tft-bridge/install.sh --uninstall
```

Then remove the `[include tft-bridge/tft_macros.cfg]` line.

## Troubleshooting

| Symptom | Check |
|---|---|
| Service restarts every few seconds | `journalctl -u tft-bridge`. "No such file" on the TFT device → UART not enabled (step 2). Timeout on `klippy.serial` → Klipper isn't started with `-I`. "config error" → fix `tft_bridge.conf`. |
| Bridge runs, TFT shows no data | TX/RX swapped, baud rate differs between TFT and bridge, or the TFT port is disabled in its settings |
| Garbage characters | baud rate mismatch |
| "Permission denied" on the device | the device must belong to group `dialout` (the service adds this group itself) |
| `klippy API … failed` in the log | Klipper isn't started with `-a …/klippy.sock`, or `klipper_socket` points elsewhere. Speed/flow then show the TFT's last value. |
| TFT menus missing (probe, leveling) | the TFT reads the capabilities only at its first connection after power-on: power-cycle the TFT |
| Bed Leveling screen titled "Mesh Bed Leveling" (MBL), no Z Align | the TFT saw "Mesh Bed Leveling" in a Klipper message before bridge 2.0.2: update, then power-cycle the TFT |
| `Unknown command:"T0"` | single-extruder printer: add `T0` to `stub_commands` |
| `Unknown command` messages in Klipper | the TFT sends Marlin codes Klipper lacks. Add a macro to `tft_macros.cfg` (an empty one is fine), or add the code to `stub_commands`. |

To see the traffic, set `trace: yes` (or stop the service and run
`~/klippy-env/bin/python tft_bridge.py --trace`), then `journalctl -u tft-bridge -f`.

Klipper's own `RESTART` / `FIRMWARE_RESTART` keep the same pty, so the bridge keeps
running. A restart of the Klipper *service* restarts the bridge too.

## Limitations

- Printing from the TFT's SD card or USB stick sends the file line by line through the
  TFT. Lines are limited to 100 characters (including the line end), so a long
  `START_PRINT …` line can break the print. Printing from Klipper's file list is not
  affected.
- Not every menu of the Marlin-oriented TFT firmware has a Klipper equivalent. Report what
  doesn't work.

## Development

Unit tests need only Python 3 (no Klipper, pyserial or TFT). The Unix socket and pty
tests run on Linux and are skipped elsewhere:

```sh
python3 -m unittest discover test
```

## Credits

Based on the idea and the original `tftbridge.py` Klipper extra by K. Hui
([oldhui.wordpress.com](https://oldhui.wordpress.com/2024/01/28/using-btt-tft35-with-klipper-in-touch-mode/)).
Authors: K. Hui, Hunterius.
