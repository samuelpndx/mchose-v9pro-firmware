#!/usr/bin/env python3
"""Patch MCHOSE V9 Pro headset firmware to silence mic mute/unmute voice prompts.

Modifies only the audio prompt partition (``tone.bin`` / ``fw0_sdfs``) inside
``v9pro_headset_1015.bin``, leaving ``app.bin``, ``mbrec.bin``, ``param.bin``,
and all other 17 voice prompts untouched.

Two modes are supported:
  - ``skip`` (default): renames ``V_MICOFF.act`` / ``V_MICON.act`` to
    ``X_MICOFF.act`` / ``X_MICON.act`` so the tone player skips them completely
    without interrupting or ducking playback audio.
  - ``silent``: keeps the filenames intact and replaces both clips with a
    1-frame (196-byte) silent ``.act`` stream. Voice prompts are removed, while
    the brief tone-player trigger remains.
"""

from __future__ import annotations

import argparse
import struct
from pathlib import Path

from aota_utils import (
    crc32,
    decrypt_partition,
    encrypt_partition,
    parse_aota_entries,
    sum32,
    verify_aota,
)

MIC_PROMPT_TARGETS = {"V_MICOFF.act", "V_MICON.act"}
ACT_SILENT_TAIL = b"\x39\x25\x14\x27"
ACT_SILENT_FRAME_LEN = 192


def patch_tone_partition(tone_dec: bytearray, mode: str = "skip") -> None:
    """Patch ``V_MICOFF.act`` and ``V_MICON.act`` in a decrypted ``tone.bin`` SDFS.

    Mutates ``tone_dec`` in place and updates the SDFS header directory and
    data ``sum32`` checksums at offsets ``0x18`` and ``0x1C``.

    Args:
        tone_dec: Decrypted ``tone.bin`` SDFS image buffer.
        mode: Either ``"skip"`` (rename entries to ``X_*``, no audio cut) or
            ``"silent"`` (replace payloads with 1-frame 196-byte silent clip).

    Raises:
        ValueError: If ``mode`` is not ``"skip"`` or ``"silent"``.
        AssertionError: If the SDFS header, checksums, or target entries fail
            validation.
    """
    if mode not in ("skip", "silent"):
        raise ValueError(f"Unsupported mode {mode!r}; expected 'skip' or 'silent'.")

    assert tone_dec[:8] == b"sdfs.bin", "Decrypted tone.bin does not start with sdfs.bin"
    num_entries = struct.unpack_from("<I", tone_dec, 12)[0]
    dir_end = 0x20 + num_entries * 32
    assert struct.unpack_from("<I", tone_dec, 0x18)[0] == sum32(bytes(tone_dec[0x20:dir_end]))
    assert struct.unpack_from("<I", tone_dec, 0x1C)[0] == sum32(bytes(tone_dec[dir_end:]))

    patched_names: set[str] = set()
    for idx in range(num_entries):
        ent_off = 0x20 + idx * 32
        name = tone_dec[ent_off : ent_off + 12].split(b"\x00", 1)[0].decode("ascii")
        if name not in MIC_PROMPT_TARGETS:
            continue

        foff, flen, u1, u2, u3 = struct.unpack_from("<IIIII", tone_dec, ent_off + 12)
        orig_audio = bytes(tone_dec[foff : foff + flen])
        assert sum32(orig_audio) == u3, f"Original sum32 mismatch for {name}"

        if mode == "skip":
            new_name = "X" + name[1:]
            tone_dec[ent_off : ent_off + len(new_name)] = new_name.encode("ascii")
            print(f"      Renamed {name:14s} -> {new_name:14s} (audio untouched)")
        else:
            # The first 192 bytes of each .act file are already a valid silent frame;
            # appending the 4-byte .act terminator produces a valid 196-byte clip.
            silent_act = orig_audio[:ACT_SILENT_FRAME_LEN] + ACT_SILENT_TAIL
            assert len(silent_act) == 196 and len(silent_act) <= flen

            tone_dec[foff : foff + len(silent_act)] = silent_act
            tone_dec[foff + len(silent_act) : foff + flen] = b"\x00" * (flen - len(silent_act))

            new_u3 = sum32(silent_act)
            struct.pack_into("<IIIII", tone_dec, ent_off + 12, foff, len(silent_act), u1, u2, new_u3)
            print(
                f"      Patched {name:14s}: len {flen} -> {len(silent_act)}, "
                f"sum32 0x{u3:08x} -> 0x{new_u3:08x}"
            )
        patched_names.add(name)

    assert patched_names == MIC_PROMPT_TARGETS, (
        f"Did not find all targets: {MIC_PROMPT_TARGETS - patched_names}"
    )

    new_dir_sum = sum32(bytes(tone_dec[0x20:dir_end]))
    new_data_sum = sum32(bytes(tone_dec[dir_end:]))
    struct.pack_into("<II", tone_dec, 0x18, new_dir_sum, new_data_sum)


