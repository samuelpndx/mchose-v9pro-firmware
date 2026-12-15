#!/usr/bin/env python3
"""MCHOSE V9 Pro (291d:385d) Linux hidraw OTA firmware utility.

Implements the exact WebHID OTA protocol used by MCHOSE's official web updater
(Feature Report ``0xAA`` for version queries; Output Reports ``0x55`` and
``0x41`` for OTA initiation, flow-controlled 63-byte chunk transfers, and
completion status).

Usage::

    # 1. Read current dongle and headset firmware versions (read-only):
    sudo python3 flash_v9pro.py --check

    # 2. Flash headset firmware:
    sudo python3 flash_v9pro.py --flash firmware-patched/v9pro_headset_1015_jm1_tilt_no_mic_cut.bin

    # 3. Flash 2.4 GHz dongle firmware:
    sudo python3 flash_v9pro.py --target dongle --flash firmware-patched/v9pro_dongle_0013_vol_fix.bin
"""

from __future__ import annotations

import argparse
import fcntl
import glob
import os
import select
import struct
import sys
import threading
import time
import zlib
from pathlib import Path

VID_HEX = "0000291D"
PID_HEX = "0000385D"


def _hidiocsfeature(length: int) -> int:
    """Compute the Linux ``HIDIOCSFEATURE(len)`` ioctl request code.

    Args:
        length: Total feature report buffer size in bytes (including report ID).

    Returns:
        32-bit ioctl request number.
    """
    return (3 << 30) | (length << 16) | (ord("H") << 8) | 0x06


def _hidiocgfeature(length: int) -> int:
    """Compute the Linux ``HIDIOCGFEATURE(len)`` ioctl request code.

    Args:
        length: Total feature report buffer size in bytes (including report ID).

    Returns:
        32-bit ioctl request number.
    """
    return (3 << 30) | (length << 16) | (ord("H") << 8) | 0x07


def find_v9pro_hidraw() -> str:
    """Locate the ``/dev/hidraw*`` node for the MCHOSE V9 Pro dongle (291d:385d).

    Returns:
        Absolute device path (for example ``"/dev/hidraw3"``).

    Raises:
        RuntimeError: If no matching hidraw device is present in sysfs.
    """
    for uevent in sorted(glob.glob("/sys/class/hidraw/hidraw*/device/uevent")):
        txt = Path(uevent).read_text(errors="ignore")
        if f"HID_ID=0003:{VID_HEX}:{PID_HEX}" in txt:
            dev_name = Path(uevent).parts[4]
            return f"/dev/{dev_name}"
    raise RuntimeError("MCHOSE V9 Pro dongle (291d:385d) not found in /sys/class/hidraw")


def read_version(fd: int, target: str) -> str:
    """Query the active firmware version via HID Feature Report ``0xAA``.

    Args:
        fd: Open read/write file descriptor for the dongle hidraw device.
        target: Either ``"dongle"`` or ``"headset"``.

    Returns:
        Four-digit firmware version string (for example ``"0013"`` or ``"1015"``).

    Raises:
        RuntimeError: If the device returns an unexpected feature report header.
    """
    pkt = bytearray(64)
    pkt[0] = 0xAA  # Report ID 170
    pkt[1] = 0x01
    pkt[2] = 0x01 if target == "dongle" else 0x00
    time.sleep(0.3)
    fcntl.ioctl(fd, _hidiocsfeature(len(pkt)), pkt)
    time.sleep(0.6)
    resp = bytearray(64)
    resp[0] = 0xAA
    fcntl.ioctl(fd, _hidiocgfeature(len(resp)), resp)
    if resp[0] != 0xAA or resp[1] != 0x01:
        raise RuntimeError(f"Unexpected version report for {target}: {resp[:8].hex()}")
    return "".join(str(b) for b in resp[2:6])


