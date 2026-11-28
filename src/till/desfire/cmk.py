"""Where the card master key (CMK) of a card comes from.

A provider gets the card's UID and answers with the key that card's master key
should be, with a list or tuple of keys to try in that order (an old and a new
site key, say), or with None when it does not know the card. Writing a card
tries the configured providers one after another until the card accepts a key.

`[desfire] cmk_providers` in the config lists them by name:

    zeros    the key of a card as delivered
    emk      a 3K3DES key diversified from each of `[desfire] emk_master_keys`
             by the UID (`crypto.diversify_emk_master_key`), one per master key
    aes      each of `[desfire] aes_cmks` as it is: a static AES-128 master key,
             the same on every card, not diversified
    package.module:function    one of your own

The length of the answer says what kind of key it is:

    16 bytes   an AES-128 key; on a card whose master key is not AES, the same
               bytes are tried as a 2TDEA key (a card as delivered has one)
    24 bytes   a 3TDEA key (3K3DES)
"""

import importlib
from collections.abc import Callable, Sequence

from till.desfire import crypto

CmkProvider = Callable[[bytes], bytes | Sequence[bytes] | None]

KEY_BYTES = 16
KEY_LENGTHS = (16, 24)  # AES-128 or 2TDEA; 3TDEA


def zeros(uid: bytes) -> bytes:
    """The master key of a card as delivered: all zero."""
    return bytes(KEY_BYTES)


PROVIDERS: dict[str, CmkProvider] = {"zeros": zeros}


def emk(master_keys: Sequence[bytes]) -> CmkProvider:
    """A provider that answers with the diversified key of every site master key, in order."""
    master_keys = [bytes(key) for key in master_keys]
    if not master_keys or any(len(key) != 24 for key in master_keys):
        raise ValueError("the emk CMK provider needs emk_master_keys: keys of 48 hex digits")

    def provider(uid: bytes) -> list[bytes]:
        return [crypto.diversify_emk_master_key(key, uid) for key in master_keys]

    return provider


def aes(cmks: Sequence[bytes]) -> CmkProvider:
    """A provider that answers with each static AES-128 master key, in order, unchanged."""
    cmks = [bytes(key) for key in cmks]
    if not cmks or any(len(key) != 16 for key in cmks):
        raise ValueError("the aes CMK provider needs aes_cmks: keys of 32 hex digits")

    def provider(uid: bytes) -> list[bytes]:
        return list(cmks)

    return provider


_PARAMETRISED = {"emk", "aes"}


def load_providers(
    names: Sequence[str],
    emk_master_keys: Sequence[bytes] = (),
    aes_cmks: Sequence[bytes] = (),
) -> list[CmkProvider]:
    """The providers for the configured names, in that order. ValueError for a bad name."""
    built = {"emk": lambda: emk(emk_master_keys), "aes": lambda: aes(aes_cmks)}
    return [built[name]() if name in _PARAMETRISED else _load(name) for name in names]


def _load(name: str) -> CmkProvider:
    if name in PROVIDERS:
        return PROVIDERS[name]
    module_name, colon, function_name = name.partition(":")
    if not colon:
        raise ValueError(
            f"unknown CMK provider {name}: not one of {', '.join([*PROVIDERS, *_PARAMETRISED])}"
        )
    try:
        provider = getattr(importlib.import_module(module_name), function_name)
    except (ImportError, AttributeError) as error:
        raise ValueError(f"cannot load CMK provider {name}: {error}") from None
    if not callable(provider):
        raise ValueError(f"CMK provider {name} is not a function")
    return provider


def candidate_keys(providers: Sequence[CmkProvider], uid: bytes) -> list[bytes]:
    """The keys to try for one card, in order, each once."""
    keys: list[bytes] = []
    for provider in providers:
        answer = provider(uid)
        if answer is None:
            continue
        for key in [answer] if isinstance(answer, bytes | bytearray) else answer:
            if not isinstance(key, bytes | bytearray) or len(key) not in KEY_LENGTHS:
                raise ValueError(
                    "a CMK provider must answer with a key of 16 or 24 bytes, a list of such keys, or None"
                )
            if bytes(key) not in keys:
                keys.append(bytes(key))
    return keys
