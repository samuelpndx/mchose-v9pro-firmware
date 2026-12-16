# MCHOSE V9 Pro — Firmware Patches & Linux OTA Flasher

Reverse-engineered firmware patches and a standalone Linux `hidraw` OTA flashing tool for the **MCHOSE V9 Pro** wireless headset and its 2.4 GHz USB dongle (`291d:385d`, C-Media / Actions Semiconductor SoC).

Everything in this repository uses Python's standard library only — no external packages required.

---

## Disclaimer

I do not work for MCHOSE, C-Media, Actions Semiconductor, or any hardware vendor. I built these tools to fix annoyances I ran into with my own headset and dongle, and I am sharing them in case they help someone else with the same problems.

**Use everything here strictly at your own risk.** Flashing modified firmware to a headset or USB dongle always carries a risk of bricking the device, especially on the dongle (which has no external recovery button if it fails to enumerate over USB). I provide no warranty and take no responsibility for damaged hardware, data loss, or voided warranties.

---

## Choose What You Want to Do

You do not need to apply everything. Pick only the fix you want:

| Goal | Target | Prebuilt Binary / Build Command | Flash Command |
| :--- | :--- | :--- | :--- |
| **Remove mic voice prompts without cutting audio** *(keeps stock EQ)* | Headset (`1015`) | `firmware-patched/v9pro_headset_1015_no_mic_cut.bin` | `sudo python3 flash_v9pro.py --flash firmware-patched/v9pro_headset_1015_no_mic_cut.bin` |
| **Remove mic voice prompts only** *(keeps brief mute cut)* | Headset (`1015`) | Build first: `python3 patch_silent_mic.py --mode silent` | `sudo python3 flash_v9pro.py --flash firmware-patched/v9pro_headset_1015_silent_mic.bin` |
| **Remove mic prompts (no cut) + JM-1 Tilt EQ** *(Music Mode only; Game Mode 1 & 2 stay stock)* | Headset (`1015`) | `firmware-patched/v9pro_headset_1015_jm1_tilt_no_mic_cut.bin` | `sudo python3 flash_v9pro.py --flash firmware-patched/v9pro_headset_1015_jm1_tilt_no_mic_cut.bin` |
| **JM-1 Tilt EQ only** *(keeps stock mic voice prompts)* | Headset (`1015`) | Build first: `python3 patch_jm1_eq.py --mic-mode none --dst firmware-patched/v9pro_headset_1015_jm1_only.bin` | `sudo python3 flash_v9pro.py --flash firmware-patched/v9pro_headset_1015_jm1_only.bin` |
| **Fix dongle low initial volume** *(PC reconnect & PS5)* | Dongle (`0013`) | `firmware-patched/v9pro_dongle_0013_vol_fix.bin` | `sudo python3 flash_v9pro.py --target dongle --flash firmware-patched/v9pro_dongle_0013_vol_fix.bin` |
| **Restore stock headset firmware** | Headset (`1015`) | `firmware-stock/v9pro_headset_1015.bin` | `sudo python3 flash_v9pro.py --flash firmware-stock/v9pro_headset_1015.bin` |
| **Restore stock dongle firmware** | Dongle (`0013`) | `firmware-stock/v9pro_dongle_0013.bin` | `sudo python3 flash_v9pro.py --target dongle --flash firmware-stock/v9pro_dongle_0013.bin` |

