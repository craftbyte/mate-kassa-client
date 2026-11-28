"""The DESFire EV3 commands the till needs, with EV2 secure messaging.

Native commands go out in the ISO/IEC 7816-4 wrapping (data sheet 7.10.2):
`90 Cmd 00 00 Lc Data 00`, answered by `Data 91 Status`. That passes through
any PC/SC reader. Section and table numbers are those of the data sheet.

Nothing in here logs: every byte is either key material or card content.
"""

import secrets
from collections.abc import Callable
from dataclasses import dataclass

from till.desfire import crypto

# Sends one APDU to the card and returns its answer. Raises OSError when the
# card or the reader has gone.
Transceive = Callable[[bytes], bytes]

OPERATION_OK = 0x00
ADDITIONAL_FRAME = 0xAF
AUTHENTICATION_ERROR = 0xAE
APPLICATION_NOT_FOUND = 0xA0
DUPLICATE_ERROR = 0xDE
COMMAND_ABORTED = 0xCA

PICC_AID = bytes(3)
KEY_VERSION = 0x00

PLAIN, MAC, FULL = "plain", "mac", "full"
FILE_OPTION_FULL = 0x03  # CommMode.Full, no additional access rights (table 189)


class DesfireError(Exception):
    """The card did not do what was asked. `status` is its status byte, when it sent one."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class NotDesfire(DesfireError):
    """The card does not speak the DESFire command set at all."""


@dataclass(frozen=True)
class _Session:
    """What an AuthenticateEV2First leaves behind (7.3.7)."""

    key_no: int
    enc_key: bytes
    mac_key: bytes
    ti: bytes


class Desfire:
    """One card on the reader. Not thread safe; lives as long as the connection."""

    def __init__(self, transceive: Transceive, random_bytes: Callable[[int], bytes] = secrets.token_bytes) -> None:
        self._transceive = transceive
        self._random = random_bytes
        self._session: _Session | None = None
        self._counter = 0  # CmdCtr of 7.3.7.2

    # --- transport ------------------------------------------------------------------

    def _exchange(self, command: int, data: bytes = b"") -> tuple[int, bytes]:
        apdu = bytes([0x90, command, 0x00, 0x00])
        if data:
            apdu += bytes([len(data)]) + data
        answer = self._transceive(apdu + b"\x00")
        if len(answer) < 2 or answer[-2] != 0x91:
            raise NotDesfire("not a DESFire answer")
        return answer[-1], answer[:-2]

    def _send(self, command: int, header: bytes = b"", data: bytes = b"", mode: str = PLAIN) -> bytes:
        """One command in the given communication mode; returns the plain response data.

        Without an active authentication every mode is plain. Any failure ends
        the authentication, on the card as well as here.
        """
        session = self._session
        if session is None or mode == PLAIN:
            status, answer = self._exchange(command, header + data)
            if session is not None:
                self._counter += 1  # counted on both sides even when nothing is protected
            self._check(status)
            return answer

        counter = self._counter.to_bytes(2, "little")
        if mode == FULL and data:
            iv = crypto.aes_ecb(session.enc_key, b"\xa5\x5a" + session.ti + counter + bytes(8))
            data = crypto.aes_cbc_encrypt(session.enc_key, iv, crypto.pad(data))
        mac = crypto.cmac(session.mac_key, bytes([command]) + counter + session.ti + header + data)
        status, answer = self._exchange(command, header + data + crypto.truncate_mac(mac))
        self._counter += 1
        self._check(status)

        counter = self._counter.to_bytes(2, "little")
        if len(answer) < 8:
            self._session = None
            raise DesfireError("the card's answer carries no MAC")
        body, received = answer[:-8], answer[-8:]
        expected = crypto.cmac(session.mac_key, bytes([OPERATION_OK]) + counter + session.ti + body)
        if not secrets.compare_digest(received, crypto.truncate_mac(expected)):
            self._session = None
            raise DesfireError("the card's answer has a wrong MAC")
        if mode == FULL and body:
            iv = crypto.aes_ecb(session.enc_key, b"\x5a\xa5" + session.ti + counter + bytes(8))
            try:
                body = crypto.unpad(crypto.aes_cbc_decrypt(session.enc_key, iv, body))
            except ValueError:
                self._session = None
                raise DesfireError("the card's answer does not decrypt") from None
        return body

    def _check(self, status: int) -> None:
        if status != OPERATION_OK:
            self._session = None
            raise DesfireError(f"the card answered with status 0x{status:02X}", status)

    # --- card level -----------------------------------------------------------------

    def get_version_uid(self) -> bytes:
        """The UID from GetVersion (8.3.4). Must run before any authentication.

        A card set up for random IDs answers with zeros here.
        """
        status, _ = self._exchange(0x60)
        if status != ADDITIONAL_FRAME:
            raise DesfireError("GetVersion failed", status)
        status, _ = self._exchange(ADDITIONAL_FRAME)
        if status != ADDITIONAL_FRAME:
            raise DesfireError("GetVersion failed", status)
        status, production = self._exchange(ADDITIONAL_FRAME)
        if status != OPERATION_OK or len(production) < 14:
            raise DesfireError("GetVersion failed", status)
        if len(production) > 14 and production[0] == 0x00:  # UIDFormat, UIDLength, UID
            return production[2 : 2 + production[1]]
        return production[:7]

    def select_application(self, aid: bytes) -> bool:
        """Select an application, or the card level with `PICC_AID`. False: no such application."""
        self._session = None  # selecting always ends the authentication (7.3.3)
        status, _ = self._exchange(0x5A, aid)
        if status == APPLICATION_NOT_FOUND:
            return False
        self._check(status)
        return True

    def start(self) -> None:
        """Bring the card to a known state: card level selected, nothing authenticated.

        A card that stayed in the field may still be inside a command of an
        earlier connection. It then refuses once and is ready after that.
        """
        try:
            self.select_application(PICC_AID)
        except DesfireError as error:
            if error.status != COMMAND_ABORTED:
                raise
            self.select_application(PICC_AID)

    # --- authentication ---------------------------------------------------------------

    def authenticate_ev2_first(self, key_no: int, key: bytes) -> bool:
        """AuthenticateEV2First with an AES key (7.3.7.5). False: the card refused the key."""
        return self._authenticate_ev2(key_no, key) == "ok"

    def _authenticate_ev2(self, key_no: int, key: bytes) -> str:
        """`ok`, `wrong_key`, or `not_aes` when the key on the card is not an AES key."""
        self._session = None
        status, answer = self._exchange(0x71, bytes([key_no, 0x00]))  # LenCap 0: no PCDcap2
        if status == AUTHENTICATION_ERROR:
            return "not_aes"
        if status != ADDITIONAL_FRAME or len(answer) != 16:
            raise DesfireError("AuthenticateEV2First failed", status)
        rnd_b = crypto.aes_cbc_decrypt(key, crypto.ZERO_IV, answer)
        rnd_a = self._random(16)
        reply = crypto.aes_cbc_encrypt(key, crypto.ZERO_IV, rnd_a + crypto.rotate_left(rnd_b))
        status, answer = self._exchange(ADDITIONAL_FRAME, reply)
        if status == AUTHENTICATION_ERROR:
            return "wrong_key"
        if status != OPERATION_OK or len(answer) != 32:
            raise DesfireError("AuthenticateEV2First failed", status)
        plain = crypto.aes_cbc_decrypt(key, crypto.ZERO_IV, answer)
        ti, rnd_a_back = plain[:4], plain[4:20]
        if not secrets.compare_digest(rnd_a_back, crypto.rotate_left(rnd_a)):
            raise DesfireError("the card did not prove that it knows the key")
        # Session vectors of 7.3.7.7; byte 15 of a random number is its first byte.
        context = rnd_a[:2] + crypto.xor(rnd_a[2:8], rnd_b[:6]) + rnd_b[6:] + rnd_a[8:]
        self._session = _Session(
            key_no=key_no,
            enc_key=crypto.cmac(key, b"\xa5\x5a\x00\x01\x00\x80" + context),
            mac_key=crypto.cmac(key, b"\x5a\xa5\x00\x01\x00\x80" + context),
            ti=ti,
        )
        self._counter = 0
        return "ok"

    def authenticate_iso(self, key_no: int, key: bytes) -> bool:
        """AuthenticateISO with a 2TDEA (16 bytes) or 3TDEA (24 bytes) key (7.3.9.3).

        False: the card refused the key, or its key is of another type. Only
        proves the key. The session it opens (EV1 secure messaging) sends
        commands as they are and adds a MAC to answers, which is not checked here.
        """
        self._session = None
        size = 16 if len(key) == 24 else 8  # of the random numbers; the cipher block is 8
        status, answer = self._exchange(0x1A, bytes([key_no]))
        if status == AUTHENTICATION_ERROR:
            return False  # an AES key
        if status != ADDITIONAL_FRAME or len(answer) not in (8, 16):
            raise DesfireError("AuthenticateISO failed", status)
        if len(answer) != size:
            return False  # the other of 2TDEA and 3TDEA; the next command ends this attempt
        rnd_b = crypto.tdes_cbc_decrypt(key, bytes(8), answer)
        rnd_a = self._random(size)
        reply = crypto.tdes_cbc_encrypt(key, answer[-8:], rnd_a + crypto.rotate_left(rnd_b))
        status, answer = self._exchange(ADDITIONAL_FRAME, reply)
        if status == AUTHENTICATION_ERROR:
            return False
        if status != OPERATION_OK or len(answer) != size:
            raise DesfireError("AuthenticateISO failed", status)
        rnd_a_back = crypto.tdes_cbc_decrypt(key, reply[-8:], answer)
        if not secrets.compare_digest(rnd_a_back, crypto.rotate_left(rnd_a)):
            raise DesfireError("the card did not prove that it knows the key")
        return True

    def authenticate_card_master_key(self, key: bytes) -> bool:
        """Authenticate at card level with key 0.

        24 bytes are a 3TDEA (3K3DES) key. 16 bytes are tried as an AES key and,
        when the card's key is not AES, as a 2TDEA key.
        """
        if len(key) == 24:
            return self.authenticate_iso(0, key)
        outcome = self._authenticate_ev2(0, key)
        if outcome == "not_aes":
            return self.authenticate_iso(0, key)
        return outcome == "ok"

    # --- setting a card up --------------------------------------------------------------

    def create_application(self, aid: bytes, key_settings: int, aes_keys: int) -> None:
        """CreateApplication with AES keys (8.5.1). Needs the card level selected."""
        header = aid + bytes([key_settings, 0x80 | aes_keys])
        if self._session is not None:
            self._send(0xCA, header, mode=MAC)
            return
        # Not authenticated, or after AuthenticateISO: sent as it is; an EV1 MAC may follow.
        status, _ = self._exchange(0xCA, header)
        self._check(status)

    def create_std_data_file(self, file_no: int, access_rights: int, size: int) -> bool:
        """CreateStdDataFile in CommMode.Full (8.6.1). False: the file is already there."""
        header = bytes([file_no, FILE_OPTION_FULL]) + access_rights.to_bytes(2, "little") + size.to_bytes(3, "little")
        try:
            self._send(0xCD, header, mode=MAC)
        except DesfireError as error:
            if error.status == DUPLICATE_ERROR:
                return False
            raise
        return True

    def change_key(self, key_no: int, old_key: bytes, new_key: bytes) -> None:
        """ChangeKey under EV2 secure messaging (7.5.6.1).

        Changing the key of the active authentication ends that authentication.
        """
        session = self._session
        if session is None:
            raise DesfireError("ChangeKey needs an authentication")
        if key_no == session.key_no:
            plain = new_key + bytes([KEY_VERSION])
        else:
            plain = crypto.xor(new_key, old_key) + bytes([KEY_VERSION]) + crypto.crc32(new_key)
        counter = self._counter.to_bytes(2, "little")
        iv = crypto.aes_ecb(session.enc_key, b"\xa5\x5a" + session.ti + counter + bytes(8))
        cryptogram = crypto.aes_cbc_encrypt(session.enc_key, iv, crypto.pad(plain))
        header = bytes([key_no])
        mac = crypto.cmac(session.mac_key, bytes([0xC4]) + counter + session.ti + header + cryptogram)
        status, answer = self._exchange(0xC4, header + cryptogram + crypto.truncate_mac(mac))
        self._counter += 1
        self._check(status)
        if key_no == session.key_no:
            self._session = None  # the answer is plain and the card is no longer authenticated
            return
        expected = crypto.cmac(
            session.mac_key, bytes([OPERATION_OK]) + self._counter.to_bytes(2, "little") + session.ti
        )
        if not secrets.compare_digest(answer, crypto.truncate_mac(expected)):
            self._session = None
            raise DesfireError("the card's answer has a wrong MAC")

    # --- data ---------------------------------------------------------------------------

    def read_data(self, file_no: int, length: int) -> bytes:
        """ReadData from the start of a file in CommMode.Full (8.7.1)."""
        if self._session is None:
            raise DesfireError("ReadData needs an authentication")
        header = bytes([file_no]) + bytes(3) + length.to_bytes(3, "little")
        data = self._send(0xBD, header, mode=FULL)
        if len(data) != length:
            raise DesfireError("the card sent a different number of bytes")
        return data

    def write_data(self, file_no: int, data: bytes) -> None:
        """WriteData at the start of a file in CommMode.Full (8.7.2)."""
        if self._session is None:
            raise DesfireError("WriteData needs an authentication")
        header = bytes([file_no]) + bytes(3) + len(data).to_bytes(3, "little")
        self._send(0x3D, header, data, mode=FULL)
