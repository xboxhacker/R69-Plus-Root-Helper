# ADB Wi‑Fi Connect + Terminal (R69 Plus Root Helper)

**Version: 1.1.0**

A small Tkinter GUI for connecting to an Android device over **Wireless
Debugging (ADB over Wi‑Fi)**, with a **real interactive terminal** and a
step‑by‑step **rooting helper** aimed at the **R69 Plus TV box
(Allwinner H728, Android 14)**.

The terminal runs **one command at a time** and streams output (with an explicit
root mode), which is what the rooting flow needs on Windows without a PTY.

On every launch the app shows a **disclaimer** you must accept before continuing.
Rooting and flashing are at your own risk — see [Disclaimer](#disclaimer) below.

---

## Requirements

- **Python 3.8+** with Tkinter (bundled with the standard Windows/macOS
  installers; on Linux install `python3-tk`).
- **ADB (Android platform‑tools) 1.0.41+**. Older builds (e.g. the `adb.exe`
  bundled with PhoenixSuit, v1.0.31) **do not support wireless pairing** and the
  Pair buttons stay greyed out. In the **ADB Tools** tab, click **Install ADB**
  to fetch Google's current build, or **Set ADB Path** to point at a newer
  `adb.exe` you already have.

## Run

```bash
python adb-wifi.py
```

On startup you must accept the **disclaimer** dialog (**I Accept**) or choose
**Quit**. The window title, status bar, and terminal banner show the current
version (e.g. `v1.1.0`).

The app itself needs no third‑party packages. (Generating the quickstart PDF is
optional and uses `fpdf2`; see *Quickstart PDF* below.)

---

## Saved settings

The IP, connect port, pairing port, pairing code, and chosen ADB path are saved
automatically to **`adb-wifi-config.json`** (next to the script) as you edit them,
and reloaded on the next launch. Delete that file to reset to defaults.

## Interface (tabs)

The window is organised as tabs, with the **Terminal always visible** below them:

- **Connection** — device IP / ports / pairing code, Pair & Connect, Status,
  Refresh Devices, Kill ADB Server.
- **Rooting** — the numbered R69 Plus step buttons, Back up all partitions,
  Patch with Magisk, ★ Auto Magisk, Guide / Notes.
- **Launcher** — List Launchers, Set Default Home, Disable / Enable Package.
- **ADB Tools** — Install ADB, Update ADB, Set ADB Path, and the active ADB path.
- **Terminal** (always shown) — Root mode (su -c) toggle, adb root, adb unroot,
  Test root, Interrupt, Clear.

---

## Connecting over Wi‑Fi

On the box: **Settings → System → Developer options → Wireless debugging → ON**.

1. Tap **Pair device with pairing code** → note the **IP**, **pairing port**,
   and **6‑digit code**.
2. Back on the main Wireless debugging screen, note the **connect port** under
   *"Connect to this device"* (this is a **different** port from the pairing
   port).
3. In the app, fill the fields and click **Pair & Connect** (or **Pair Only**
   then **Connect Only**).
4. Click **Start Shell** to open the interactive terminal.

> Tip: a USB keyboard plugged into the box makes reading the codes and toggling
> settings far easier than the remote.

---

## The terminal

The terminal runs **one command at a time and streams the output**. This is
deliberate: a single persistent `adb shell` over a pipe has no PTY, so Android
**block-buffers** its output and the terminal appears frozen (commands seem to do
nothing). One-shot execution always shows output and makes the privilege level
obvious.

- Type a command and press **Enter**. Output streams live.
- The prompt shows your mode: **`adb $`** (normal) or **`adb #`** (root).
- **`su`** toggles **root mode** on (commands then run as `su -c '<cmd>'`);
  **`exit`** toggles it off. Or use the **Root mode (su -c)** checkbox.
- Prefix a line with **`!`** to run it on your **PC**, e.g.
  `!adb pull /data/local/tmp/init_boot_b.img`.
- **Up/Down** = history. **Ctrl+C** = copy selection / interrupt the running
  command. **Ctrl+L** = clear.

### Which kind of root do I have? (Test root)

Click **Test root**. It reports:

- `adb shell id -> uid=0` -> **adbd is already root** (see *adb root* below).
  Use **Normal** mode; `dd` works with no `su`.
- `su -c id -> uid=0` -> **su works** (Magisk/rooted). Turn on **Root mode**.
- neither -> **no root yet** (stock/locked); use `adb root` or the
  fastboot/firmware route.

### adb root (dev / userdebug builds)

The R69 Plus firmware includes a **dev build**. On eng/userdebug builds,
**`adb root`** restarts `adbd` as uid 0 — then the plain shell is root and you can
`dd` partitions **without `su` and without Magisk-flashing first**. The **adb
root** button does this (and reconnects over Wi-Fi); **adb unroot** reverts it.
If `adb root` says *adbd cannot run as root in production builds*, that path is
closed and you use `su` (if rooted) or fastboot.

---

## Rooting the R69 Plus (Android 14, Allwinner H728)

> ⚠️ **Read every command before running it.** `dd` to the wrong partition can
> hard‑brick the box. The two `dd` *flash* steps are inserted onto the input
> line but **not** run automatically — you press Enter yourself after checking.

### The root gate (read this first)

The numbered buttons do **not** create root out of nothing. Steps **4 (Dump)** and
**8 (Flash)** use `dd`, which **requires root**. Click **Test root** (terminal
toolbar) first — it decides your path:

1. **`adb root` works** (dev/userdebug build): click **adb root**, confirm
   `id -> uid=0`. Now `dd` works in **Normal** mode — no `su`, no Magisk needed to
   read/write partitions. This is often the easiest path on this box.
2. **`su` works** (already Magisk-rooted): turn on **Root mode (su -c)** and run
   the `dd` steps.
3. **Neither**: locked stock box — you can't `dd`. Use the **fastboot / firmware
   route** (see *"If su doesn't work"*).

So: **Test root / try `adb root` first**, then follow the order below.

### Correct order (when `su` works)

Each button drops the matching command onto the terminal input line (safe,
read‑only ones run immediately).

1. **Slot suffix** — `getprop ro.boot.slot_suffix` → active slot, e.g. `_b`. On
   Android 14 you usually patch **`init_boot_<slot>`**, not `boot_<slot>`.
2. **Become root** — `su`. Confirm you get a `#`. *(This is the make‑or‑break
   step.)*
3. **List by-name** — `ls -l /dev/block/by-name/`. **Confirm the exact partition
   name** and adjust later steps if it differs from `init_boot_b`.
4. **Back up all partitions** — safety copy before any `dd` (see below).
5. **Dump init_boot** (step 4 button) — `dd if=/dev/block/by-name/init_boot_b of=/data/local/tmp/init_boot_b.img`
6. **Fix perms** (step 5 button) — `chmod 666 /data/local/tmp/init_boot_b.img`
7. **★ Auto Magisk** — downloads Magisk, installs the app, and produces
   `/data/local/tmp/magisk_patched.img`. *(Manual alternative: step 6 Pull →
   patch on a phone → step 7 Push.)*
8. **Flash patched** (step 8 button) — `dd if=/data/local/tmp/magisk_patched.img of=/dev/block/by-name/init_boot_b`
9. **Reboot** (step 9 button). Then open the Magisk app, follow the prompts, and
   reboot once more. You're rooted.

Summary: **1, 2, 3 → Back up → 5(Dump), 6(Fix perms) → Auto Magisk → 8(Flash),
9(Reboot).**

### Back up first!

Before flashing anything, click **Back up all partitions**. It dumps the small
boot‑type partitions for the active slot (`boot`, `init_boot`, `dtbo`,
`vbmeta`, `vbmeta_system`, `recovery`, `vendor_boot`) to `/data/local/tmp`,
pulls them to a folder you choose, and cleans up the on‑device copies.

**Keep those images off‑device** — they are your recovery/unbrick set. (This
step also needs root.)

### One-click: Auto Magisk (download + install + patch)

The **★ Auto Magisk** button does the whole Magisk stage for you:

1. Queries the GitHub API for the **latest Magisk release** and downloads the
   APK ([topjohnwu/Magisk](https://github.com/topjohnwu/Magisk)).
2. Installs the **Magisk app** on the box (`adb install -r`).
3. Patches the boot image **on the box** and leaves
   `/data/local/tmp/magisk_patched.img` ready, plus pulls a copy to your PC.

You just pick the on-device image path and where to save the result. It does
**not** flash — you still write the patched image yourself with **Flash
patched** (needs root/su) or fastboot, then reboot and open Magisk.

### Patching without a second phone (on-device Magisk patch)

`magiskboot` is an Android/Linux binary with no official Windows build, so you
**can't** patch a boot image natively on Windows. But the box is arm64 Android,
so the patcher runs fine *there*. The **Patch with Magisk (on device)** button
automates this:

1. Download the **Magisk APK** from
   [topjohnwu/Magisk](https://github.com/topjohnwu/Magisk) to your PC.
2. Dump/back up the image first so `/data/local/tmp/init_boot_b.img` exists.
3. Click **Patch with Magisk (on device)** → pick the APK, confirm the on-device
   image path, and choose where to save the result on your PC.

The tool extracts the arm64 tools + `boot_patch.sh` from the APK, pushes them to
`/data/local/tmp/magisk_patch`, runs `boot_patch.sh` **on the box**, then leaves
`/data/local/tmp/magisk_patched.img` ready for the **Flash patched** button and
also pulls a copy to your PC.

> Patching needs **no root**. Only *flashing* the result (the `dd` step, or
> fastboot) needs root/bootloader access. If magiskboot reports *Permission
> denied* (some boxes mount `/data/local/tmp` noexec), patch with the Magisk
> **app** on the box instead — it can also "Select and Patch a File".

### Why the Magisk app crashes when patching from the SD card

Patching a `.img` you copied to a **removable SD card** often crashes the Magisk
app. The SD is FAT/exFAT with no Unix permissions or exec bit and a restricted
SELinux label, and Magisk has trouble reading/copying the image through it. Don't
fight it:

- **Best:** don't use the SD card. Keep the image in **internal storage** —
  ideally `/data/local/tmp/` (what the on-device patcher and **Auto Magisk** use).
  That's internal, exec-capable, and app-accessible.
- If you must hand a file to the Magisk app, copy it to `/sdcard/Download/`
  (internal, not the removable card) first:
  `cp /data/local/tmp/init_boot_b.img /sdcard/Download/`
- Or skip the app entirely and use **Patch with Magisk (on device)** / **Auto
  Magisk**, which run `boot_patch.sh` in `/data/local/tmp` — no GUI, no SD, no
  permission mess.

**Patch on internal storage, not the removable SD.** Then flash with `dd`
(if you have root via `adb root`/`su`) or via fastboot.

### Launcher Helper (make an OEM launcher stick)

These boxes often revert your home-launcher choice via a background service.

- **List Launchers** — shows all installed HOME activities (`package/activity`)
  and the current default.
- **Set Default Home** — runs `cmd package set-home-activity <package/activity>`.
- **Disable Package** — `pm disable-user --user 0 <pkg>`; disable the stock
  launcher so the system falls back to yours (install + set yours first!).
- **Enable Package** — re-enable anything you disabled.

These work without root. If the box *still* reverts the setting after reboot, a
persistent OEM service is rewriting it — you'll need root to disable that
service (that's the real reason to root this box).

### If `su` doesn't work

If the stock firmware won't grant root over ADB, you can't `dd` partitions from
the box directly. The usual alternative on Allwinner H728 is to obtain
`init_boot` from the firmware image, patch it in Magisk, and flash via the
bootloader / a PC flashing tool (e.g. fastboot or an Allwinner PhoenixSuit /
LiveSuit‑style tool). Firmware for this box (including a dev build with UART
enabled) is archived here:
<https://archive.org/download/android-tvbox-r69plus-allwinner-h728>.

---

## De‑spyware notes

The stock system ships with custom, repackaged apps (Netflix, Prime, YouTube,
etc.) and network config that phones home. General approach:

- Remove/disable the bundled repackaged apps; install originals or ReVanced
  builds instead.
- Unrooted: put the box on an **isolated / guest Wi‑Fi**, point it at a good
  **DNS / DoT** resolver, and note that the device's baked‑in network config
  may need **IP whitelists** so services like Prime still connect.
- Rooted: replace `hosts` / `iptables` rules; a background daemon on this
  firmware actively blocks VPNs and traffic‑privacy tools, so expect to whitelist
  service IPs.

---

## Quickstart PDF

A one‑page cheat sheet lives at **`QUICKSTART.pdf`**. To regenerate it:

```bash
python -m pip install fpdf2
python make_quickstart_pdf.py
```

---

## Disclaimer

**Rooting, flashing partitions (`dd` / Magisk / fastboot), and disabling system
packages can permanently damage (“brick”) your device, wipe data, void
warranties, or leave the device unbootable.**

By using this software you agree that:

- **You** are solely responsible for every command you run and every partition
  you write.
- You will keep **verified backups** of critical partitions **before** flashing.
- You will confirm the **correct partition name and slot** before using
  **Flash patched image** or any `dd` write.
- The **author(s) of this tool are not responsible** for any loss, damage, data
  loss, warranty voidance, or bricked devices resulting from use of this
  software.

This tool is provided **as‑is**, with **no warranty** of any kind. The app shows
this disclaimer on every startup; you must click **I Accept** to continue, or
**Quit** to exit without using the tool.
