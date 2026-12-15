#!/usr/bin/env python3
"""
Patch MCHOSE V9 Pro headset firmware (v1.0.1.5 / v9pro_headset_1015.bin) to:
  1. Replace the Music EQ profile (alcfg.bin item 0x60) with a 13-band PEQ
     calibrated to the Δ JM-1 DF (Tilt -1 dB/Oct) target curve, computed from
     @boizoff's IEC 711 measurement and compensating for the stock 0x60 DSP EQ.
  2. Keep the Game (extcfg.bin 0xf0) and Custom (extcfg.bin 0xf1) profiles
     100% untouched so you can A/B compare on the headset.
  3. Apply the silent microphone mute/unmute patch (no voice prompt, no audio cut)
     in tone.bin (V_MICOFF.act -> X_MICOFF.act, V_MICON.act -> X_MICON.act).
"""

import lzma
import re
import struct
import sys
from pathlib import Path

from patch_silent_mic import (
    TARGETS as MIC_TARGETS,
    crc32,
    decrypt_partition,
    encrypt_partition,
    parse_aota_entries,
    sum32,
    verify_aota,
)

# 13-band PEQ for Δ JM-1 DF (Tilt -1 dB/Oct), 48 kHz DSP, Type 1 (Peaking)
# Calibrated from the 50/50 average of @boizoff (IEC 711) and MCHOSE V9 PRO [1].txt,
# compensating for the stock 0x60 Music DSP EQ.
# Format: (freq_hz, q_x10, gain_x10)
# Max composite boost: +3.34 dB -> preamp = -3.4 dB (-34) for zero clipping.
JM1_TILT_PREAMP_X10 = -34
JM1_TILT_BANDS = [
    (22, 9, -43),      #    22 Hz, Q=0.9, -4.3 dB
    (74, 12, -55),     #    74 Hz, Q=1.2, -5.5 dB
    (140, 10, -66),    #   140 Hz, Q=1.0, -6.6 dB
    (229, 10, -58),    #   229 Hz, Q=1.0, -5.8 dB
    (440, 23, 48),     #   440 Hz, Q=2.3, +4.8 dB
    (715, 15, -65),    #   715 Hz, Q=1.5, -6.5 dB
    (1227, 23, 61),    #  1227 Hz, Q=2.3, +6.1 dB
    (1551, 8, -16),    #  1551 Hz, Q=0.8, -1.6 dB
    (2050, 23, 34),    #  2050 Hz, Q=2.3, +3.4 dB
    (2777, 22, 9),     #  2777 Hz, Q=2.2, +0.9 dB
    (4472, 24, 46),    #  4472 Hz, Q=2.4, +4.6 dB
    (6000, 13, -52),   #  6000 Hz, Q=1.3, -5.2 dB
    (8632, 12, 30),    #  8632 Hz, Q=1.2, +3.0 dB
]

EMBEDDED_SDFS_OFF = 0x0BB348
LZMA_DICT_SIZE = 0x1000000
LZMA_FILTERS = [
    {
        "id": lzma.FILTER_LZMA1,
        "lc": 3,
        "lp": 0,
        "pb": 2,
        "dict_size": LZMA_DICT_SIZE,
        "preset": 9 | lzma.PRESET_EXTREME,
    }
]


def decompress_app(app_dec: bytes) -> tuple[bytearray, list[bytes], int]:
    assert app_dec[:8] == b"ACTHHTCA", "Bad app.bin header magic"
    payload_len, payload_sum = struct.unpack_from("<II", app_dec, 0x38)
    assert payload_len == len(app_dec) - 0x40, "app.bin payload_len mismatch"
    assert payload_sum == sum32(app_dec[0x40:]), "app.bin payload sum32 mismatch"

    count, uncomp_sz = struct.unpack_from("<II", app_dec, 0x40)
    sizes = list(struct.unpack_from(f"<{count}I", app_dec, 0x48))
    pos = 0x48 + count * 4
    chunks = []
    full = bytearray()
    for i, sz in enumerate(sizes):
        chunk = app_dec[pos : pos + sz]
        pos += sz
        chunks.append(chunk)
        u_sz = uncomp_sz if i < count - 1 else 0xFFFFFFFFFFFFFFFF
        hdr = chunk[:5] + struct.pack("<Q", u_sz) + chunk[5:]
        dec = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE).decompress(hdr)
        if i < count - 1:
            assert len(dec) == uncomp_sz, f"Chunk {i} size mismatch: {len(dec)}"
        full.extend(dec)
    return full, chunks, uncomp_sz