def verify_aota_basic(fw: bytes, target: str | None = None) -> None:
    """Verify AOTA header/payload CRC-32s and prevent headset/dongle cross-flashing.

    When ``target`` is provided, parses ``ota.xml`` from the AOTA partition
    table and checks for ``<cmedia_tx>y</cmedia_tx>`` (present only in dongle
    images) so a headset image can never be flashed to the dongle or vice versa.

    Args:
        fw: Raw AOTA firmware bytes.
        target: Optional flash target (``"headset"`` or ``"dongle"``).

    Raises:
        ValueError: If AOTA magic, size, CRC-32, or target validation fails.
    """
    if len(fw) < 0x400 or fw[:4] != b"AOTA":
        raise ValueError("Invalid firmware file: missing AOTA header")
    hdr_crc = struct.unpack_from("<I", fw, 4)[0]
    total_len, payload_crc = struct.unpack_from("<II", fw, 0x14)
    if (zlib.crc32(fw[8:0x400]) & 0xFFFFFFFF) != hdr_crc:
        raise ValueError("Firmware AOTA header CRC32 mismatch!")
    if total_len != len(fw):
        raise ValueError(f"Firmware size mismatch: header={total_len}, file={len(fw)}")
    if (zlib.crc32(fw[0x400:]) & 0xFFFFFFFF) != payload_crc:
        raise ValueError("Firmware AOTA payload CRC32 mismatch!")

    if target is not None:
        xml_bytes = None
        for t_off in range(0x200, 0x400, 32):
            name = fw[t_off : t_off + 16].split(b"\x00", 1)[0].decode("ascii", errors="ignore")
            if name == "ota.xml":
                p_off, p_len = struct.unpack_from("<II", fw, t_off + 16)
                xml_bytes = fw[p_off : p_off + p_len]
                break
        if not xml_bytes:
            raise ValueError("Firmware AOTA missing ota.xml entry; refusing to flash.")
        xml_str = xml_bytes.decode("utf-8", errors="ignore")
        is_dongle_fw = "<cmedia_tx>y</cmedia_tx>" in xml_str
        if target == "dongle" and not is_dongle_fw:
            raise ValueError(
                "Safety check failed: refusing to flash a HEADSET firmware to --target dongle!"
            )
        if target == "headset" and is_dongle_fw:
            raise ValueError(
                "Safety check failed: refusing to flash a DONGLE firmware to --target headset! "
                "Use --target dongle if you intend to update the receiver."
            )