> **Linux users with low volume on dongle reconnect:** in addition to the dongle firmware fix, check the [Linux `alsactl` `PCM,1` note](#linux-note-alsactl-restoring-pcm1-at-29) below — ALSA can separately restore a hidden mono master control to `-20.13 dB` on plug-in.

---

## Fixes & Customizations

### 1. Mic Mute / Unmute Voice Prompts & Audio Dropout (Headset `tone.bin`)

**The problem:** Pressing the mute button plays *"Microphone on"* / *"Microphone off"* and interrupts whatever audio is currently playing.

**Root cause:** The headset stores voice prompts inside an encrypted Actions SDFS partition (`tone.bin` / `fw0_sdfs`). The two mic clips are `V_MICON.act` and `V_MICOFF.act`. Whenever the tone player finds the matching filename in SDFS, it ducks/cuts playback audio to play the clip.

**The fix (`patch_silent_mic.py`):**
- **`--mode skip` (recommended, default):** Renames `V_MICON.act` → `X_MICON.act` and `V_MICOFF.act` → `X_MICOFF.act` in the SDFS directory table and recalculates all `sum32` and `CRC32` checksums. Because the lookup misses cleanly, the tone player never triggers — **no voice prompt and no audio interruption**. All other 17 voice prompts, `app.bin`, `mbrec.bin`, and `param.bin` remain untouched.
- **`--mode silent`:** Keeps the filenames intact and replaces both clips with a valid 1-frame (196-byte) silent `.act` payload. This removes the spoken prompt while keeping the brief tone-player trigger.

---

### 2. Custom Music EQ: Δ JM-1 DF (-1 dB/oct Tilt) — Personal Preference (Headset `app.bin` / `alcfg.bin`)

**Why this exists:** This is **not a bug** — it is a personal tuning preference. The V9 Pro ships with three factory DSP profiles announced by voice as **Music Mode** (`alcfg.bin` `0x60`), **Game Mode 1** (`extcfg.bin` `0xf0`, internal label `Game`), and **Game Mode 2** (`extcfg.bin` `0xf1`, internal label `Custom`). I wanted a more neutral, JM-1-style tuning baked directly into the headset's onboard DSP so it sounds consistent across Linux, PS5, and Android without relying on software EQ.

**Reference measurements & averaging:**
- Two separate IEC 711 frequency response curves (stored in [`measurements/`](measurements/)) were normalized at 400–1000 Hz (1/6 octave smoothing) and averaged **50/50** to compute the EQ target (RMS difference between the two stock curves across 20 Hz–8 kHz is `2.20 dB`):
  1. **`@boizoff` (2.4 GHz wireless, No EQ, L/R average):** [`boizoff.squig.link/headphones/?share=V9_PRO_(noEQ)`](https://boizoff.squig.link/headphones/?share=V9_PRO_(noEQ)) (`measurements/@boizoff Mchose V9 Pro (2.4GHz wireless connection, No EQ) L.txt` and `R.txt`).
  2. **`MCHOSE V9 PRO.txt`:** [`freqgraph.com/mchose/v9-pro`](https://freqgraph.com/mchose/v9-pro) (`measurements/MCHOSE V9 PRO.txt`).
- Inside `app.bin` (chunked raw LZMA1, magic `ACTHHTCA`), an embedded SDFS at `0x0BB348` holds `alcfg.bin`, where item `0x60` defines the 20-band 48 kHz PEQ for the **Music** profile.

**What was adjusted (`patch_jm1_eq.py`):**
- Compensates for the factory `0x60` DSP curve and replaces it with a **13-band peaking PEQ** targeting **Δ JM-1 DF (Tilt -1 dB/oct)**, with a **`-3.4 dB` preamp** (maximum composite boost is `+3.34 dB`, preventing digital clipping):
  - `22 Hz`: `-4.3 dB` (Q 0.9), `74 Hz`: `-5.5 dB` (Q 1.2), `140 Hz`: `-6.6 dB` (Q 1.0), `229 Hz`: `-5.8 dB` (Q 1.0)
  - `440 Hz`: `+4.8 dB` (Q 2.3), `715 Hz`: `-6.5 dB` (Q 1.5), `1227 Hz`: `+6.1 dB` (Q 2.3), `1551 Hz`: `-1.6 dB` (Q 0.8)
  - `2050 Hz`: `+3.4 dB` (Q 2.3), `2777 Hz`: `+0.9 dB` (Q 2.2), `4472 Hz`: `+4.6 dB` (Q 2.4), `6000 Hz`: `-5.2 dB` (Q 1.3), `8632 Hz`: `+3.0 dB` (Q 1.2)
- **Estimated result (simulated, not re-measured):** Applying the digital PEQ delta to the 50/50 average lowers the **calculated** RMS deviation against Δ JM-1 DF (-1 dB/oct tilt) across 20 Hz–8 kHz from **`3.8 dB`** (stock) to **`0.53 dB`** (patched). **Only the two stock reference curves above are real IEC 711 measurements** — all "after" / patched curves shown in the plots below are mathematical estimates (reference curves + DSP biquad transfer function), not physical measurements taken on an acoustic rig. Real-world response can differ due to unit-to-unit variance, earpad seal, and individual ear anatomy.
- **Game Mode 1** (`0xf0`, internal label `Game`) and **Game Mode 2** (`0xf1`, internal label `Custom`) remain 100% factory stock so you can switch profiles on the headset to A/B compare or revert to stock tuning at any time.
- Recompresses only the two modified LZMA chunks (chunks 10 and 14), leaving all other chunks, `mbrec.bin`, and `param.bin` byte-for-byte identical.

![Estimated before and after JM-1 EQ calibration](jm1_before_after.svg)

<details>
<summary>Additional measurement & stock profile charts</summary>

![Comparison of IEC 711 measurements](v9pro_measurements_comparison.svg)
![Factory EQ profile curves](v9pro_eq_profiles.svg)

</details>

---

### 3. Dongle Low Initial Volume on Reconnect (PC) & Low Ceiling (PS5) (`app.bin`)

**The problem:** Every time the dongle powers on, its internal audio output starts quiet (~20 dB below maximum) even though the host OS reports 100% volume. On PC, stepping volume down by 1% forces it back to full volume; on PS5, the maximum volume ceiling remains stuck low even with both the console and headset wheel maxed out.

**Root cause (verified via ARM Thumb-2 disassembly of `v9pro_dongle_0013.bin`):**
1. At boot, `aduio_system_init()` (`0x31172`) calls `_audio_system_get_volume_config("USOUND_VOLUME", &audio_system[0x34])`.
2. `audio_system_set_stream_volume()` updates `audio_system[0x34]` in RAM only and never saves `USOUND_VOLUME` to NVRAM. On every boot, `property_get("USOUND_VOLUME")` fails and falls back to **`5` out of `16`** (`~ -19.5 dB`).
3. Immediately after, `usb_audio_init()` hardcodes UAC `GET_CUR` to `0xFFF0` (**100% / 151**) and `_tr_usound_init()` sets `cur_vol = 16`, without updating `audio_system[0x34]`.
4. Even if the host sends `SET_CUR(100%)`, `_usb_audio_event_callback_handle()` compares `host_level == cur_vol` (`16 == 16`) and drops the update. On hosts that control volume in software or send values rejected by the dongle's `[0xE3A0, 0xFFF0]` range check (such as PS5), the dongle DSP stays stuck at `5/16`.

**The fix (`patch_dongle_volume.py`):**
Replaces the single 4-byte `bl _audio_system_get_volume_config` call at `0x31178` in `aduio_system_init()` (`ff f7 70 fc`) with two Thumb-16 instructions (`10 20 08 70`):

```arm
; Before (v9pro_dongle_0013.bin @ 0x31172..0x3117c):
0x31172: 6821       ldr  r1, [r4, #0x0]        ; r1 = audio_system
0x31174: 4829       ldr  r0, [pc, #0xa4]       ; "USOUND_VOLUME"
0x31176: 3134       adds r1, #0x34             ; &audio_system->usound_volume
0x31178: f7ff fc70  bl   0x30a5c               ; falls back to 5/16 (~ -19.5 dB)

; After (0x31178..0x3117b):
0x31178: 2010       movs r0, #0x10             ; level 16/16 (100%, 0 dB)
0x3117a: 7008       strb r0, [r1, #0x0]        ; audio_system->usound_volume = 16
```

Only chunk 2 of `app.bin` is recompressed. `tone.bin`, `mbrec.bin`, and `param.bin` remain 100% original.

#### Linux Note: `alsactl` Restoring `PCM,1` at 29%
The dongle's UAC Feature Unit (`0a 24 06 09 01 01 03 02 02 00`) exposes both stereo channel volume (`PCM,0`, what KDE/GNOME/PipeWire show) and a mono master volume (`PCM,1`). If `/var/lib/alsa/asound.state` saved `PCM,1` at a low value (for example `44` = `-20.13 dB`), `alsactl restore` will overwrite the dongle's volume right after plug-in while your desktop still displays `100%`.

Check with `amixer -c PRO contents`. If `PCM Playback Volume, index=1` is below `151`, fix and persist it once:

```bash
amixer -c PRO sset PCM,1 100%
sudo alsactl store
```

#### Note on the Physical Volume Wheel
Over the 2.4 GHz dongle, the headset's physical scroll wheel only adjusts the headset's internal DAC/PA gain. It does not send HID Volume Up/Down events to the OS, so the OS slider and the wheel are independent by design on Linux, Android, and PS5.

---

## Firmware Provenance, Checksums & Safety

### Where the Stock Firmwares Come From
All files under `firmware-stock/` are unmodified binaries downloaded directly from MCHOSE's official OTA CDN (`https://cdn.mchose.com.cn/OTA/PC/prod/`):

- **Headset `1015` (`1.0.1.5`):** `.../otaFile/V9Pro/headset/1015.bin` → saved as `firmware-stock/v9pro_headset_1015.bin`
- **Dongle `0012` (`0.0.1.2_2507081808`):** backup from factory hardware → `firmware-stock/v9pro_dongle_0012.bin`
- **Dongle `0013` (`0.0.1.3_2606151128`):** `.../otaFile/V9Pro/dongle/0013_b0ab57.bin` → saved as `firmware-stock/v9pro_dongle_0013.bin`

### SHA-256 Checksums
You can verify the stock binaries against MCHOSE's official downloads, and verify that running the Python scripts locally reproduces the exact same patched binaries bit-for-bit:

```text
# Stock binaries (firmware-stock/)
4893aba8c1b8b6007c7bc4a6a7d5b4c449787773a4b720313e23e87eb4dc290b  firmware-stock/v9pro_headset_1015.bin
ded78b9312c2cadb3428cf92196a6bc312445a7a1b121e8dcfa4be26d5433041  firmware-stock/v9pro_dongle_0012.bin
e498be2680d65a7886d281fa996685e2f925bbbf7a6d63fc9417338a94a0ad3b  firmware-stock/v9pro_dongle_0013.bin

# Patched binaries (firmware-patched/)
978eb6c4b3f6e718b85c81fce899907cc26bfc3bca0928bc59e44143d9d6712f  firmware-patched/v9pro_headset_1015_no_mic_cut.bin
f86fce5ded70cfce5a7962e5c9c6d2011ce5b0401cf5d74f0c0e893be5611902  firmware-patched/v9pro_headset_1015_jm1_tilt_no_mic_cut.bin
03e94b1b163d07bc6722f4d7fda0b4180cd859eb60982b7ed997f7e409ba4b22  firmware-patched/v9pro_dongle_0013_vol_fix.bin
```

### Built-in Safety Checks
- **Bootloader untouched:** `mbrec.bin` is never modified in any patch.
- **Full AOTA verification:** Every patch script re-reads its output file from disk, validates AOTA header/payload `CRC32`, every partition `CRC32`, `ota.xml` sizes/CRCs, `app.bin` `sum32`, SDFS `sum32`, and asserts that untouched partitions are byte-for-byte identical.
- **Cross-flash protection:** `flash_v9pro.py` inspects `ota.xml` (`<cmedia_tx>y</cmedia_tx>`) before sending any OTA packet and refuses to flash a headset image with `--target dongle` or a dongle image with `--target headset`.
- **On-device verification:** The headset and dongle both verify the full AOTA `CRC32` before committing the update.

---

## Step-by-Step Guide (Linux)

### Prerequisites
- Linux with Python 3.10+ (standard library only).
- The 2.4 GHz dongle plugged **directly** into a USB port (avoid USB hubs during flashing).
- For headset flashing, the headset must be **powered on** and connected to the dongle over 2.4 GHz.

### 1. Check Connection & Current Versions (Read-Only)
```bash
sudo python3 flash_v9pro.py --check
```
Expected output:
```text
Using HID device: /dev/hidrawX
  dongle   version: 0013
  headset  version: 1015
```

### 2. Choose Your Option and Flash

> **Important:** Never unplug the dongle or turn off the headset while a transfer is in progress.
> - After a **headset** flash prints `SUCCESS!`, wait ~30 seconds and power the headset back on manually.
> - After a **dongle** flash prints `SUCCESS!`, wait ~10 seconds for it to reboot, then unplug and replug it.

#### Option A — Remove mic voice prompts AND stop audio cutting (stock EQ)
Uses the prebuilt `--mode skip` image:
```bash
sudo python3 flash_v9pro.py --flash firmware-patched/v9pro_headset_1015_no_mic_cut.bin
```

#### Option B — Remove mic voice prompts ONLY (keep brief audio cut, stock EQ)
Build the `--mode silent` image from stock `1015`, then flash it:
```bash
python3 patch_silent_mic.py --mode silent
sudo python3 flash_v9pro.py --flash firmware-patched/v9pro_headset_1015_silent_mic.bin
```

#### Option C — Remove mic voice prompts (no audio cut) + JM-1 Tilt EQ
Uses the prebuilt combined headset image (**Music Mode** = JM-1 Tilt; **Game Mode 1** & **Game Mode 2** remain stock):
```bash
sudo python3 flash_v9pro.py --flash firmware-patched/v9pro_headset_1015_jm1_tilt_no_mic_cut.bin
```

#### Option D — JM-1 Tilt EQ ONLY (keep stock mic voice prompts)
Build the EQ-only image with `--mic-mode none`, then flash it:
```bash
python3 patch_jm1_eq.py --mic-mode none --dst firmware-patched/v9pro_headset_1015_jm1_only.bin
sudo python3 flash_v9pro.py --flash firmware-patched/v9pro_headset_1015_jm1_only.bin
```

#### Option E — Fix dongle low initial volume ONLY (PC reconnect & PS5)
Flash the patched `0013` dongle firmware:
```bash
sudo python3 flash_v9pro.py --target dongle --flash firmware-patched/v9pro_dongle_0013_vol_fix.bin
```
On Linux, also ensure ALSA's saved mono master (`PCM,1`) is at 100%:
```bash
amixer -c PRO sset PCM,1 100%
sudo alsactl store
```

#### Option F — Apply EVERYTHING (Headset JM-1 EQ + silent mic without audio cut + Dongle volume fix)
1. Flash the headset first (wait ~30 seconds after `SUCCESS!` and turn the headset back on):
   ```bash
   sudo python3 flash_v9pro.py --flash firmware-patched/v9pro_headset_1015_jm1_tilt_no_mic_cut.bin
   ```
2. Flash the dongle (wait ~10 seconds after `SUCCESS!`, then unplug and replug it):
   ```bash
   sudo python3 flash_v9pro.py --target dongle --flash firmware-patched/v9pro_dongle_0013_vol_fix.bin
   ```
3. On Linux, make sure `PCM,1` is saved at 100%:
   ```bash
   amixer -c PRO sset PCM,1 100%
   sudo alsactl store
   ```

### 3. Build the Prebuilt Binaries Yourself (Optional)
If you prefer not to trust prebuilt binaries, regenerate them directly from `firmware-stock/` and compare the SHA-256 hashes against the table above:
```bash
python3 patch_silent_mic.py --mode skip
python3 patch_jm1_eq.py
python3 patch_dongle_volume.py
sha256sum firmware-patched/*.bin
```

### 4. Restore Stock Firmware
```bash
# Restore headset to stock 1.0.1.5
sudo python3 flash_v9pro.py --flash firmware-stock/v9pro_headset_1015.bin

# Restore dongle to stock 0.0.1.3
sudo python3 flash_v9pro.py --target dongle --flash firmware-stock/v9pro_dongle_0013.bin
```

---

## Repository Structure

```text
.
├── README.md
├── aota_utils.py                                   # Shared Actions AOTA, 32B block cipher, SDFS, and LZMA helpers
├── flash_v9pro.py                                  # Linux hidraw OTA tool (--check, --target headset|dongle, --flash)
├── patch_silent_mic.py                             # Headset tone.bin patcher (--mode skip | silent)
├── patch_jm1_eq.py                                 # Headset Music PEQ (alcfg.bin 0x60) + optional mic patcher
├── patch_dongle_volume.py                          # Dongle app.bin initial USOUND_VOLUME (5/16 -> 16/16) patcher
├── jm1_before_after.svg                            # Frequency response before/after JM-1 EQ patch
├── v9pro_measurements_comparison.svg               # Comparison of IEC 711 measurements
├── v9pro_eq_profiles.svg                           # Stock Music / Game / Custom DSP EQ curves
├── measurements/                                   # Raw IEC 711 measurement text files used for JM-1 calibration
├── firmware-stock/
│   ├── v9pro_headset_1015.bin                      # Official headset 1.0.1.5 firmware backup
│   ├── v9pro_dongle_0012.bin                       # Official dongle 0.0.1.2 firmware backup
│   ├── v9pro_dongle_0013.bin                       # Official dongle 0.0.1.3 firmware backup
│   └── factory_eq_profiles.json                    # Decoded factory EQ parameters (Music, Game, Custom)
└── firmware-patched/
    ├── v9pro_headset_1015_no_mic_cut.bin           # Headset 1015: no mic voice prompts, no audio cut, stock EQ
    ├── v9pro_headset_1015_jm1_tilt_no_mic_cut.bin  # Headset 1015: JM-1 Tilt Music EQ + no mic prompts (no cut)
    └── v9pro_dongle_0013_vol_fix.bin               # Dongle 0013: initial USOUND_VOLUME = 16/16 (PC + PS5 fix)
```
