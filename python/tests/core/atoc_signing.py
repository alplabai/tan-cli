# SPDX-License-Identifier: Apache-2.0
"""Invented RSA-3072 keys and signatures for the synthetic boot lists (`atoc_bytes`).

A key has twelve 256-bit primes from a seeded generator, so it is made in milliseconds and is
worthless as a real key. The signing is written here on its own, not taken from the code under
test."""
from __future__ import annotations

import functools
import hashlib
import math
import random

E, SIZE = 65537, 384


def _is_prime(n: int, rng: random.Random) -> bool:
    if any(n % p == 0 for p in (3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37)):
        return False
    odd, twos = n - 1, 0
    while odd % 2 == 0:
        odd, twos = odd // 2, twos + 1
    for _ in range(12):
        x = pow(rng.randrange(2, n - 1), odd, n)
        if x not in (1, n - 1) and all((x := x * x % n) != n - 1 for _ in range(twos - 1)):
            return False
    return True


@functools.lru_cache(maxsize=None)
def key(label: bytes, number: int) -> tuple[int, ...]:
    """The primes, always the same ones for the same arguments. Their product is the modulus."""
    rng = random.Random(b"%b/%d" % (label, number))
    primes: set[int] = set()
    while len(primes) < 12:
        n = 0xFF << 248 | rng.getrandbits(248) | 1
        if n % E != 1 and _is_prime(n, rng):
            primes.add(n)
    return tuple(primes)


def public(label: bytes, number: int) -> bytes:
    """The modulus and the 20 bytes that follow it in a certificate (here: made up)."""
    modulus = math.prod(key(label, number)).to_bytes(SIZE, "big")
    return modulus + hashlib.sha256(modulus).digest()[:20]


@functools.lru_cache(maxsize=None)
def sign(message: bytes, label: bytes, number: int) -> bytes:
    """RSASSA-PSS, SHA-256, 32 bytes of salt (RFC 8017, 9.1.1), stored little-endian."""
    salt = hashlib.sha256(b"salt" + message).digest()
    digest = hashlib.sha256(bytes(8) + hashlib.sha256(message).digest() + salt).digest()
    block = bytes(SIZE - 32 - 1 - 32 - 1) + b"\x01" + salt
    stream = b"".join(
        hashlib.sha256(digest + i.to_bytes(4, "big")).digest() for i in range(11))
    masked = bytearray(a ^ b for a, b in zip(block, stream))
    masked[0] &= 0x7F
    primes = key(label, number)
    n, value = math.prod(primes), int.from_bytes(masked + digest + b"\xbc", "big")
    signature = sum(  # one small power for each prime, joined by the Chinese remainder theorem
        pow(value, pow(E, -1, p - 1), p) * (n // p) * pow(n // p, -1, p) for p in primes)
    return (signature % n).to_bytes(SIZE, "little")
