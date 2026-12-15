#!/usr/bin/env python3
"""Shared Actions Semiconductor AOTA, partition cipher, SDFS, and LZMA utilities.

This module implements the binary primitives shared by the MCHOSE V9 Pro
headset and 2.4 GHz dongle firmware patchers:

  - Actions 32-byte block obfuscation cipher (XOR + parity-conditioned feedback).
  - Little-endian 32-bit word sum (``sum32``) and IEEE CRC-32 (``crc32``).
  - AOTA firmware container parsing, full validation, and 512-byte aligned rebuilds.
  - Actions raw LZMA1 chunk decompression and recompression (``ACTHHTCA`` format).
"""

from __future__ import annotations

import lzma
import re
import struct
import zlib
from typing import TypedDict

# Actions Semiconductor 32-byte block cipher constants (recovered from 1015.bin).
CIPHER_KEY = bytes.fromhex(
    "a74f9dd95066da064987ae89848f3e28d77c3e2ffdc9905313252ae3e0538173"
)
CIPHER_FEEDBACK = bytes.fromhex(
    "028789956c9ff8766ad3e282450e9d997104eb7709b58d7a5789346834bfa8"
)

# Actions raw LZMA1 encoder settings matching stock app.bin chunks.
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

AOTA_HEADER_SIZE = 0x400
AOTA_TABLE_OFFSET = 0x200
AOTA_MAX_ENTRIES = 16
AOTA_ALIGN = 0x200


class AotaEntry(TypedDict):
    """Metadata for a single partition entry inside the AOTA header table."""

    table_off: int
    off: int
    len: int
    rsv: int
    crc: int


def decrypt_block(block: bytes) -> bytes:
    """Decrypt a single 32-byte Actions partition block.

    Each block is XORed with ``CIPHER_KEY`` and then decoded sequentially:
    whenever byte ``i`` has odd parity in bits ``[5:2]`` (mask ``0x3C``),
    all subsequent bytes in the block are XORed with ``CIPHER_FEEDBACK``.

    Args:
        block: Encrypted 32-byte block.

    Returns:
        Decrypted 32-byte plaintext block.

    Raises:
        ValueError: If ``block`` is not exactly 32 bytes long.
    """
    if len(block) != 32:
        raise ValueError(f"Expected 32-byte block, got {len(block)} bytes.")
    out = bytearray(block[i] ^ CIPHER_KEY[i] for i in range(32))
    for i in range(32):
        if bin(out[i] & 0x3C).count("1") & 1:
            for j in range(31 - i):
                out[i + 1 + j] ^= CIPHER_FEEDBACK[j]
    return bytes(out)


def encrypt_block(plaintext: bytes) -> bytes:
    """Encrypt a single 32-byte Actions partition block.

    Exact inverse of :func:`decrypt_block`.

    Args:
        plaintext: Decrypted 32-byte block.

    Returns:
        Encrypted 32-byte block.

    Raises:
        ValueError: If ``plaintext`` is not exactly 32 bytes long.
    """
    if len(plaintext) != 32:
        raise ValueError(f"Expected 32-byte block, got {len(plaintext)} bytes.")
    out = bytearray(plaintext)
    for i in range(32):
        if bin(plaintext[i] & 0x3C).count("1") & 1:
            for j in range(31 - i):
                out[i + 1 + j] ^= CIPHER_FEEDBACK[j]
    return bytes(out[i] ^ CIPHER_KEY[i] for i in range(32))


def decrypt_partition(buf: bytes) -> bytes:
    """Decrypt an entire AOTA partition buffer in 32-byte blocks.

    Args:
        buf: Encrypted partition bytes (length must be a multiple of 32).

    Returns:
        Decrypted partition bytes.

    Raises:
        ValueError: If ``len(buf)`` is not a multiple of 32.
    """
    if len(buf) % 32 != 0:
        raise ValueError(f"Partition length {len(buf)} is not a multiple of 32.")
    return b"".join(decrypt_block(buf[i : i + 32]) for i in range(0, len(buf), 32))