def flash_firmware(fd: int, fw: bytes, target: str = "headset") -> None:
    """Transfer and apply an AOTA firmware image over HID OTA.

    Protocol summary:
      1. Send Output Report ``0x55`` with ``[0x55, 0x55, target_byte]``
         (``0x00`` = dongle, ``0x01`` = headset) and wait for Input Report
         ``[0x55, 0x02, 0x01, 0x00]`` (``initReady``).
      2. Stream firmware in 63-byte chunks using Output Report ``0x41``,
         pausing/resuming on Input Report ``[0x55, 0x60, 0xFF/0x00, ...]``.
      3. Wait for completion report ``[0x55, 0x01, 0x01/0x00, 0x00]``.

    Args:
        fd: Open read/write file descriptor for the dongle hidraw device.
        fw: Validated AOTA firmware bytes.
        target: Target device (``"headset"`` or ``"dongle"``).

    Raises:
        ValueError: If ``target`` is invalid or AOTA validation fails.
        RuntimeError: If OTA initiation, transfer, or verification fails.
    """
    if target not in ("headset", "dongle"):
        raise ValueError(f"Invalid target: {target}")
    verify_aota_basic(fw, target=target)

    init_ready = threading.Event()
    resume_evt = threading.Event()
    resume_evt.set()
    done_evt = threading.Event()
    result: dict[str, str | None] = {"status": None}
    stop_reader = threading.Event()

    def reader_loop() -> None:
        while not stop_reader.is_set():
            ready, _, _ = select.select([fd], [], [], 0.1)
            if not ready:
                continue
            try:
                data = os.read(fd, 64)
            except OSError:
                break
            if not data or data[0] != 0x55 or len(data) < 4:
                continue
            n, s, o = data[1], data[2], data[3]
            if n == 2 and s == 1 and o == 0:
                init_ready.set()
            elif n == 96 and s == 255:
                resume_evt.clear()
            elif n == 96 and s == 0:
                resume_evt.set()
            elif n == 1 and o == 0:
                if s == 1:
                    result["status"] = "success"
                    done_evt.set()
                elif s == 0:
                    result["status"] = "resultFail"
                    done_evt.set()

    reader_thread = threading.Thread(target=reader_loop, daemon=True)
    reader_thread.start()

    try:
        print(f"[1/3] Sending OTA init command to {target} (report 0x55)...")
        init_pkt = bytearray(64)
        init_pkt[0] = 0x55  # Report ID 85
        init_pkt[1] = 0x55
        init_pkt[2] = 0x00 if target == "dongle" else 0x01
        os.write(fd, bytes(init_pkt))

        if not init_ready.wait(timeout=5.0):
            hint = (
                "Make sure the dongle is plugged directly into a USB port."
                if target == "dongle"
                else "Make sure the headset is powered ON and connected over 2.4 GHz."
            )
            raise RuntimeError(
                f"{target.capitalize()} did not enter OTA mode (timed out waiting for initReady). {hint}"
            )

        print(f"[2/3] Transferring {len(fw)} bytes to {target} (do NOT unplug dongle or turn off headset)...")
        total = len(fw)
        last_pct = -1
        for off in range(0, total, 63):
            while not resume_evt.is_set():
                if done_evt.is_set():
                    break
                resume_evt.wait(timeout=0.1)
            if done_evt.is_set():
                break
            chunk = fw[off : off + 63]
            pkt = bytearray(64)
            pkt[0] = 0x41  # Report ID 65
            pkt[1 : 1 + len(chunk)] = chunk
            os.write(fd, bytes(pkt))
            pct = int((off + len(chunk)) * 100 / total)
            if pct != last_pct:
                last_pct = pct
                sys.stdout.write(f"\r      Progress: {pct:3d}% ({off + len(chunk)}/{total} bytes)")
                sys.stdout.flush()
        print()

        print(f"[3/3] Waiting for {target} to verify and apply firmware...")
        if not done_evt.wait(timeout=30.0):
            raise RuntimeError(f"Timed out waiting for {target} completion report.")
        if result["status"] != "success":
            raise RuntimeError(f"{target.capitalize()} reported firmware update failure: {result['status']}")

        print(f"\nSUCCESS! {target.capitalize()} firmware updated.")
        if target == "dongle":
            print("Wait about 10 seconds for the dongle to reboot, then unplug and replug it to test.")
        else:
            print("Wait about 30 seconds, then turn the headset ON manually.")
    finally:
        stop_reader.set()
        reader_thread.join(timeout=1.0)


def main() -> None:
    """Parse CLI arguments and run version checks or firmware flashing."""
    parser = argparse.ArgumentParser(description="MCHOSE V9 Pro Linux HID OTA tool")
    parser.add_argument("--device", help="Path to hidraw device (auto-detected if omitted)")
    parser.add_argument("--check", action="store_true", help="Read current firmware versions (read-only)")
    parser.add_argument(
        "--target",
        choices=("headset", "dongle"),
        default="headset",
        help="Target device for --flash (default: headset)",
    )
    parser.add_argument("--flash", type=Path, help="Path to AOTA .bin firmware to flash")
    args = parser.parse_args()

    if not args.check and not args.flash:
        parser.print_help()
        sys.exit(1)

    dev_path = args.device or find_v9pro_hidraw()
    print(f"Using HID device: {dev_path}")

    try:
        fd = os.open(dev_path, os.O_RDWR)
    except PermissionError:
        print(f"Permission denied opening {dev_path}. Run with sudo or configure a udev rule.")
        sys.exit(1)

    try:
        if args.check:
            for target in ("dongle", "headset"):
                try:
                    ver = read_version(fd, target)
                    print(f"  {target:8s} version: {ver}")
                except Exception as exc:
                    print(f"  {target:8s} version: ERROR ({exc})")
        if args.flash:
            fw = args.flash.read_bytes()
            flash_firmware(fd, fw, target=args.target)
    finally:
        os.close(fd)


if __name__ == "__main__":
    main()
