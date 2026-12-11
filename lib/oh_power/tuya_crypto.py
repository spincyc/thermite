"""Pure-Python stdlib AES-128 (FIPS 197), AES-128-ECB, and AES-128-GCM
(NIST SP 800-38D) primitives for Tuya Local protocol v3.1–v3.5.

Zero third-party dependencies so the localhost power helper runs inside the
pinned stdlib-only Python container image alongside oh_climate and oh_appliances.
All tag verification uses constant-time hmac.compare_digest().
"""

from __future__ import annotations

import hmac
import struct

# Standard FIPS 197 AES S-Box and inverse S-Box.
_SBOX: tuple[int, ...] = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)

_INV_SBOX: tuple[int, ...] = tuple(
    _SBOX.index(i) for i in range(256)
)

_RCON: tuple[int, ...] = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if (a & 0x80) else (a << 1)


def _gmul(a: int, b: int) -> int:
    res = 0
    for _ in range(8):
        if b & 1:
            res ^= a
        a = _xtime(a)
        b >>= 1
    return res


_MUL2 = tuple(_gmul(i, 2) for i in range(256))
_MUL3 = tuple(_gmul(i, 3) for i in range(256))
_MUL9 = tuple(_gmul(i, 9) for i in range(256))
_MUL11 = tuple(_gmul(i, 11) for i in range(256))
_MUL13 = tuple(_gmul(i, 13) for i in range(256))
_MUL14 = tuple(_gmul(i, 14) for i in range(256))

_GCM_R = 0xE1000000000000000000000000000000


class CryptoError(ValueError):
    """Raised on invalid key length, padding, or GCM authentication tag failure."""


