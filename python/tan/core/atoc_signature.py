# SPDX-License-Identifier: Apache-2.0
"""Check the signatures in the certificates of one boot-list entry (tan-cli#1696). Pure: no IO.

This finds damaged certificates. It does not say that the board accepts them: the first key
must be one that the chip knows, and tan cannot see which one that is.

An entry has 0 or more key certificates and then one content certificate. Each has a header
(magic, version, size of the signed part in words, flags), an RSA-3072 modulus, 20 bytes that
belong to the key, its own fields, and the signature over all of that. The last 32 bytes that a
key certificate signs are the SHA-256 of the next certificate's modulus and 20 bytes.

Source of this structure and of the signature scheme (RSASSA-PSS): Arm's CryptoCell-312 code
in Trusted Firmware-M, `lib/ext/cryptocell-312-runtime/codesafe/src/secure_boot_debug`
(`common/common_cert_parser.c`, `common/common_cert_verify.c`, `crypto_driver/rsa_verify.c`).
The header values, the sizes and the byte orders are derived from packages made with SETOOLS
SE_FW_1.110.00."""
from __future__ import annotations

import hashlib
import struct

VALID = "valid"
INVALID = "invalid"
NOT_CHECKED = "not-checked"

_EXPONENT = 65537
_KEY_LEN = 384
_HASH_LEN = SALT_LEN = 32
_HEADER_LEN = 16
#: The modulus and the 20 bytes after it: what the certificate before it has the hash of.
_PUBLIC_END = _HEADER_LEN + _KEY_LEN + 20

_KEY_WORDS, _CONTENT_WORDS = 0x72, 0x77
_KEY_HEADERS = (struct.pack("<4s3I", b"ckBS", 0x10000, _KEY_WORDS, 1),)
#: The flags of a program that runs in place, and of one that is copied first.
_CONTENT_HEADERS = tuple(
    struct.pack("<4s3I", b"ccBS", 0x10000, _CONTENT_WORDS, flags) for flags in (0x1010F, 0x1022F))


def check_certificates(data: bytes, key_certificates: int) -> tuple[str, str]:
    """`(VALID, "")`, or `INVALID` or `NOT_CHECKED` with the reason. `data` starts at the first
    certificate of the entry. Never raises, whatever the bytes are."""
    signed, signatures, at = [], [], 0
    for number in range(key_certificates + 1):
        last = number == key_certificates
        if data[at : at + _HEADER_LEN] not in (_CONTENT_HEADERS if last else _KEY_HEADERS):
            return NOT_CHECKED, "a certificate has a header tan has not seen before"
        end = at + 4 * (_CONTENT_WORDS if last else _KEY_WORDS)
        signed.append(data[at:end])
        signatures.append(data[end : end + _KEY_LEN])
        at = end + _KEY_LEN
    if not all(map(_signature_is_valid, signed, signatures)):
        return INVALID, "the signature of a certificate is not valid"
    for this, following in zip(signed, signed[1:]):
        if hashlib.sha256(following[_HEADER_LEN:_PUBLIC_END]).digest() != this[-_HASH_LEN:]:
            return INVALID, "the certificates do not belong together"
    return VALID, ""


def _signature_is_valid(signed: bytes, signature: bytes) -> bool:
    """RSASSA-PSS-VERIFY (RFC 8017, 8.1.2 and 9.1.2) with SHA-256 and 32 bytes of salt, with the
    key that the certificate itself holds."""
    modulus = int.from_bytes(signed[_HEADER_LEN : _HEADER_LEN + _KEY_LEN], "big")
    value = int.from_bytes(signature, "little")
    # A 3072-bit modulus has its top bit set and is odd.
    if modulus.bit_length() != 8 * _KEY_LEN or not modulus & 1 or value >= modulus:
        return False
    if len(signature) != _KEY_LEN:
        return False
    encoded = pow(value, _EXPONENT, modulus).to_bytes(_KEY_LEN, "big")
    masked, digest = encoded[: -_HASH_LEN - 1], encoded[-_HASH_LEN - 1 : -1]
    if encoded[-1] != 0xBC or encoded[0] & 0x80:
        return False
    blocks = (len(masked) + _HASH_LEN - 1) // _HASH_LEN
    mask = b"".join(
        hashlib.sha256(digest + i.to_bytes(4, "big")).digest() for i in range(blocks))
    block = bytearray(a ^ b for a, b in zip(masked, mask))
    block[0] &= 0x7F
    padding, salt = block[:-SALT_LEN], block[-SALT_LEN:]
    if padding != bytes(len(padding) - 1) + b"\x01":
        return False
    message = bytes(8) + hashlib.sha256(signed).digest() + salt
    return hashlib.sha256(message).digest() == digest