def encrypt_partition(buf: bytes) -> bytes:
    """Encrypt an entire AOTA partition buffer in 32-byte blocks.

    Args:
        buf: Plaintext partition bytes (length must be a multiple of 32).

    Returns:
        Encrypted partition bytes.

    Raises:
        ValueError: If ``len(buf)`` is not a multiple of 32.
    """
    if len(buf) % 32 != 0:
        raise ValueError(f"Partition length {len(buf)} is not a multiple of 32.")
    return b"".join(encrypt_block(buf[i : i + 32]) for i in range(0, len(buf), 32))


def sum32(buf: bytes) -> int:
    """Compute the little-endian 32-bit unsigned word sum (zero-padded).

    Used by Actions SDFS headers, SDFS file entries, and ``app.bin`` headers.

    Args:
        buf: Input byte sequence.

    Returns:
        Unsigned 32-bit word sum modulo ``2**32``.
    """
    pad = buf + b"\x00" * ((4 - len(buf) % 4) % 4)
    return sum(struct.unpack("<" + "I" * (len(pad) // 4), pad)) & 0xFFFFFFFF


def crc32(buf: bytes) -> int:
    """Compute standard unsigned IEEE CRC-32.

    Args:
        buf: Input byte sequence.

    Returns:
        Unsigned 32-bit CRC-32 value.
    """
    return zlib.crc32(buf) & 0xFFFFFFFF


def parse_aota_entries(data: bytes) -> dict[str, AotaEntry]:
    """Parse the 16-slot partition directory at offset ``0x200`` of an AOTA file.

    Args:
        data: Full AOTA firmware image bytes.

    Returns:
        Mapping of partition filename (e.g. ``"app.bin"``) to its
        :class:`AotaEntry` metadata.
    """
    entries: dict[str, AotaEntry] = {}
    for i in range(AOTA_MAX_ENTRIES):
        off = AOTA_TABLE_OFFSET + i * 32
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
    """Run full integrity verification on an AOTA firmware image.

    Checks magic bytes, header CRC-32, total length, payload CRC-32, every
    partition table entry CRC-32, and cross-checks sizes and CRCs against
    ``ota.xml``.

    Args:
        data: Full AOTA firmware image bytes.

    Raises:
        AssertionError: If any header, payload, entry, or XML check fails.
    """
    magic, hdr_crc = struct.unpack_from("<4sI", data, 0)
    assert magic == b"AOTA", f"Bad AOTA magic: {magic!r}"
    assert hdr_crc == crc32(data[0x08:AOTA_HEADER_SIZE]), "AOTA header CRC32 mismatch"

    total_len, payload_crc = struct.unpack_from("<II", data, 0x14)
    assert total_len == len(data), f"Length mismatch: {total_len} != {len(data)}"
    assert payload_crc == crc32(data[AOTA_HEADER_SIZE:]), "AOTA payload CRC32 mismatch"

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
        match = re.search(pattern, xml_text)
        assert match, f"Could not find {name} in ota.xml"
        assert int(match.group(1), 16) == info["len"], f"ota.xml size mismatch for {name}"
        assert int(match.group(2), 16) == info["crc"], f"ota.xml crc mismatch for {name}"


def decompress_app(app_dec: bytes) -> tuple[bytearray, list[bytes], int]:
    """Decompress a decrypted ``app.bin`` (``ACTHHTCA`` chunked LZMA1 format).

    Actions ``app.bin`` starts with a 64-byte header (magic ``ACTHHTCA``,
    payload length and ``sum32`` at ``0x38``), followed by a chunk count,
    uncompressed chunk size (typically ``0x12000``), an array of compressed
    chunk lengths, and raw LZMA1 streams (standard ``FORMAT_ALONE`` with the
    8-byte uncompressed size field stripped).

    Args:
        app_dec: Decrypted ``app.bin`` partition bytes.

    Returns:
        Tuple of ``(decompressed_bytes, raw_compressed_chunks, chunk_uncomp_size)``.

    Raises:
        AssertionError: If header magic, payload length, checksum, or chunk
            decompression sizes do not match.
    """
    assert app_dec[:8] == b"ACTHHTCA", "Bad app.bin header magic"
    payload_len, payload_sum = struct.unpack_from("<II", app_dec, 0x38)
    assert payload_len == len(app_dec) - 0x40, "app.bin payload_len mismatch"
    assert payload_sum == sum32(app_dec[0x40:]), "app.bin payload sum32 mismatch"

    count, uncomp_sz = struct.unpack_from("<II", app_dec, 0x40)
    sizes = list(struct.unpack_from(f"<{count}I", app_dec, 0x48))
    pos = 0x48 + count * 4
    chunks: list[bytes] = []
    full = bytearray()
    for i, sz in enumerate(sizes):
        chunk = app_dec[pos : pos + sz]
        pos += sz
        chunks.append(chunk)
        # Re-insert the 8-byte uncompressed size field expected by Python's FORMAT_ALONE.
        u_sz = uncomp_sz if i < count - 1 else 0xFFFFFFFFFFFFFFFF
        hdr = chunk[:5] + struct.pack("<Q", u_sz) + chunk[5:]
        dec = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE).decompress(hdr)
        if i < count - 1:
            assert len(dec) == uncomp_sz, f"Chunk {i} size mismatch: {len(dec)}"
        full.extend(dec)
    return full, chunks, uncomp_sz


def compress_actions_lzma(raw_chunk: bytes) -> bytes:
    """Compress a single ``app.bin`` chunk into Actions raw LZMA1 format.

    Args:
        raw_chunk: Uncompressed chunk bytes.

    Returns:
        Compressed chunk bytes with the 8-byte ``FORMAT_ALONE`` size field
        stripped (5-byte LZMA properties + compressed stream).
    """
    alone = lzma.compress(raw_chunk, format=lzma.FORMAT_ALONE, filters=LZMA_FILTERS)
    return alone[:5] + alone[13:]


def rebuild_aota_image(
    orig: bytes,
    entries: dict[str, AotaEntry],
    parts: list[tuple[str, bytes, int]],
) -> bytes:
    """Assemble a 512-byte aligned AOTA firmware image with updated CRCs.

    Args:
        orig: Original AOTA image bytes (used as the header template).
        entries: Parsed partition directory from ``orig``.
        parts: Ordered list of ``(partition_name, payload_bytes, crc32_value)``.

    Returns:
        Complete AOTA image bytes with updated partition table offsets/sizes/CRCs,
        payload CRC-32, total length, and header CRC-32.
    """
    aota_hdr = bytearray(orig[:AOTA_HEADER_SIZE])
    body = bytearray()

    for name, payload, pcrc in parts:
        cur_off = AOTA_HEADER_SIZE + len(body)
        pad = (AOTA_ALIGN - (cur_off % AOTA_ALIGN)) % AOTA_ALIGN
        body.extend(b"\x00" * pad)
        part_off = AOTA_HEADER_SIZE + len(body)
        body.extend(payload)
        t_off = entries[name]["table_off"]
        struct.pack_into("<IIII", aota_hdr, t_off + 16, part_off, len(payload), entries[name]["rsv"], pcrc)

    total_len = AOTA_HEADER_SIZE + len(body)
    payload_crc = crc32(bytes(body))
    struct.pack_into("<II", aota_hdr, 0x14, total_len, payload_crc)
    hdr_crc = crc32(bytes(aota_hdr[0x08:AOTA_HEADER_SIZE]))
    struct.pack_into("<I", aota_hdr, 0x04, hdr_crc)
    return bytes(aota_hdr) + bytes(body)
