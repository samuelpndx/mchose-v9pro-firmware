#!/usr/bin/env python3
"""
Patch MCHOSE V9 Pro headset firmware (v1.0.1.5 / 1015.bin) to silence
the microphone mute/unmute voice prompts (V_MICOFF.act and V_MICON.act).

Modifies ONLY the audio data partition (tone.bin / fw0_sdfs), leaving
app.bin, mbrec.bin, param.bin, and all other 17 voice prompts untouched.
"""

import re
import struct
import sys
import zlib
from pathlib import Path

# Actions Semiconductor 32-byte block obfuscation parameters (recovered from 1015.bin)
KEY = bytes.fromhex("a74f9dd95066da064987ae89848f3e28d77c3e2ffdc9905313252ae3e0538173")
H = bytes.fromhex("028789956c9ff8766ad3e282450e9d997104eb7709b58d7a5789346834bfa8")

TARGETS = {"V_MICOFF.act", "V_MICON.act"}


def decrypt_block(blk: bytes) -> bytes:
    assert len(blk) == 32
    out = bytearray(blk[i] ^ KEY[i] for i in range(32))
    for i in range(32):
        if bin(out[i] & 0x3C).count("1") & 1:
            for j in range(31 - i):
                out[i + 1 + j] ^= H[j]
    return bytes(out)


def encrypt_block(pt: bytes) -> bytes:
    assert len(pt) == 32
    out = bytearray(pt)
    for i in range(32):
        if bin(pt[i] & 0x3C).count("1") & 1:
            for j in range(31 - i):
                out[i + 1 + j] ^= H[j]
    return bytes(out[i] ^ KEY[i] for i in range(32))


def decrypt_partition(buf: bytes) -> bytes:
    assert len(buf) % 32 == 0
    return b"".join(decrypt_block(buf[i : i + 32]) for i in range(0, len(buf), 32))


def encrypt_partition(buf: bytes) -> bytes:
    assert len(buf) % 32 == 0
    return b"".join(encrypt_block(buf[i : i + 32]) for i in range(0, len(buf), 32))


