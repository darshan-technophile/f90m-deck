# Greda OS (GerdaOS) on the Jio F90M — porting & flashing notes

How Darshan got GerdaOS running on the JioPhone F90M, 2026-12-26.
F90M Deck was built and verified working on the phone afterwards —
the reward at the end of the port.

- BananaHackers' resources made the port much easier than starting from scratch.
- Getting it to boot took switching between multiple `boot.img` images
  before finding the one that worked (the matched GerdaOS pair below).
- Keyboard mappings were wrong out of the box; fixed by replacing the
  keylayout files with the ones from the original F90M firmware
  (section 3) before flashing.
- Once `system.new.img` is patched, the same image can be flashed to
  additional F90M units without re-patching — that's the plan for the
  second Jio phone.

> **Warning:** EDL flashing can brick the phone. The sector offsets below
> are for this F90M; verify them against your own partition layout before
> writing anything, and keep the stock QFIL package around for rollback
> (section 7).

---

## 1. Device & Partition Baseline

* **Device:** JioPhone F90M (`MSM8905` / `MSM8909` family, ARMv7 Cortex-A7).
* **Working Baseline:** Stock QFIL (`qfil/rawprogram_unsparse.xml` + `patch0.xml`) and **GerdaOS** (with keylayout patches).
* **EDL Tooling:** `edl.py` (V3.62) inside `~/edl/.venv` using firehose loader `qfil/prog_emmc_firehose_8909_ddr.mbn`.
* **Critical Sector Offsets (eMMC):**
  * `boot` partition: sector **`396384`**
  * `system` partition: sector **`461920`** (800 MiB / `838860800` bytes, raw `ext4`)

---

## 2. Entering EDL Mode (`05c6:9008`)

* **Key Combo Method:** Pull the battery for ~5–10 seconds, reinsert it, hold **`*` + `#`** (or **Up + Down** depending on board revision), and plug in USB. The screen stays **completely black**.
* **ADB Method (if phone boots normally):** Dial `*#*#33284#*#*` to enable ADB, then run:
  ```bash
  adb reboot edl
  ```
* **Verify on Linux:**
  ```bash
  lsusb
  ```
  Look for Qualcomm `05c6:9008` (HS-USB QDLoader 9008).
* **Gotcha ("No command" gear screen):** Holding **Up + Power** boots into standard **Android/KaiOS Recovery Mode**, not EDL. To reveal the recovery menu, hold **Power** and tap **Up** once.

---

## 3. Patching Keylayouts Before Flashing `system.new.img`

The `updater-script` in F90M ports often expects to overlay F90M-specific files from a `system/` folder onto `system.new.img`. When flashing raw images over EDL, you must loop-mount `system.new.img` and copy the `.kl` keylayout files (such as `matrix_keypad_4105.kl` and `qpnp_pon.kl`) manually first:

```bash
mkdir -p /tmp/rom_sys
sudo mount -o loop,rw /path/to/system.new.img /tmp/rom_sys
sudo cp -f /path/to/overlay/system/usr/keylayout/*.kl /tmp/rom_sys/usr/keylayout/
sudo chmod 644 /tmp/rom_sys/usr/keylayout/*.kl
sync
sudo umount /tmp/rom_sys
```

*(Once patched, you do not need to re-patch the same `system.new.img` to flash additional F90M units.)*

---

## 4. Flashing Working GerdaOS via EDL

```bash
cd ~/edl && source .venv/bin/activate
python3 edl.py ws 396384 ~/Downloads/GerdaOS_Jio_F90M/boot.new.img --memory=emmc --loader=qfil/prog_emmc_firehose_8909_ddr.mbn
python3 edl.py ws 461920 ~/Downloads/GerdaOS_Jio_F90M/system.new.img --memory=emmc --loader=qfil/prog_emmc_firehose_8909_ddr.mbn
```

* Wait for both writes to hit `100.0%`.
* Unplug USB, pull the battery for ~10 seconds, reinsert, and press **Power**.
* **Bluetooth quirk:** If Bluetooth does not appear or work immediately on the first boot, reboot the phone once—it initialized properly after a reboot.

---

## 5. Enabling ADB & Sideloading Apps

### Enable ADB on the Phone
1. Open the **Dialer** and dial `*#*#33284#*#*` (or `*#*#DEBUG#*#*`).
2. Confirm the **bug icon** appears in the status bar.
3. Verify **Settings → Device → Developer → Debugging** is set to **ADB and DevTools**.

### Fix Linux Permissions (if `adb devices` shows `no permissions`)
```bash
echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="05c6", MODE="0666", GROUP="plugdev"' | sudo tee /etc/udev/rules.d/51-kaios.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
adb kill-server && adb start-server
adb devices
```

### Sideloading Methods
* **Option 1 — GerdaPkg (No PC required):** Copy KaiOS `.zip` apps to the MicroSD card (or run `adb push /path/to/app.zip /sdcard/`), open **GerdaPkg** on the phone, and install.
* **Option 2 — `gdeploy` via USB:**
  ```bash
  adb forward tcp:6000 localfilesystem:/data/local/debugger-socket
  npm install -g gdeploy
  gdeploy install /path/to/app.zip
  ```

### Where to Get Apps
* **BananaHackers Store:** `https://store.bananahackers.net/`
* **BananaHackers GitHub:** `https://github.com/bananahackers`
* **Akeru App Collection (Wiki):** `https://wiki.bananahackers.net/en/devices/akeru-app-collection`

*(Note: OmniSD/installer `.zip`s contain `application.zip`, `update.webapp`, and `metadata.json`; app-only `.zip`s contain `manifest.webapp` directly.)*

---

## 6. Key Technical Lesson: Why Wi-Fi Failed on the Nokia 8110 4G Port

On the tested `KaiOS_2.5.1_for_Jio_F90M` build:
* The Pronto/WCNSS firmware loaded cleanly (`wcnss: received WCNSS_CBC_COMPLETE_IND from FW`).
* However, `wlan.ko` failed to load with `disagrees about version of symbol ... (err -22)` because of a **`vermagic` / `modversions` CRC mismatch**:
  * Running kernel (`uname -r`): `3.10.49`
  * Both `/system/lib/modules/wlan.ko` and `/system/lib/modules/pronto/pronto_wlan.ko`: `3.10.49-ged30a3ac166-00780-g9b74255b72e`
* **Takeaway:** Always keep `boot` and `system` from a matched build pair. Do not use `insmod -f` / `modprobe --force` to bypass `modversions` on `MSM8905`.

---

## 7. Quick Diagnostic Commands

* **Check Wi-Fi driver & modules:**
  ```bash
  adb shell "uname -r; dmesg | grep -iE 'wlan|wifi|wcnss|cnss|pronto'; modinfo /system/lib/modules/wlan.ko"
  ```
* **Check Bluetooth status & `rfkill`:**
  ```bash
  adb shell "getprop | grep -iE 'bt|bluetooth'; ps | grep -iE 'bt|hci|wcnss|smd'; ls /sys/class/rfkill/*/state /sys/class/rfkill/*/type 2>/dev/null"
  ```
* **Check live keypad events:**
  ```bash
  adb shell getevent -l
  ```
* **Full Stock Rollback:** Flash `qfil/rawprogram_unsparse.xml` with `patch0.xml` using `edl.py qfil`.