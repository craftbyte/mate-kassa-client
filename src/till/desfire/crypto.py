"""The cryptography of a DESFire EV3 card: AES, CMAC, CRC and AN10922.

Section numbers are those of the MIFARE DESFire EV3 data sheet.
"""

import zlib

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

try:  # where TripleDES lives depends on the version of `cryptography`
    from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES
except ImportError:  # pragma: no cover
    from cryptography.hazmat.primitives.ciphers.algorithms import TripleDES  # type: ignore[no-redef]

BLOCK = 16
ZERO_IV = bytes(BLOCK)


def xor(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b, strict=True))


def rotate_left(data: bytes) -> bytes:
    """Rotate by one byte: what both sides do to the other's random number."""
    return data[1:] + data[:1]


def aes_ecb(key: bytes, block: bytes) -> bytes:
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(block) + encryptor.finalize()


def aes_cbc_encrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return encryptor.update(data) + encryptor.finalize()


def aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return decryptor.update(data) + decryptor.finalize()


def _three_keys(key: bytes) -> bytes:
    """A 2TDEA key (K1 || K2) in the three-key form K1 || K2 || K1."""
    return key + key[:8] if len(key) == 16 else key


def tdes_cbc_encrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    encryptor = Cipher(TripleDES(_three_keys(key)), modes.CBC(iv)).encryptor()
    return encryptor.update(data) + encryptor.finalize()


def tdes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    decryptor = Cipher(TripleDES(_three_keys(key)), modes.CBC(iv)).decryptor()
    return decryptor.update(data) + decryptor.finalize()


def pad(data: bytes) -> bytes:
    """ISO/IEC 9797-1 padding method 2: always 0x80, then zeros to a full block (7.3.7.4)."""
    padded = data + b"\x80"
    return padded + bytes(-len(padded) % BLOCK)


def unpad(data: bytes) -> bytes:
    """Remove the padding of `pad`; ValueError when there is none."""
    stripped = data.rstrip(b"\x00")
    if not stripped.endswith(b"\x80"):
        raise ValueError("bad padding")
    return stripped[:-1]


def _double(block: bytes) -> bytes:
    """Multiply by x in GF(2^128): the subkey step of CMAC (NIST SP 800-38B)."""
    shifted = (int.from_bytes(block, "big") << 1) & ((1 << 128) - 1)
    if block[0] & 0x80:
        shifted ^= 0x87
    return shifted.to_bytes(BLOCK, "big")


def cmac_subkeys(key: bytes) -> tuple[bytes, bytes]:
    k1 = _double(aes_ecb(key, bytes(BLOCK)))
    return k1, _double(k1)


def cmac(key: bytes, message: bytes, iv: bytes = ZERO_IV) -> bytes:
    """AES-CMAC, all 16 bytes. EV1 secure messaging chains it with a non-zero `iv` (7.3.9.1)."""
    k1, k2 = cmac_subkeys(key)
    if message and len(message) % BLOCK == 0:
        head, last = message[:-BLOCK], xor(message[-BLOCK:], k1)
    else:
        cut = len(message) - len(message) % BLOCK
        tail = message[cut:] + b"\x80"
        head, last = message[:cut], xor(tail + bytes(BLOCK - len(tail)), k2)
    return aes_cbc_encrypt(key, iv, head + last)[-BLOCK:]


def truncate_mac(mac: bytes) -> bytes:
    """MACt of 7.3.7.3: the 8 bytes at the odd positions, S14 || S12 || ... || S0."""
    return mac[1::2]


def crc32(data: bytes) -> bytes:
    """The DESFire CRC32: IEEE 802.3 without the final inversion, least significant byte first."""
    return (zlib.crc32(data) ^ 0xFFFFFFFF).to_bytes(4, "little")


def diversify_aes128(master_key: bytes, diversification_input: bytes) -> bytes:
    """AES-128 key diversification of NXP application note AN10922, section 2.2.

    The input `M` is 1 to 31 bytes. `0x01 || M` is always brought to 32 bytes,
    which is why this is not `cmac(master_key, b"\\x01" + M)`: a plain CMAC
    would pad a short input to 16 bytes.
    """
    if not 1 <= len(diversification_input) <= 31:
        raise ValueError("the diversification input must be 1 to 31 bytes")
    k1, k2 = cmac_subkeys(master_key)
    data = b"\x01" + diversification_input
    if len(data) < 2 * BLOCK:
        data += b"\x80"
        data += bytes(2 * BLOCK - len(data))
        subkey = k2
    else:
        subkey = k1
    data = data[:BLOCK] + xor(data[BLOCK:], subkey)
    return aes_cbc_encrypt(master_key, ZERO_IV, data)[-BLOCK:]


def diversify_emk_master_key(master_key: bytes, uid: bytes) -> bytes:
    """The 3K3DES card master key of one card, from a 24-byte site master key and the UID.

    Three chained blocks, each a 3DES encryption under the site key itself:

        block 1 = E(K, K[0:8]   xor (UID[0:7] || key id))
        block 2 = E(K, K[8:16]  xor block 1)
        block 3 = E(K, K[16:24] xor block 2)

    The key id of a card master key is 0. The lowest bit of each of the first
    8 bytes then carries the key version, most significant bit first, which is
    0 for a card master key as well.
    """
    if len(master_key) != 24:
        raise ValueError("the master key must be 24 bytes")
    if len(uid) < 7:
        raise ValueError("the UID must be at least 7 bytes")
    key_id, key_version = 0, 0
    blocks: list[bytes] = []
    chain = uid[:7] + bytes([key_id])
    for start in (0, 8, 16):
        # One block with a zero IV: plain ECB.
        chain = tdes_cbc_encrypt(master_key, bytes(8), xor(master_key[start : start + 8], chain))
        blocks.append(chain)
    first = bytes((byte & 0xFE) | (key_version >> (7 - i) & 1) for i, byte in enumerate(blocks[0]))
    return first + blocks[1] + blocks[2]
