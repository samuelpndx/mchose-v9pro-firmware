#!/usr/bin/env python3
"""
MCHOSE V9 Pro (291d:385d) Linux hidraw OTA utility.
Implements the exact WebHID OTA protocol extracted from MCHOSE's official OTA web tool.

Usage:
  # 1. Safely check connection & read current headset/dongle firmware versions:
  sudo python3 flash_v9pro.py --check

  # 2. Flash headset firmware (e.g. silent mic or original backup):
  sudo python3 flash_v9pro.py --flash v9pro_headset_1015_silent_mic.bin
"""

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

# Linux hidraw ioctls: _IOWR('H', 0x06/0x07, len)
def _hidiocsfeature(length: int) -> int:
    return (3 << 30) | (length << 16) | (ord("H") << 8) | 0x06


def _hidiocgfeature(length: int) -> int:
    return (3 << 30) | (length << 16) | (ord("H") << 8) | 0x07


def find_v9pro_hidraw() -> str:
    for uevent in sorted(glob.glob("/sys/class/hidraw/hidraw*/device/uevent")):
        txt = Path(uevent).read_text(errors="ignore")
        if f"HID_ID=0003:{VID_HEX}:{PID_HEX}" in txt:
            dev_name = Path(uevent).parts[4]
            return f"/dev/{dev_name}"
    raise RuntimeError("MCHOSE V9 Pro dongle (291d:385d) not found in /sys/class/hidraw")


def read_version(fd: int, target: str) -> str:
    """Query firmware version via Feature Report 0xAA (target: 'headset' or 'dongle')."""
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


def verify_aota_basic(fw: bytes) -> None:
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


def flash_headset(fd: int, fw: bytes) -> None:
    verify_aota_basic(fw)

    init_ready = threading.Event()
    resume_evt = threading.Event()
    resume_evt.set()
    done_evt = threading.Event()
    result = {"status": None}
    stop_reader = threading.Event()

    def reader_loop() -> None:
        while not stop_reader.is_set():
            r, _, _ = select.select([fd], [], [], 0.1)
            if not r:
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

    t = threading.Thread(target=reader_loop, daemon=True)
    t.start()

    try:
        print("[1/3] Sending OTA init command to headset (report 0x55)...")
        init_pkt = bytearray(64)
        init_pkt[0] = 0x55  # Report ID 85
        init_pkt[1] = 0x55
        init_pkt[2] = 0x01  # 1 = headset, 0 = dongle
        os.write(fd, bytes(init_pkt))

        if not init_ready.wait(timeout=5.0):
            raise RuntimeError(
                "Headset did not enter OTA mode (timed out waiting for initReady). "
                "Make sure the headset is powered ON and connected over 2.4 GHz."
            )

        print(f"[2/3] Transferring {len(fw)} bytes to headset (do NOT unplug dongle or turn off headset)...")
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

        print("[3/3] Waiting for headset to verify and apply firmware...")
        if not done_evt.wait(timeout=30.0):
            raise RuntimeError("Timed out waiting for headset completion report.")
        if result["status"] != "success":
            raise RuntimeError(f"Headset reported firmware update failure: {result['status']}")

        print("\nSUCCESS! Headset firmware updated.")
        print("Wait about 30 seconds, then turn the headset ON manually.")
    finally:
        stop_reader.set()
        t.join(timeout=1.0)


def main() -> None:
    parser = argparse.ArgumentParser(description="MCHOSE V9 Pro Linux HID OTA tool")
    parser.add_argument("--device", help="Path to hidraw device (auto-detected if omitted)")
    parser.add_argument("--check", action="store_true", help="Read current firmware versions (read-only)")
    parser.add_argument("--flash", type=Path, help="Path to headset AOTA .bin firmware to flash")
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
                except Exception as e:
                    print(f"  {target:8s} version: ERROR ({e})")
        if args.flash:
            fw = args.flash.read_bytes()
            flash_headset(fd, fw)
    finally:
        os.close(fd)


if __name__ == "__main__":
    main()
