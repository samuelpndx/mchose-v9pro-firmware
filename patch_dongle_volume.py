#!/usr/bin/env python3
"""Patch MCHOSE V9 Pro 2.4 GHz dongle firmware to fix low initial volume.

Fixes the boot-time volume desynchronization in dongle firmware ``0013`` (and
``0012``) that leaves the dongle DSP stuck at volume level 5/16 (~ -19.5 dB)
while reporting 100% (``0xFFF0``) over USB Audio Class (UAC).

Root cause (verified via ARM Thumb-2 disassembly of ``v9pro_dongle_0013.bin``):
  - At boot, ``aduio_system_init()`` calls
    ``_audio_system_get_volume_config("USOUND_VOLUME", &audio_system[0x34])``.
  - ``audio_system_set_stream_volume()`` updates ``audio_system[0x34]`` in RAM
    only (never persisting ``USOUND_VOLUME`` to NVRAM), so ``property_get()``
    fails and falls back to level ``5/16`` (~ -19.5 dB).
  - Meanwhile, ``usb_audio_init()`` sets UAC ``GET_CUR = 0xFFF0`` (100% / 151)
    and ``_tr_usound_init()`` sets ``cur_vol = 16``. Even if the host sends
    ``SET_CUR(100%)``, ``_usb_audio_event_callback_handle()`` compares
    ``16 == cur_vol (16)`` and ignores it.

Fix (4-byte Thumb-16 patch in ``aduio_system_init`` at ``0x31178`` in ``0013``):
  Replace ``bl _audio_system_get_volume_config`` (``ff f7 70 fc``) with::

      movs r0, #0x10       ; 10 20 — level 16/16 (100%, 0 dB)
      strb r0, [r1, #0]    ; 08 70 — audio_system->usound_volume = 16
"""

from __future__ import annotations

import argparse
import struct
from pathlib import Path

from aota_utils import (
    compress_actions_lzma,
    crc32,
    decompress_app,
    decrypt_partition,
    encrypt_partition,
    parse_aota_entries,
    rebuild_aota_image,
    sum32,
    verify_aota,
)

FLASH_BASE = 0x10000000
MAX_SYS_PARTITION_SIZE = 0x0A9000
PATCH_NEW_BYTES = b"\x10\x20\x08\x70"  # movs r0, #0x10; strb r0, [r1, #0]


def find_usound_volume_init_bl(full: bytes) -> int:
    """Locate the 4-byte ``bl _audio_system_get_volume_config`` for ``USOUND_VOLUME``.

    Scans the decompressed ``app.bin`` image for the exact Thumb instruction
    sequence inside ``aduio_system_init``::

        ldr  r0, [pc, #imm]  ; loads virtual address of "USOUND_VOLUME"
        adds r1, #0x34       ; &audio_system->usound_volume
        bl   target          ; _audio_system_get_volume_config

    Args:
        full: Decompressed dongle ``app.bin`` bytes.

    Returns:
        Byte offset of the 4-byte Thumb-2 ``bl`` instruction to patch.

    Raises:
        AssertionError: If ``"USOUND_VOLUME"`` is missing or if the instruction
            pattern does not match uniquely.
    """
    str_off = full.find(b"USOUND_VOLUME\x00")
    assert str_off != -1, "String 'USOUND_VOLUME' not found in app.bin"
    str_va = FLASH_BASE + str_off

    matches: list[int] = []
    for off in range(0, len(full) - 8, 2):
        if full[off + 2 : off + 4] != b"\x34\x31":  # adds r1, #0x34
            continue
        ldr_hw = struct.unpack_from("<H", full, off)[0]
        if (ldr_hw & 0xFF00) != 0x4800:  # ldr r0, [pc, #imm]
            continue
        imm = (ldr_hw & 0xFF) << 2
        lit_off = ((off + 4) & ~3) + imm
        if lit_off + 4 > len(full):
            continue
        if struct.unpack_from("<I", full, lit_off)[0] != str_va:
            continue
        bl_off = off + 4
        hw1, hw2 = struct.unpack_from("<HH", full, bl_off)
        if (hw1 & 0xF800) == 0xF000 and (hw2 & 0xD000) == 0xD000:
            matches.append(bl_off)

    assert len(matches) == 1, (
        f"Expected 1 USOUND_VOLUME init BL match, found {len(matches)}: "
        f"{[hex(m) for m in matches]}"
    )
    return matches[0]