def _expand_key_128(key: bytes) -> list[list[int]]:
    if len(key) != 16:
        raise CryptoError(f"AES-128 key must be 16 bytes, got {len(key)}")
    w: list[list[int]] = [list(key[i : i + 4]) for i in range(0, 16, 4)]
    for i in range(4, 44):
        temp = list(w[i - 1])
        if i % 4 == 0:
            temp = [_SBOX[temp[1]] ^ _RCON[i // 4 - 1], _SBOX[temp[2]], _SBOX[temp[3]], _SBOX[temp[0]]]
        prev = w[i - 4]
        w.append([prev[0] ^ temp[0], prev[1] ^ temp[1], prev[2] ^ temp[2], prev[3] ^ temp[3]])
    return [w[r * 4] + w[r * 4 + 1] + w[r * 4 + 2] + w[r * 4 + 3] for r in range(11)]


def aes128_encrypt_block(key: bytes, block: bytes) -> bytes:
    """Encrypt one 16-byte block with AES-128 (FIPS 197)."""
    if len(block) != 16:
        raise CryptoError(f"AES block must be 16 bytes, got {len(block)}")
    rk = _expand_key_128(key)
    s = [block[i] ^ rk[0][i] for i in range(16)]
    sbox = _SBOX
    m2, m3 = _MUL2, _MUL3
    for rnd in range(1, 10):
        # SubBytes + ShiftRows
        t0, t1, t2, t3 = sbox[s[0]], sbox[s[5]], sbox[s[10]], sbox[s[15]]
        t4, t5, t6, t7 = sbox[s[4]], sbox[s[9]], sbox[s[14]], sbox[s[3]]
        t8, t9, t10, t11 = sbox[s[8]], sbox[s[13]], sbox[s[2]], sbox[s[7]]
        t12, t13, t14, t15 = sbox[s[12]], sbox[s[1]], sbox[s[6]], sbox[s[11]]
        k = rk[rnd]
        # MixColumns + AddRoundKey
        s = [
            m2[t0] ^ m3[t1] ^ t2 ^ t3 ^ k[0],
            t0 ^ m2[t1] ^ m3[t2] ^ t3 ^ k[1],
            t0 ^ t1 ^ m2[t2] ^ m3[t3] ^ k[2],
            m3[t0] ^ t1 ^ t2 ^ m2[t3] ^ k[3],
            m2[t4] ^ m3[t5] ^ t6 ^ t7 ^ k[4],
            t4 ^ m2[t5] ^ m3[t6] ^ t7 ^ k[5],
            t4 ^ t5 ^ m2[t6] ^ m3[t7] ^ k[6],
            m3[t4] ^ t5 ^ t6 ^ m2[t7] ^ k[7],
            m2[t8] ^ m3[t9] ^ t10 ^ t11 ^ k[8],
            t8 ^ m2[t9] ^ m3[t10] ^ t11 ^ k[9],
            t8 ^ t9 ^ m2[t10] ^ m3[t11] ^ k[10],
            m3[t8] ^ t9 ^ t10 ^ m2[t11] ^ k[11],
            m2[t12] ^ m3[t13] ^ t14 ^ t15 ^ k[12],
            t12 ^ m2[t13] ^ m3[t14] ^ t15 ^ k[13],
            t12 ^ t13 ^ m2[t14] ^ m3[t15] ^ k[14],
            m3[t12] ^ t13 ^ t14 ^ m2[t15] ^ k[15],
        ]
    k = rk[10]
    return bytes((
        sbox[s[0]] ^ k[0], sbox[s[5]] ^ k[1], sbox[s[10]] ^ k[2], sbox[s[15]] ^ k[3],
        sbox[s[4]] ^ k[4], sbox[s[9]] ^ k[5], sbox[s[14]] ^ k[6], sbox[s[3]] ^ k[7],
        sbox[s[8]] ^ k[8], sbox[s[13]] ^ k[9], sbox[s[2]] ^ k[10], sbox[s[7]] ^ k[11],
        sbox[s[12]] ^ k[12], sbox[s[1]] ^ k[13], sbox[s[6]] ^ k[14], sbox[s[11]] ^ k[15],
    ))


def aes128_decrypt_block(key: bytes, block: bytes) -> bytes:
    """Decrypt one 16-byte block with AES-128 (FIPS 197)."""
    if len(block) != 16:
        raise CryptoError(f"AES block must be 16 bytes, got {len(block)}")
    rk = _expand_key_128(key)
    s = [block[i] ^ rk[10][i] for i in range(16)]
    isbox = _INV_SBOX
    m9, m11, m13, m14 = _MUL9, _MUL11, _MUL13, _MUL14
    for rnd in range(9, 0, -1):
        # InvShiftRows + InvSubBytes + AddRoundKey
        k = rk[rnd]
        t0, t1, t2, t3 = isbox[s[0]] ^ k[0], isbox[s[13]] ^ k[1], isbox[s[10]] ^ k[2], isbox[s[7]] ^ k[3]
        t4, t5, t6, t7 = isbox[s[4]] ^ k[4], isbox[s[1]] ^ k[5], isbox[s[14]] ^ k[6], isbox[s[11]] ^ k[7]
        t8, t9, t10, t11 = isbox[s[8]] ^ k[8], isbox[s[5]] ^ k[9], isbox[s[2]] ^ k[10], isbox[s[15]] ^ k[11]
        t12, t13, t14, t15 = isbox[s[12]] ^ k[12], isbox[s[9]] ^ k[13], isbox[s[6]] ^ k[14], isbox[s[3]] ^ k[15]
        # InvMixColumns
        s = [
            m14[t0] ^ m11[t1] ^ m13[t2] ^ m9[t3],
            m9[t0] ^ m14[t1] ^ m11[t2] ^ m13[t3],
            m13[t0] ^ m9[t1] ^ m14[t2] ^ m11[t3],
            m11[t0] ^ m13[t1] ^ m9[t2] ^ m14[t3],
            m14[t4] ^ m11[t5] ^ m13[t6] ^ m9[t7],
            m9[t4] ^ m14[t5] ^ m11[t6] ^ m13[t7],
            m13[t4] ^ m9[t5] ^ m14[t6] ^ m11[t7],
            m11[t4] ^ m13[t5] ^ m9[t6] ^ m14[t7],
            m14[t8] ^ m11[t9] ^ m13[t10] ^ m9[t11],
            m9[t8] ^ m14[t9] ^ m11[t10] ^ m13[t11],
            m13[t8] ^ m9[t9] ^ m14[t10] ^ m11[t11],
            m11[t8] ^ m13[t9] ^ m9[t10] ^ m14[t11],
            m14[t12] ^ m11[t13] ^ m13[t14] ^ m9[t15],
            m9[t12] ^ m14[t13] ^ m11[t14] ^ m13[t15],
            m13[t12] ^ m9[t13] ^ m14[t14] ^ m11[t15],
            m11[t12] ^ m13[t13] ^ m9[t14] ^ m14[t15],
        ]
    k = rk[0]
    return bytes((
        isbox[s[0]] ^ k[0], isbox[s[13]] ^ k[1], isbox[s[10]] ^ k[2], isbox[s[7]] ^ k[3],
        isbox[s[4]] ^ k[4], isbox[s[1]] ^ k[5], isbox[s[14]] ^ k[6], isbox[s[11]] ^ k[7],
        isbox[s[8]] ^ k[8], isbox[s[5]] ^ k[9], isbox[s[2]] ^ k[10], isbox[s[15]] ^ k[11],
        isbox[s[12]] ^ k[12], isbox[s[9]] ^ k[13], isbox[s[6]] ^ k[14], isbox[s[3]] ^ k[15],
    ))


def pkcs7_pad(data: bytes, block_size: int = 16) -> bytes:
    pad_len = block_size - (len(data) % block_size)
    return data + bytes([pad_len]) * pad_len


def pkcs7_unpad(data: bytes, block_size: int = 16) -> bytes:
    if not data or len(data) % block_size != 0:
        raise CryptoError("invalid PKCS#7 padded length")
    pad_len = data[-1]
    if pad_len < 1 or pad_len > block_size or not data.endswith(bytes([pad_len]) * pad_len):
        raise CryptoError("invalid PKCS#7 padding")
    return data[:-pad_len]


def aes128_ecb_encrypt(key: bytes, plaintext: bytes, *, pad: bool = True) -> bytes:
    data = pkcs7_pad(plaintext) if pad else plaintext
    if len(data) % 16 != 0:
        raise CryptoError("unpadded AES-ECB plaintext must be a multiple of 16 bytes")
    return b"".join(aes128_encrypt_block(key, data[i : i + 16]) for i in range(0, len(data), 16))


def aes128_ecb_decrypt(key: bytes, ciphertext: bytes, *, unpad: bool = True) -> bytes:
    if not ciphertext or len(ciphertext) % 16 != 0:
        raise CryptoError("AES-ECB ciphertext must be a non-empty multiple of 16 bytes")
    plain = b"".join(aes128_decrypt_block(key, ciphertext[i : i + 16]) for i in range(0, len(ciphertext), 16))
    return pkcs7_unpad(plain) if unpad else plain


def _gf128_mul(x: int, y: int) -> int:
    z = 0
    v = y
    for bit in range(127, -1, -1):
        if (x >> bit) & 1:
            z ^= v
        if v & 1:
            v = (v >> 1) ^ _GCM_R
        else:
            v >>= 1
    return z


def _ghash(h: int, aad: bytes, ciphertext: bytes) -> bytes:
    y = 0
    for buf in (aad, ciphertext):
        full = len(buf) // 16
        for i in range(full):
            block = int.from_bytes(buf[i * 16 : (i + 1) * 16], "big")
            y = _gf128_mul(y ^ block, h)
        rem = len(buf) % 16
        if rem:
            padded = buf[full * 16 :] + b"\x00" * (16 - rem)
            y = _gf128_mul(y ^ int.from_bytes(padded, "big"), h)
    lengths = struct.pack(">QQ", len(aad) * 8, len(ciphertext) * 8)
    y = _gf128_mul(y ^ int.from_bytes(lengths, "big"), h)
    return y.to_bytes(16, "big")


def _inc32(counter_block: bytes) -> bytes:
    ctr = (int.from_bytes(counter_block[12:16], "big") + 1) & 0xFFFFFFFF
    return counter_block[:12] + ctr.to_bytes(4, "big")


def _gctr(key: bytes, icb: bytes, data: bytes) -> bytes:
    if not data:
        return b""
    out = bytearray(len(data))
    cb = icb
    for offset in range(0, len(data), 16):
        keystream = aes128_encrypt_block(key, cb)
        chunk = data[offset : offset + 16]
        for i, byte in enumerate(chunk):
            out[offset + i] = byte ^ keystream[i]
        cb = _inc32(cb)
    return bytes(out)


def _gcm_j0(h: int, iv: bytes) -> bytes:
    if len(iv) == 12:
        return iv + b"\x00\x00\x00\x01"
    return _ghash(h, b"", iv)


def aes128_gcm_encrypt(key: bytes, iv: bytes, plaintext: bytes, aad: bytes = b"") -> tuple[bytes, bytes]:
    """Encrypt with AES-128-GCM (NIST SP 800-38D). Returns (ciphertext, 16-byte tag)."""
    if not iv:
        raise CryptoError("GCM IV must be non-empty")
    h = int.from_bytes(aes128_encrypt_block(key, b"\x00" * 16), "big")
    j0 = _gcm_j0(h, iv)
    ciphertext = _gctr(key, _inc32(j0), plaintext)
    s = _ghash(h, aad, ciphertext)
    tag_mask = aes128_encrypt_block(key, j0)
    tag = bytes(a ^ b for a, b in zip(s, tag_mask, strict=True))
    return ciphertext, tag


def aes128_gcm_decrypt(key: bytes, iv: bytes, ciphertext: bytes, tag: bytes, aad: bytes = b"") -> bytes:
    """Decrypt and authenticate with AES-128-GCM (NIST SP 800-38D)."""
    if not iv:
        raise CryptoError("GCM IV must be non-empty")
    if len(tag) != 16:
        raise CryptoError(f"GCM tag must be 16 bytes, got {len(tag)}")
    h = int.from_bytes(aes128_encrypt_block(key, b"\x00" * 16), "big")
    j0 = _gcm_j0(h, iv)
    s = _ghash(h, aad, ciphertext)
    tag_mask = aes128_encrypt_block(key, j0)
    expected = bytes(a ^ b for a, b in zip(s, tag_mask, strict=True))
    if not hmac.compare_digest(expected, tag):
        raise CryptoError("AES-GCM authentication tag mismatch")
    return _gctr(key, _inc32(j0), ciphertext)