def build_patched_headset_firmware(
    src_path: Path,
    dst_path: Path,
    mode: str = "skip",
) -> None:
    """Build and verify a headset AOTA image with mic mute prompts removed.

    Args:
        src_path: Path to the stock headset AOTA ``.bin`` firmware.
        dst_path: Destination path for the patched AOTA ``.bin`` firmware.
        mode: Patch mode (``"skip"`` or ``"silent"``).
    """
    orig = src_path.read_bytes()
    print(f"[1/6] Verifying original firmware: {src_path.name} ({len(orig)} bytes)")
    verify_aota(orig)

    out = bytearray(orig)
    entries = parse_aota_entries(orig)
    tone_info = entries["tone.bin"]
    xml_info = entries["ota.xml"]

    print(f"[2/6] Decrypting tone.bin (off=0x{tone_info['off']:x}, len=0x{tone_info['len']:x})")
    tone_enc = bytes(orig[tone_info["off"] : tone_info["off"] + tone_info["len"]])
    tone_dec = bytearray(decrypt_partition(tone_enc))
    assert encrypt_partition(bytes(tone_dec)) == tone_enc, "Roundtrip encryption check failed!"

    if mode == "skip":
        print(f"[3/6] Renaming {sorted(MIC_PROMPT_TARGETS)} -> X_* so tone player skips them (no audio cut)")
    else:
        print(f"[3/6] Replacing {sorted(MIC_PROMPT_TARGETS)} with 1-frame (196-byte) silent .act clip")
    patch_tone_partition(tone_dec, mode=mode)

    print("[4/6] Re-encrypting tone.bin and updating ota.xml + AOTA CRC32s")
    new_tone_enc = encrypt_partition(bytes(tone_dec))
    assert decrypt_partition(new_tone_enc) == bytes(tone_dec), "Re-encryption verification failed!"
    new_tone_crc = crc32(new_tone_enc)

    out[tone_info["off"] : tone_info["off"] + tone_info["len"]] = new_tone_enc
    struct.pack_into("<I", out, tone_info["table_off"] + 28, new_tone_crc)

    # Replace tone.bin CRC in ota.xml while preserving exact XML byte length.
    xml_orig = bytes(orig[xml_info["off"] : xml_info["off"] + xml_info["len"]]).decode("utf-8")
    old_crc_str = f"<checksum>0x{tone_info['crc']:08x}</checksum>"
    new_crc_str = f"<checksum>0x{new_tone_crc:08x}</checksum>"
    assert xml_orig.count(old_crc_str) == 1, f"Expected 1 occurrence of {old_crc_str} in ota.xml"
    xml_new = xml_orig.replace(old_crc_str, new_crc_str).encode("utf-8")
    assert len(xml_new) == xml_info["len"], "ota.xml length changed!"

    new_xml_crc = crc32(xml_new)
    out[xml_info["off"] : xml_info["off"] + xml_info["len"]] = xml_new
    struct.pack_into("<I", out, xml_info["table_off"] + 28, new_xml_crc)

    # Update AOTA payload CRC32 (0x18) and header CRC32 (0x04).
    struct.pack_into("<I", out, 0x18, crc32(bytes(out[0x400:])))
    struct.pack_into("<I", out, 0x04, crc32(bytes(out[0x08:0x400])))

    print(f"[5/6] Writing patched firmware: {dst_path.name}")
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    dst_path.write_bytes(bytes(out))

    print("[6/6] Running independent full verification on patched firmware...")
    patched = dst_path.read_bytes()
    verify_aota(patched)

    for name in ("app.bin", "mbrec.bin", "param.bin"):
        info = entries[name]
        assert (
            patched[info["off"] : info["off"] + info["len"]]
            == orig[info["off"] : info["off"] + info["len"]]
        ), f"Unexpected modification in {name}!"

    check_dec = decrypt_partition(patched[tone_info["off"] : tone_info["off"] + tone_info["len"]])
    num_entries = struct.unpack_from("<I", check_dec, 12)[0]
    dir_end = 0x20 + num_entries * 32
    assert struct.unpack_from("<I", check_dec, 0x18)[0] == sum32(check_dec[0x20:dir_end])
    assert struct.unpack_from("<I", check_dec, 0x1C)[0] == sum32(check_dec[dir_end:])

    names_after: set[str] = set()
    for idx in range(num_entries):
        ent_off = 0x20 + idx * 32
        name = check_dec[ent_off : ent_off + 12].split(b"\x00", 1)[0].decode("ascii")
        names_after.add(name)
        foff, flen, _, _, u3 = struct.unpack_from("<IIIII", check_dec, ent_off + 12)
        if mode == "silent" and name in MIC_PROMPT_TARGETS:
            assert flen == 196 and sum32(check_dec[foff : foff + flen]) == u3
    if mode == "skip":
        assert not (MIC_PROMPT_TARGETS & names_after), f"Targets still present: {MIC_PROMPT_TARGETS & names_after}"

    print("SUCCESS! All AOTA, ota.xml, and SDFS checksums verified 100%.")
    print(f"  Original: {src_path} (tone.bin CRC=0x{tone_info['crc']:08x})")
    print(f"  Patched:  {dst_path} (tone.bin CRC=0x{new_tone_crc:08x})")


def main() -> None:
    """Parse CLI arguments and run the mic-prompt patcher."""
    repo = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(
        description="Remove mic mute/unmute voice prompts from MCHOSE V9 Pro headset firmware."
    )
    parser.add_argument(
        "--mode",
        choices=("skip", "silent"),
        default="skip",
        help="'skip' renames prompts so audio is not cut (default); 'silent' replaces them with a 196B silent clip",
    )
    parser.add_argument(
        "--src",
        type=Path,
        default=repo / "firmware-stock" / "v9pro_headset_1015.bin",
        help="Input stock headset AOTA .bin (default: firmware-stock/v9pro_headset_1015.bin)",
    )
    parser.add_argument(
        "--dst",
        type=Path,
        help="Output patched AOTA .bin (default: firmware-patched/v9pro_headset_1015_no_mic_cut.bin or *_silent_mic.bin)",
    )
    args = parser.parse_args()

    default_name = (
        "v9pro_headset_1015_no_mic_cut.bin"
        if args.mode == "skip"
        else "v9pro_headset_1015_silent_mic.bin"
    )
    dst = args.dst or (repo / "firmware-patched" / default_name)
    build_patched_headset_firmware(args.src, dst, mode=args.mode)


if __name__ == "__main__":
    main()