def compress_actions_lzma(raw_chunk: bytes) -> bytes:
    alone = lzma.compress(raw_chunk, format=lzma.FORMAT_ALONE, filters=LZMA_FILTERS)
    # Strip 8-byte uncompressed size field (bytes 5..13) to match Actions raw LZMA format
    return alone[:5] + alone[13:]


def patch_music_eq_in_sdfs(full: bytearray) -> None:
    sdfs_off = EMBEDDED_SDFS_OFF
    assert full[sdfs_off : sdfs_off + 8] == b"sdfs.bin", "Embedded sdfs.bin not found"
    num_entries = struct.unpack_from("<I", full, sdfs_off + 12)[0]
    dir_end = sdfs_off + 0x20 + num_entries * 32

    assert struct.unpack_from("<I", full, sdfs_off + 0x18)[0] == sum32(bytes(full[sdfs_off + 0x20 : dir_end]))
    assert struct.unpack_from("<I", full, sdfs_off + 0x1C)[0] == sum32(bytes(full[dir_end:]))

    alcfg_ent = None
    for i in range(num_entries):
        eo = sdfs_off + 0x20 + i * 32
        fn = full[eo : eo + 12].split(b"\x00", 1)[0].decode("ascii")
        if fn == "alcfg.bin":
            foff, flen, u1, u2, u3 = struct.unpack_from("<IIIII", full, eo + 12)
            alcfg_ent = (eo, sdfs_off + foff, flen, u1, u2, u3)
            break
    assert alcfg_ent is not None, "alcfg.bin not found in embedded SDFS"

    eo, al_abs, al_len, u1, u2, u3 = alcfg_ent
    assert sum32(bytes(full[al_abs : al_abs + al_len])) == u3, "Original alcfg.bin sum32 mismatch"
    assert full[al_abs : al_abs + 8] == b"CFG\x00VER\x00", "Bad alcfg.bin header"

    # Item 0 (id=0x60, len=1024) starts right after 16-byte header + 4*4-byte directory = +32
    item0_off = al_abs + 32
    dae_en, old_preamp, peq_en = struct.unpack_from("<hhh", full, item0_off + 0x10)
    assert dae_en == 1 and peq_en == 1, f"Unexpected Music DAE flags: dae={dae_en}, peq={peq_en}"

    # Write new preamp
    struct.pack_into("<h", full, item0_off + 0x12, JM1_TILT_PREAMP_X10)

    # Write 20 PEQ bands (+0x20..+0xBF) and 20 enable flags (+0xC0..+0xE7)
    for b in range(20):
        if b < len(JM1_TILT_BANDS):
            fc, q10, g10 = JM1_TILT_BANDS[b]
            struct.pack_into("<hhhh", full, item0_off + 0x20 + b * 8, fc, q10, g10, 1)
            struct.pack_into("<h", full, item0_off + 0xC0 + b * 2, 1)
        else:
            struct.pack_into("<hhhh", full, item0_off + 0x20 + b * 8, 18000, 7, 0, 1)
            struct.pack_into("<h", full, item0_off + 0xC0 + b * 2, 0)

    # Update alcfg.bin entry sum32 + embedded SDFS header dir/data sum32
    new_al_sum = sum32(bytes(full[al_abs : al_abs + al_len]))
    struct.pack_into("<I", full, eo + 28, new_al_sum)
    new_dir_sum = sum32(bytes(full[sdfs_off + 0x20 : dir_end]))
    new_dat_sum = sum32(bytes(full[dir_end:]))
    struct.pack_into("<II", full, sdfs_off + 0x18, new_dir_sum, new_dat_sum)