def build_patched_dongle_firmware(src_path: Path, dst_path: Path) -> None:
    """Build and verify a patched dongle AOTA image with initial volume = 16/16.

    Recompresses only the single modified LZMA chunk in ``app.bin`` while
    keeping all other chunks and ``tone.bin``, ``mbrec.bin``, and ``param.bin``
    byte-for-byte identical.

    Args:
        src_path: Path to the stock dongle AOTA ``.bin`` firmware.
        dst_path: Destination path for the patched dongle AOTA ``.bin`` firmware.
    """
    orig = src_path.read_bytes()
    print(f"[1/6] Verifying original dongle firmware: {src_path.name} ({len(orig)} bytes)")
    verify_aota(orig)
    entries = parse_aota_entries(orig)

    xml_info = entries["ota.xml"]
    xml_str = orig[xml_info["off"] : xml_info["off"] + xml_info["len"]].decode("utf-8")
    assert "<cmedia_tx>y</cmedia_tx>" in xml_str, (
        "Input firmware is NOT a dongle (<cmedia_tx>y</cmedia_tx> missing)!"
    )

    print("[2/6] Decrypting & decompressing app.bin...")
    app_info = entries["app.bin"]
    app_dec = decrypt_partition(orig[app_info["off"] : app_info["off"] + app_info["len"]])
    full_orig, orig_chunks, uncomp_sz = decompress_app(app_dec)
    full_new = bytearray(full_orig)

    print("[3/6] Locating & patching USOUND_VOLUME init in aduio_system_init...")
    patch_off = find_usound_volume_init_bl(bytes(full_orig))
    orig_bytes = bytes(full_orig[patch_off : patch_off + 4])
    full_new[patch_off : patch_off + 4] = PATCH_NEW_BYTES
    print(
        f"      Patched 4 bytes at 0x{patch_off:05x} (chunk {patch_off // uncomp_sz}): "
        f"{orig_bytes.hex()} -> {PATCH_NEW_BYTES.hex()}"
    )

    new_chunks = list(orig_chunks)
    changed_chunks: list[tuple[int, int, int]] = []
    for i in range(len(orig_chunks)):
        s0 = i * uncomp_sz
        s1 = min(len(full_new), (i + 1) * uncomp_sz)
        if full_new[s0:s1] != full_orig[s0:s1]:
            rc = compress_actions_lzma(bytes(full_new[s0:s1]))
            new_chunks[i] = rc
            changed_chunks.append((i, len(orig_chunks[i]), len(rc)))
    assert len(changed_chunks) == 1, f"Expected exactly 1 changed LZMA chunk, got {changed_chunks}"
    print(f"      Recompressed changed LZMA chunk: {changed_chunks}")

    new_app_body = bytearray()
    new_app_body.extend(struct.pack("<II", len(new_chunks), uncomp_sz))
    new_app_body.extend(struct.pack(f"<{len(new_chunks)}I", *[len(c) for c in new_chunks]))
    for chunk in new_chunks:
        new_app_body.extend(chunk)
    total_raw = 0x40 + len(new_app_body)
    aligned_len = (total_raw + 0x1FF) & ~0x1FF
    new_app_body.extend(b"\x00" * (aligned_len - total_raw))
    assert aligned_len <= MAX_SYS_PARTITION_SIZE, f"app.bin too large for fw0_sys: 0x{aligned_len:x}"

    print("[4/6] Updating app.bin sum32 & re-encrypting...")
    new_app_hdr = bytearray(app_dec[:0x40])
    struct.pack_into("<II", new_app_hdr, 0x38, len(new_app_body), sum32(bytes(new_app_body)))
    new_app_dec = bytes(new_app_hdr) + bytes(new_app_body)
    new_app_enc = encrypt_partition(new_app_dec)
    assert decrypt_partition(new_app_enc) == new_app_dec, "app.bin encryption roundtrip failed!"
    new_app_crc = crc32(new_app_enc)
    print(f"      app.bin: 0x{app_info['len']:x} -> 0x{len(new_app_enc):x} bytes, CRC=0x{new_app_crc:08x}")

    tone_enc = orig[entries["tone.bin"]["off"] : entries["tone.bin"]["off"] + entries["tone.bin"]["len"]]
    mbrec_enc = orig[entries["mbrec.bin"]["off"] : entries["mbrec.bin"]["off"] + entries["mbrec.bin"]["len"]]
    param_enc = orig[entries["param.bin"]["off"] : entries["param.bin"]["off"] + entries["param.bin"]["len"]]

    print("[5/6] Rebuilding AOTA image & updating ota.xml + CRC32s...")
    old_app_size_str = f"<file_size>0x{app_info['len']:x}</file_size>"
    new_app_size_str = f"<file_size>0x{len(new_app_enc):x}</file_size>"
    assert xml_str.count(old_app_size_str) == 1, f"Expected 1 occurrence of {old_app_size_str}"
    xml_str = xml_str.replace(old_app_size_str, new_app_size_str)

    old_app_crc_str = f"<checksum>0x{app_info['crc']:08x}</checksum>"
    new_app_crc_str = f"<checksum>0x{new_app_crc:08x}</checksum>"
    assert xml_str.count(old_app_crc_str) == 1, f"Expected 1 occurrence of {old_app_crc_str}"
    xml_str = xml_str.replace(old_app_crc_str, new_app_crc_str)

    new_xml = xml_str.encode("utf-8")
    out_bytes = rebuild_aota_image(
        orig,
        entries,
        [
            ("ota.xml", new_xml, crc32(new_xml)),
            ("app.bin", new_app_enc, new_app_crc),
            ("tone.bin", tone_enc, entries["tone.bin"]["crc"]),
            ("mbrec.bin", mbrec_enc, entries["mbrec.bin"]["crc"]),
            ("param.bin", param_enc, entries["param.bin"]["crc"]),
        ],
    )
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    dst_path.write_bytes(out_bytes)

    print(f"[6/6] Running independent full verification on {dst_path.name}...")
    patched = dst_path.read_bytes()
    verify_aota(patched)
    p_entries = parse_aota_entries(patched)

    for pname in ("tone.bin", "mbrec.bin", "param.bin"):
        assert (
            patched[p_entries[pname]["off"] : p_entries[pname]["off"] + p_entries[pname]["len"]]
            == orig[entries[pname]["off"] : entries[pname]["off"] + entries[pname]["len"]]
        ), f"Unexpected modification in {pname}"

    p_app_dec = decrypt_partition(
        patched[p_entries["app.bin"]["off"] : p_entries["app.bin"]["off"] + p_entries["app.bin"]["len"]]
    )
    p_full, _, _ = decompress_app(p_app_dec)
    assert len(p_full) == len(full_orig), "Decompressed app.bin length changed!"

    diffs = [i for i in range(len(full_orig)) if p_full[i] != full_orig[i]]
    assert diffs == list(range(patch_off, patch_off + 4)), (
        f"Unexpected byte diffs: {[hex(d) for d in diffs]}"
    )
    assert bytes(p_full[patch_off : patch_off + 4]) == PATCH_NEW_BYTES

    print(f"\nALL CHECKS PASSED! Output: {dst_path} ({len(patched)} bytes)")


def main() -> None:
    """Parse CLI arguments and run the dongle initial-volume patcher."""
    repo = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(
        description="Patch MCHOSE V9 Pro dongle firmware so USOUND_VOLUME initializes to 16/16."
    )
    parser.add_argument(
        "src",
        nargs="?",
        type=Path,
        default=repo / "firmware-stock" / "v9pro_dongle_0013.bin",
        help="Input stock dongle AOTA .bin (default: firmware-stock/v9pro_dongle_0013.bin)",
    )
    parser.add_argument(
        "dst",
        nargs="?",
        type=Path,
        default=repo / "firmware-patched" / "v9pro_dongle_0013_vol_fix.bin",
        help="Output patched dongle AOTA .bin (default: firmware-patched/v9pro_dongle_0013_vol_fix.bin)",
    )
    args = parser.parse_args()
    build_patched_dongle_firmware(args.src, args.dst)


if __name__ == "__main__":
    main()