def sum32(buf: bytes) -> int:
    pad = buf + b"\x00" * ((4 - len(buf) % 4) % 4)
    return sum(struct.unpack("<" + "I" * (len(pad) // 4), pad)) & 0xFFFFFFFF


def crc32(buf: bytes) -> int:
    return zlib.crc32(buf) & 0xFFFFFFFF


def parse_aota_entries(data: bytes) -> dict:
    entries = {}
    for i in range(16):
        off = 0x200 + i * 32
        name_raw, foff, flen, rsv, fcrc = struct.unpack_from("<16sIIII", data, off)
        name = name_raw.split(b"\x00", 1)[0].decode("ascii", errors="replace")
        if not name:
            break
        entries[name] = {
            "table_off": off,
            "off": foff,
            "len": flen,
            "rsv": rsv,
            "crc": fcrc,
        }
    return entries


def verify_aota(data: bytes) -> None:
    magic, hdr_crc = struct.unpack_from("<4sI", data, 0)
    assert magic == b"AOTA", f"Bad AOTA magic: {magic!r}"
    assert hdr_crc == crc32(data[0x08:0x400]), "AOTA header CRC32 mismatch"

    total_len, payload_crc = struct.unpack_from("<II", data, 0x14)
    assert total_len == len(data), f"Length mismatch: {total_len} != {len(data)}"
    assert payload_crc == crc32(data[0x400:]), "AOTA payload CRC32 mismatch"

    entries = parse_aota_entries(data)
    for name, info in entries.items():
        chunk = data[info["off"] : info["off"] + info["len"]]
        assert crc32(chunk) == info["crc"], f"AOTA entry CRC32 mismatch for {name}"

    xml_info = entries["ota.xml"]
    xml_text = data[xml_info["off"] : xml_info["off"] + xml_info["len"]].decode("utf-8")
    for name in ("app.bin", "tone.bin", "mbrec.bin", "param.bin"):
        info = entries[name]
        pattern = (
            rf"<file_name>{re.escape(name)}</file_name>\s*"
            r"<storage_id>\d+</storage_id>\s*"
            r"<file_size>(0x[0-9a-fA-F]+)</file_size>\s*"
            r"<checksum>(0x[0-9a-fA-F]+)</checksum>"
        )
        m = re.search(pattern, xml_text)
        assert m, f"Could not find {name} in ota.xml"
        xml_size = int(m.group(1), 16)
        xml_crc = int(m.group(2), 16)
        assert xml_size == info["len"], f"ota.xml size mismatch for {name}"
        assert xml_crc == info["crc"], f"ota.xml crc mismatch for {name}"


def patch_firmware(src_path: Path, dst_path: Path, mode: str = "skip") -> None:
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
    assert tone_dec[:8] == b"sdfs.bin", "Decrypted tone.bin does not start with sdfs.bin"

    num_entries = struct.unpack_from("<I", tone_dec, 12)[0]
    dir_end = 0x20 + num_entries * 32
    assert struct.unpack_from("<I", tone_dec, 0x18)[0] == sum32(bytes(tone_dec[0x20:dir_end]))
    assert struct.unpack_from("<I", tone_dec, 0x1C)[0] == sum32(bytes(tone_dec[dir_end:]))

    if mode == "skip":
        print(f"[3/6] Renaming {sorted(TARGETS)} -> X_* so tone player skips them (no audio cut)")
    else:
        print(f"[3/6] Replacing {sorted(TARGETS)} with 1-frame (196-byte) silent .act clip")

    patched_names = set()
    for idx in range(num_entries):
        ent_off = 0x20 + idx * 32
        name = tone_dec[ent_off : ent_off + 12].split(b"\x00", 1)[0].decode("ascii")
        if name not in TARGETS:
            continue
        foff, flen, u1, u2, u3 = struct.unpack_from("<IIIII", tone_dec, ent_off + 12)
        orig_audio = bytes(tone_dec[foff : foff + flen])
        assert sum32(orig_audio) == u3, f"Original sum32 mismatch for {name}"

        if mode == "skip":
            new_name = "X" + name[1:]
            tone_dec[ent_off : ent_off + len(new_name)] = new_name.encode("ascii")
            print(f"      Renamed {name:14s} -> {new_name:14s} (audio untouched)")
        else:
            # First 192 bytes of .act is already a valid pure-silence frame; append 39 25 14 27 tail -> 196 bytes (4 + 1*192)
            silent_act = orig_audio[:192] + b"\x39\x25\x14\x27"
            assert len(silent_act) == 196 and len(silent_act) <= flen

            # Write in-place at the exact same offset and zero out the unused remainder of the slot
            tone_dec[foff : foff + len(silent_act)] = silent_act
            tone_dec[foff + len(silent_act) : foff + flen] = b"\x00" * (flen - len(silent_act))

            new_u3 = sum32(silent_act)
            struct.pack_into("<IIIII", tone_dec, ent_off + 12, foff, len(silent_act), u1, u2, new_u3)
            print(f"      Patched {name:14s}: len {flen} -> {len(silent_act)}, sum32 0x{u3:08x} -> 0x{new_u3:08x}")
        patched_names.add(name)

    assert patched_names == TARGETS, f"Did not find all targets: {TARGETS - patched_names}"

    # Update SDFS header checksums (0x18 = dir sum32, 0x1c = data sum32)
    new_dir_sum = sum32(bytes(tone_dec[0x20:dir_end]))
    new_data_sum = sum32(bytes(tone_dec[dir_end:]))
    struct.pack_into("<II", tone_dec, 0x18, new_dir_sum, new_data_sum)

    print("[4/6] Re-encrypting tone.bin and updating ota.xml + AOTA CRC32s")
    new_tone_enc = encrypt_partition(bytes(tone_dec))
    assert decrypt_partition(new_tone_enc) == bytes(tone_dec), "Re-encryption verification failed!"
    new_tone_crc = crc32(new_tone_enc)

    # Write encrypted tone.bin back into AOTA image
    out[tone_info["off"] : tone_info["off"] + tone_info["len"]] = new_tone_enc
    struct.pack_into("<I", out, tone_info["table_off"] + 28, new_tone_crc)

    # Update tone.bin checksum in ota.xml (preserving exact XML byte length)
    xml_orig = bytes(orig[xml_info["off"] : xml_info["off"] + xml_info["len"]]).decode("utf-8")
    old_crc_str = f"<checksum>0x{tone_info['crc']:08x}</checksum>"
    new_crc_str = f"<checksum>0x{new_tone_crc:08x}</checksum>"
    assert xml_orig.count(old_crc_str) == 1, f"Expected 1 occurrence of {old_crc_str} in ota.xml"
    xml_new = xml_orig.replace(old_crc_str, new_crc_str).encode("utf-8")
    assert len(xml_new) == xml_info["len"], "ota.xml length changed!"

    new_xml_crc = crc32(xml_new)
    out[xml_info["off"] : xml_info["off"] + xml_info["len"]] = xml_new
    struct.pack_into("<I", out, xml_info["table_off"] + 28, new_xml_crc)

    # Update AOTA payload CRC32 (0x18) and header CRC32 (0x04)
    new_payload_crc = crc32(bytes(out[0x400:]))
    struct.pack_into("<I", out, 0x18, new_payload_crc)
    new_hdr_crc = crc32(bytes(out[0x08:0x400]))
    struct.pack_into("<I", out, 0x04, new_hdr_crc)

    print(f"[5/6] Writing patched firmware: {dst_path.name}")
    dst_path.write_bytes(bytes(out))

    print("[6/6] Running independent full verification on patched firmware...")
    patched = dst_path.read_bytes()
    verify_aota(patched)

    # Verify non-tone partitions are 100% byte-for-byte identical
    for name in ("app.bin", "mbrec.bin", "param.bin"):
        info = entries[name]
        assert (
            patched[info["off"] : info["off"] + info["len"]]
            == orig[info["off"] : info["off"] + info["len"]]
        ), f"Unexpected modification in {name}!"

    # Verify SDFS integrity inside patched tone.bin
    check_dec = decrypt_partition(patched[tone_info["off"] : tone_info["off"] + tone_info["len"]])
    assert struct.unpack_from("<I", check_dec, 0x18)[0] == sum32(check_dec[0x20:dir_end])
    assert struct.unpack_from("<I", check_dec, 0x1C)[0] == sum32(check_dec[dir_end:])
    names_after = set()
    for idx in range(num_entries):
        ent_off = 0x20 + idx * 32
        name = check_dec[ent_off : ent_off + 12].split(b"\x00", 1)[0].decode("ascii")
        names_after.add(name)
        foff, flen, u1, u2, u3 = struct.unpack_from("<IIIII", check_dec, ent_off + 12)
        if mode == "silent" and name in TARGETS:
            assert flen == 196 and sum32(check_dec[foff : foff + flen]) == u3
    if mode == "skip":
        assert not (TARGETS & names_after), f"Targets still present: {TARGETS & names_after}"

    print("SUCCESS! All AOTA, ota.xml, and SDFS checksums verified 100%.")
    print(f"  Original: {src_path} (tone.bin CRC=0x{tone_info['crc']:08x})")
    print(f"  Patched:  {dst_path} (tone.bin CRC=0x{new_tone_crc:08x})")


if __name__ == "__main__":
    base = Path(__file__).resolve().parent
    mode = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] in ("skip", "silent") else "skip"
    src = Path(sys.argv[2]) if len(sys.argv) > 2 else base / "firmware-original" / "v9pro_headset_1015.bin"
    default_dst = base / "firmware-modificado" / (
        "v9pro_headset_1015_no_mic_cut.bin" if mode == "skip" else "v9pro_headset_1015_silent_mic.bin"
    )
    dst = Path(sys.argv[3]) if len(sys.argv) > 3 else default_dst
    dst.parent.mkdir(parents=True, exist_ok=True)
    patch_firmware(src, dst, mode=mode)