def patch_tone_skip_mic(tone_dec: bytearray) -> None:
    assert tone_dec[:8] == b"sdfs.bin", "Decrypted tone.bin does not start with sdfs.bin"
    num_entries = struct.unpack_from("<I", tone_dec, 12)[0]
    dir_end = 0x20 + num_entries * 32
    assert struct.unpack_from("<I", tone_dec, 0x18)[0] == sum32(bytes(tone_dec[0x20:dir_end]))
    assert struct.unpack_from("<I", tone_dec, 0x1C)[0] == sum32(bytes(tone_dec[dir_end:]))

    patched = set()
    for idx in range(num_entries):
        eo = 0x20 + idx * 32
        name = tone_dec[eo : eo + 12].split(b"\x00", 1)[0].decode("ascii")
        if name in MIC_TARGETS:
            new_name = "X" + name[1:]
            tone_dec[eo : eo + len(new_name)] = new_name.encode("ascii")
            patched.add(name)
    assert patched == MIC_TARGETS, f"Missing mic targets: {MIC_TARGETS - patched}"

    struct.pack_into(
        "<II",
        tone_dec,
        0x18,
        sum32(bytes(tone_dec[0x20:dir_end])),
        sum32(bytes(tone_dec[dir_end:])),
    )


def build_patched_firmware(src_path: Path, dst_path: Path) -> None:
    orig = src_path.read_bytes()
    print(f"[1/6] Verifying original firmware: {src_path.name} ({len(orig)} bytes)")
    verify_aota(orig)
    entries = parse_aota_entries(orig)

    print("[2/6] Decrypting & decompressing app.bin...")
    app_info = entries["app.bin"]
    app_dec = decrypt_partition(orig[app_info["off"] : app_info["off"] + app_info["len"]])
    full_orig, orig_chunks, uncomp_sz = decompress_app(app_dec)
    full_new = bytearray(full_orig)

    print(f"[3/6] Patching Music EQ (alcfg.bin 0x60) -> JM-1 Tilt ({len(JM1_TILT_BANDS)} bands, preamp={JM1_TILT_PREAMP_X10/10:.1f} dB)...")
    patch_music_eq_in_sdfs(full_new)

    # Recompress ONLY the chunks whose decompressed bytes changed (chunks 10 and 14)
    new_chunks = list(orig_chunks)
    changed_chunks = []
    for i in range(len(orig_chunks)):
        s0 = i * uncomp_sz
        s1 = min(len(full_new), (i + 1) * uncomp_sz)
        if full_new[s0:s1] != full_orig[s0:s1]:
            rc = compress_actions_lzma(bytes(full_new[s0:s1]))
            new_chunks[i] = rc
            changed_chunks.append((i, len(orig_chunks[i]), len(rc)))
    print(f"      Recompressed changed LZMA chunks: {changed_chunks}")

    # Rebuild decrypted app.bin aligned to 0x200 (512 bytes, also multiple of 32 for encryption)
    new_app_body = bytearray()
    new_app_body.extend(struct.pack("<II", len(new_chunks), uncomp_sz))
    new_app_body.extend(struct.pack(f"<{len(new_chunks)}I", *[len(c) for c in new_chunks]))
    for c in new_chunks:
        new_app_body.extend(c)
    total_raw = 0x40 + len(new_app_body)
    aligned_len = (total_raw + 0x1FF) & ~0x1FF
    new_app_body.extend(b"\x00" * (aligned_len - total_raw))

    # Sanity check against fw1_sys flash partition size (0x0A9000 = 692,224 B)
    assert aligned_len <= 0x0A9000, f"app.bin too large for fw1_sys: 0x{aligned_len:x}"

    new_app_hdr = bytearray(app_dec[:0x40])
    struct.pack_into("<II", new_app_hdr, 0x38, len(new_app_body), sum32(bytes(new_app_body)))
    new_app_dec = bytes(new_app_hdr) + bytes(new_app_body)
    new_app_enc = encrypt_partition(new_app_dec)
    assert decrypt_partition(new_app_enc) == new_app_dec, "app.bin encryption roundtrip failed!"
    new_app_crc = crc32(new_app_enc)
    print(f"      app.bin: 0x{app_info['len']:x} -> 0x{len(new_app_enc):x} bytes, CRC=0x{new_app_crc:08x}")

    print("[4/6] Applying silent-mic patch (no audio cut) to tone.bin...")
    tone_info = entries["tone.bin"]
    tone_dec = bytearray(decrypt_partition(orig[tone_info["off"] : tone_info["off"] + tone_info["len"]]))
    patch_tone_skip_mic(tone_dec)
    new_tone_enc = encrypt_partition(bytes(tone_dec))
    assert decrypt_partition(new_tone_enc) == bytes(tone_dec), "tone.bin encryption roundtrip failed!"
    new_tone_crc = crc32(new_tone_enc)

    # Keep mbrec.bin and param.bin 100% original
    mbrec_enc = orig[entries["mbrec.bin"]["off"] : entries["mbrec.bin"]["off"] + entries["mbrec.bin"]["len"]]
    param_enc = orig[entries["param.bin"]["off"] : entries["param.bin"]["off"] + entries["param.bin"]["len"]]

    print("[5/6] Rebuilding AOTA image & updating ota.xml + CRC32s...")
    xml_info = entries["ota.xml"]
    xml_str = orig[xml_info["off"] : xml_info["off"] + xml_info["len"]].decode("utf-8")

    # Update app.bin size and checksum in ota.xml
    old_app_size_str = f"<file_size>0x{app_info['len']:x}</file_size>"
    new_app_size_str = f"<file_size>0x{len(new_app_enc):x}</file_size>"
    assert xml_str.count(old_app_size_str) == 1
    xml_str = xml_str.replace(old_app_size_str, new_app_size_str)

    old_app_crc_str = f"<checksum>0x{app_info['crc']:08x}</checksum>"
    new_app_crc_str = f"<checksum>0x{new_app_crc:08x}</checksum>"
    assert xml_str.count(old_app_crc_str) == 1
    xml_str = xml_str.replace(old_app_crc_str, new_app_crc_str)

    old_tone_crc_str = f"<checksum>0x{tone_info['crc']:08x}</checksum>"
    new_tone_crc_str = f"<checksum>0x{new_tone_crc:08x}</checksum>"
    assert xml_str.count(old_tone_crc_str) == 1
    xml_str = xml_str.replace(old_tone_crc_str, new_tone_crc_str)

    new_xml = xml_str.encode("utf-8")
    new_xml_crc = crc32(new_xml)

    # Assemble AOTA layout (0x400 header, each partition aligned to 0x200)
    aota_hdr = bytearray(orig[:0x400])
    body = bytearray()

    def append_part(name: str, payload: bytes, pcrc: int) -> None:
        # Pad current offset to 0x200 boundary (relative to start of file)
        cur_off = 0x400 + len(body)
        pad = (0x200 - (cur_off % 0x200)) % 0x200
        body.extend(b"\x00" * pad)
        part_off = 0x400 + len(body)
        body.extend(payload)
        t_off = entries[name]["table_off"]
        struct.pack_into("<IIII", aota_hdr, t_off + 16, part_off, len(payload), entries[name]["rsv"], pcrc)

    append_part("ota.xml", new_xml, new_xml_crc)
    append_part("app.bin", new_app_enc, new_app_crc)
    append_part("tone.bin", new_tone_enc, new_tone_crc)
    append_part("mbrec.bin", mbrec_enc, entries["mbrec.bin"]["crc"])
    append_part("param.bin", param_enc, entries["param.bin"]["crc"])

    total_len = 0x400 + len(body)
    payload_crc = crc32(bytes(body))
    struct.pack_into("<II", aota_hdr, 0x14, total_len, payload_crc)
    hdr_crc = crc32(bytes(aota_hdr[0x08:0x400]))
    struct.pack_into("<I", aota_hdr, 0x04, hdr_crc)

    out_bytes = bytes(aota_hdr) + bytes(body)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    dst_path.write_bytes(out_bytes)

    print(f"[6/6] Running independent full verification on {dst_path.name}...")
    patched = dst_path.read_bytes()
    verify_aota(patched)
    p_entries = parse_aota_entries(patched)

    # Verify mbrec.bin and param.bin untouched
    for pname in ("mbrec.bin", "param.bin"):
        assert (
            patched[p_entries[pname]["off"] : p_entries[pname]["off"] + p_entries[pname]["len"]]
            == orig[entries[pname]["off"] : entries[pname]["off"] + entries[pname]["len"]]
        ), f"Unexpected modification in {pname}"

    # Verify app.bin decompresses cleanly and matches exact expected bytes
    p_app_dec = decrypt_partition(
        patched[p_entries["app.bin"]["off"] : p_entries["app.bin"]["off"] + p_entries["app.bin"]["len"]]
    )
    p_full, p_chunks, _ = decompress_app(p_app_dec)
    assert p_full == full_new, "Decompressed patched app.bin mismatch!"

    # Verify embedded SDFS header checksums, untouched files, and patched alcfg.bin
    sdfs_off = EMBEDDED_SDFS_OFF
    n_ent = struct.unpack_from("<I", p_full, sdfs_off + 12)[0]
    sdir_end = sdfs_off + 0x20 + n_ent * 32
    assert struct.unpack_from("<I", p_full, sdfs_off + 0x18)[0] == sum32(bytes(p_full[sdfs_off + 0x20 : sdir_end]))
    assert struct.unpack_from("<I", p_full, sdfs_off + 0x1C)[0] == sum32(bytes(p_full[sdir_end:]))
    for i in range(n_ent):
        eo = sdfs_off + 0x20 + i * 32
        fn = p_full[eo : eo + 12].split(b"\x00", 1)[0].decode("ascii")
        foff, flen, _, _, u3 = struct.unpack_from("<IIIII", p_full, eo + 12)
        blob = bytes(p_full[sdfs_off + foff : sdfs_off + foff + flen])
        if fn == "alcfg.bin":
            assert sum32(blob) == u3, "Patched alcfg.bin sum32 mismatch"
            item0 = blob[32 : 32 + 1024]
            assert struct.unpack_from("<hhh", item0, 0x10) == (1, JM1_TILT_PREAMP_X10, 1)
            for b in range(20):
                fc, q10, g10, ftype = struct.unpack_from("<hhhh", item0, 0x20 + b * 8)
                en = struct.unpack_from("<h", item0, 0xC0 + b * 2)[0]
                if b < len(JM1_TILT_BANDS):
                    assert (fc, q10, g10, ftype, en) == (*JM1_TILT_BANDS[b], 1, 1)
                else:
                    assert en == 0
        else:
            orig_blob = bytes(full_orig[sdfs_off + foff : sdfs_off + foff + flen])
            assert blob == orig_blob, f"{fn} was unexpectedly modified!"

    # Verify tone.bin SDFS & mic skip
    p_tone_dec = decrypt_partition(
        patched[p_entries["tone.bin"]["off"] : p_entries["tone.bin"]["off"] + p_entries["tone.bin"]["len"]]
    )
    tn = struct.unpack_from("<I", p_tone_dec, 12)[0]
    tdir_end = 0x20 + tn * 32
    assert struct.unpack_from("<I", p_tone_dec, 0x18)[0] == sum32(p_tone_dec[0x20:tdir_end])
    assert struct.unpack_from("<I", p_tone_dec, 0x1C)[0] == sum32(p_tone_dec[tdir_end:])
    tnames = {p_tone_dec[0x20 + i * 32 : 0x20 + i * 32 + 12].split(b"\x00", 1)[0].decode("ascii") for i in range(tn)}
    assert not (MIC_TARGETS & tnames), "Mic targets still present in tone.bin!"

    print("SUCCESS! All AOTA, ota.xml, LZMA, embedded SDFS, EQ, and tone.bin checks passed 100%.")
    print(f"  Output: {dst_path} ({len(patched)} bytes)")


if __name__ == "__main__":
    base = Path(__file__).resolve().parent
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else base / "firmware-original" / "v9pro_headset_1015.bin"
    dst = (
        Path(sys.argv[2])
        if len(sys.argv) > 2
        else base / "firmware-modificado" / "v9pro_headset_1015_jm1_tilt_no_mic_cut.bin"
    )
    build_patched_firmware(src, dst)
