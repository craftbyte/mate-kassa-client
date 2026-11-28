"""A DESFire EV3 card in software: the card's side of what `till.desfire.card` speaks.

Written from the data sheet, not from the till's code, so that the two check
each other: the card verifies every MAC and every padding it receives and
answers as the data sheet says. `transceive` is what a PC/SC connection gives.
"""

import secrets
from dataclasses import dataclass, field

from till.desfire import crypto

OK, AF = 0x00, 0xAF
INTEGRITY_ERROR, NO_SUCH_KEY, LENGTH_ERROR, PERMISSION_DENIED = 0x1E, 0x40, 0x7E, 0x9D
PARAMETER_ERROR, APPLICATION_NOT_FOUND, AUTHENTICATION_ERROR = 0x9E, 0xA0, 0xAE
BOUNDARY_ERROR, COMMAND_ABORTED, DUPLICATE_ERROR, FILE_NOT_FOUND = 0xBE, 0xCA, 0xDE, 0xF0


class _Status(Exception):
    def __init__(self, status: int) -> None:
        self.status = status


@dataclass
class SimFile:
    access_rights: int
    data: bytearray


@dataclass
class SimApplication:
    key_settings: int
    keys: list[bytes]
    files: dict[int, SimFile] = field(default_factory=dict)


@dataclass
class _Ev2:
    key_no: int
    enc_key: bytes
    mac_key: bytes
    ti: bytes
    counter: int = 0


@dataclass
class _Ev1:
    key_no: int
    key: bytes
    iv: bytes = bytes(16)


class SimCard:
    def __init__(
        self,
        uid: bytes = bytes.fromhex("04112233445566"),
        master_key: bytes = bytes(16),
        master_key_type: str = "2tdea",  # as delivered; "aes" or "3tdea" after a key change
        free_create: bool = True,  # PICCKeySettings bit 2
        generation: str = "ev3",  # "ev1": no AuthenticateEV2First, hardware version 1
    ) -> None:
        self.generation = generation
        self._ev1: _Ev1 | None = None
        self.uid = uid
        self.master_key = master_key
        self.master_key_type = master_key_type
        self.free_create = free_create
        self.applications: dict[bytes, SimApplication] = {}
        self.commands: list[int] = []  # every command code received, in order
        self.fail_after: int | None = None  # the card leaves the field after that many more commands
        self._selected = bytes(3)
        self._ev2: _Ev2 | None = None
        self._legacy_key: int | None = None  # key of an AuthenticateISO session
        self._pending: tuple | None = None  # the state between the frames of a command

    # --- transport ----------------------------------------------------------------

    def transceive(self, apdu: bytes) -> bytes:
        if self.fail_after is not None:
            if self.fail_after == 0:
                self.leave_field()
                raise OSError("card removed")
            self.fail_after -= 1
        if len(apdu) < 5 or apdu[0] != 0x90 or apdu[2:4] != b"\x00\x00" or apdu[-1] != 0x00:
            return b"\x6e\x00"
        command = apdu[1]
        data = apdu[5:-1] if len(apdu) > 5 else b""
        if len(apdu) > 5 and apdu[4] != len(data):
            return bytes([0x91, LENGTH_ERROR])
        self.commands.append(command)
        try:
            status, answer = self._dispatch(command, data)
        except _Status as error:
            status, answer = error.status, b""
            self._ev2 = self._ev1 = self._legacy_key = self._pending = None  # any error ends the authentication
        return answer + bytes([0x91, status])

    def _dispatch(self, command: int, data: bytes) -> tuple[int, bytes]:
        pending, self._pending = self._pending, None
        if command == AF:
            if pending is None:
                raise _Status(COMMAND_ABORTED)
            return pending[0](data, *pending[1:])
        if pending is not None:
            raise _Status(COMMAND_ABORTED)
        handler = {
            0x60: self._get_version, 0x5A: self._select, 0x1A: self._auth_iso, 0xAA: self._auth_aes,
            0x71: self._auth_ev2 if self.generation != "ev1" else None,
            0x45: self._get_key_settings, 0xCA: self._create_application,
            0xCD: self._create_file, 0xC4: self._change_key,
            0xBD: self._read, 0x3D: self._write,
        }.get(command)
        if handler is None:
            raise _Status(0x1C)  # ILLEGAL_COMMAND_CODE
        return handler(command, data)

    def leave_field(self) -> None:
        """Without power the card forgets everything that is not stored."""
        self._selected = bytes(3)
        self._ev2 = self._ev1 = self._legacy_key = self._pending = None

    # --- secure messaging, the card's side ----------------------------------------------

    def _open(self, command: int, data: bytes, header_len: int, full: bool = False) -> tuple[bytes, bytes]:
        """Check and strip the protection of a command; returns (header, plain data).

        Under EV1 secure messaging, encrypted data comes back as decrypted, with
        its CRC32 and padding: `_ev1_data` checks and strips those.
        """
        ev2, ev1 = self._ev2, self._ev1
        if ev1 is not None:
            header, payload = data[:header_len], data[header_len:]
            if full and payload:
                if len(payload) % 16:
                    raise _Status(LENGTH_ERROR)
                plain = crypto.aes_cbc_decrypt(ev1.key, ev1.iv, payload)
                ev1.iv = payload[-16:]
                return header, plain
            ev1.iv = crypto.cmac(ev1.key, bytes([command]) + data, ev1.iv)
            return header, payload
        if ev2 is None:
            return data[:header_len], data[header_len:]
        if len(data) < header_len + 8:
            raise _Status(LENGTH_ERROR)
        body, mac = data[:-8], data[-8:]
        counter = ev2.counter.to_bytes(2, "little")
        expected = crypto.truncate_mac(crypto.cmac(ev2.mac_key, bytes([command]) + counter + ev2.ti + body))
        if mac != expected:
            raise _Status(INTEGRITY_ERROR)
        header, payload = body[:header_len], body[header_len:]
        if full and payload:
            iv = crypto.aes_ecb(ev2.enc_key, b"\xa5\x5a" + ev2.ti + counter + bytes(8))
            if len(payload) % 16:
                raise _Status(LENGTH_ERROR)
            try:
                payload = crypto.unpad(crypto.aes_cbc_decrypt(ev2.enc_key, iv, payload))
            except ValueError:
                raise _Status(INTEGRITY_ERROR) from None
        ev2.counter += 1
        return header, payload

    def _close(self, answer: bytes = b"", full: bool = False) -> tuple[int, bytes]:
        """Protect an answer with the counter that `_open` already raised."""
        ev2, ev1 = self._ev2, self._ev1
        if ev1 is not None:
            if full and answer:
                plain = answer + crypto.crc32(answer + bytes([OK]))
                encrypted = crypto.aes_cbc_encrypt(ev1.key, ev1.iv, plain + bytes(-len(plain) % 16))
                ev1.iv = encrypted[-16:]
                return OK, encrypted
            mac = crypto.cmac(ev1.key, answer + bytes([OK]), ev1.iv)
            ev1.iv = mac
            return OK, answer + mac[:8]
        if ev2 is None:
            return OK, answer
        counter = ev2.counter.to_bytes(2, "little")
        if full and answer:
            iv = crypto.aes_ecb(ev2.enc_key, b"\x5a\xa5" + ev2.ti + counter + bytes(8))
            answer = crypto.aes_cbc_encrypt(ev2.enc_key, iv, crypto.pad(answer))
        mac = crypto.truncate_mac(crypto.cmac(ev2.mac_key, bytes([OK]) + counter + ev2.ti + answer))
        return OK, answer + mac

    def _ev1_data(self, command: int, header: bytes, plain: bytes, length: int) -> bytes:
        """The data of an EV1 full-mode command, after its CRC32 and zero padding were checked."""
        data, rest = plain[:length], plain[length:]
        if len(rest) < 4 or rest[:4] != crypto.crc32(bytes([command]) + header + data) or any(rest[4:]):
            raise _Status(INTEGRITY_ERROR)
        return data

    def _application(self) -> SimApplication:
        if self._selected == bytes(3):
            raise _Status(PERMISSION_DENIED)
        return self.applications[self._selected]

    def _authenticated_key(self) -> int | None:
        if self._ev1 is not None:
            return self._ev1.key_no
        return self._ev2.key_no if self._ev2 else self._legacy_key

    # --- commands ---------------------------------------------------------------------

    def _get_version(self, command: int, data: bytes) -> tuple[int, bytes]:
        if self._ev2 is not None or self._ev1 is not None:
            raise _Status(INTEGRITY_ERROR)  # would need a MAC; the till asks before authenticating
        major = (0x01, 0x01) if self.generation == "ev1" else (0x33, 0x03)
        hardware = bytes([0x04, 0x01, 0x01, major[0], 0x00, 0x1A, 0x05])
        software = bytes([0x04, 0x01, 0x01, major[1], 0x00, 0x1A, 0x05])
        production = self.uid + bytes.fromhex("AABBCCDDEE") + bytes([0x30, 0x24])
        self._pending = (lambda _d: self._version_frame(software, production),)
        return AF, hardware

    def _version_frame(self, software: bytes, production: bytes) -> tuple[int, bytes]:
        self._pending = (lambda _d: (OK, production),)
        return AF, software

    def _select(self, command: int, data: bytes) -> tuple[int, bytes]:
        if len(data) != 3:
            raise _Status(LENGTH_ERROR)
        if data != bytes(3) and data not in self.applications:
            raise _Status(APPLICATION_NOT_FOUND)
        self._selected = data
        self._ev2 = self._ev1 = self._legacy_key = None
        return OK, b""

    def _key(self, key_no: int) -> tuple[bytes, str]:
        if self._selected == bytes(3):
            if key_no != 0:
                raise _Status(NO_SUCH_KEY)
            return self.master_key, self.master_key_type
        keys = self.applications[self._selected].keys
        if key_no >= len(keys):
            raise _Status(NO_SUCH_KEY)
        return keys[key_no], "aes"

    def _auth_ev2(self, command: int, data: bytes) -> tuple[int, bytes]:
        self._ev2 = self._ev1 = self._legacy_key = None
        if len(data) < 2 or len(data) != 2 + data[1]:
            raise _Status(LENGTH_ERROR)
        key, key_type = self._key(data[0])
        if key_type != "aes":
            raise _Status(AUTHENTICATION_ERROR)
        rnd_b = secrets.token_bytes(16)
        self._pending = (self._auth_ev2_part2, data[0], key, rnd_b)
        return AF, crypto.aes_cbc_encrypt(key, crypto.ZERO_IV, rnd_b)

    def _auth_ev2_part2(self, data: bytes, key_no: int, key: bytes, rnd_b: bytes) -> tuple[int, bytes]:
        if len(data) != 32:
            raise _Status(LENGTH_ERROR)
        plain = crypto.aes_cbc_decrypt(key, crypto.ZERO_IV, data)
        rnd_a = plain[:16]
        if plain[16:] != rnd_b[1:] + rnd_b[:1]:
            raise _Status(AUTHENTICATION_ERROR)
        ti = secrets.token_bytes(4)
        # 7.3.7.7, with the indices of the data sheet: X[15] is the first byte of X.
        a = lambda hi, lo: rnd_a[15 - hi : 16 - lo]  # noqa: E731
        b = lambda hi, lo: rnd_b[15 - hi : 16 - lo]  # noqa: E731
        tail = a(15, 14) + crypto.xor(a(13, 8), b(15, 10)) + b(9, 0) + a(7, 0)
        self._ev2 = _Ev2(
            key_no=key_no,
            enc_key=crypto.cmac(key, bytes.fromhex("A55A00010080") + tail),
            mac_key=crypto.cmac(key, bytes.fromhex("5AA500010080") + tail),
            ti=ti,
        )
        answer = ti + rnd_a[1:] + rnd_a[:1] + bytes(12)
        return OK, crypto.aes_cbc_encrypt(key, crypto.ZERO_IV, answer)

    def _auth_aes(self, command: int, data: bytes) -> tuple[int, bytes]:
        self._ev2 = self._ev1 = self._legacy_key = None
        if len(data) != 1:
            raise _Status(LENGTH_ERROR)
        key, key_type = self._key(data[0])
        if key_type != "aes":
            raise _Status(AUTHENTICATION_ERROR)
        rnd_b = secrets.token_bytes(16)
        encrypted = crypto.aes_cbc_encrypt(key, crypto.ZERO_IV, rnd_b)
        self._pending = (self._auth_aes_part2, data[0], key, rnd_b, encrypted)
        return AF, encrypted

    def _auth_aes_part2(self, data: bytes, key_no: int, key: bytes, rnd_b: bytes, iv: bytes) -> tuple[int, bytes]:
        if len(data) != 32:
            raise _Status(LENGTH_ERROR)
        plain = crypto.aes_cbc_decrypt(key, iv, data)
        rnd_a = plain[:16]
        if plain[16:] != rnd_b[1:] + rnd_b[:1]:
            raise _Status(AUTHENTICATION_ERROR)
        # 7.3.9.5, with X[15] the first byte of X: A[15..12] || B[15..12] || A[3..0] || B[3..0].
        session_key = rnd_a[0:4] + rnd_b[0:4] + rnd_a[12:16] + rnd_b[12:16]
        self._ev1 = _Ev1(key_no, session_key)
        return OK, crypto.aes_cbc_encrypt(key, data[-16:], rnd_a[1:] + rnd_a[:1])

    def _auth_iso(self, command: int, data: bytes) -> tuple[int, bytes]:
        self._ev2 = self._ev1 = self._legacy_key = None
        if len(data) != 1:
            raise _Status(LENGTH_ERROR)
        key, key_type = self._key(data[0])
        if key_type not in ("2tdea", "3tdea"):
            raise _Status(AUTHENTICATION_ERROR)
        rnd_b = secrets.token_bytes(16 if key_type == "3tdea" else 8)
        encrypted = crypto.tdes_cbc_encrypt(key, bytes(8), rnd_b)
        self._pending = (self._auth_iso_part2, data[0], key, rnd_b, encrypted[-8:])
        return AF, encrypted

    def _auth_iso_part2(self, data: bytes, key_no: int, key: bytes, rnd_b: bytes, iv: bytes) -> tuple[int, bytes]:
        size = len(rnd_b)
        if len(data) != 2 * size:
            raise _Status(LENGTH_ERROR)
        plain = crypto.tdes_cbc_decrypt(key, iv, data)
        rnd_a = plain[:size]
        if plain[size:] != rnd_b[1:] + rnd_b[:1]:
            raise _Status(AUTHENTICATION_ERROR)
        self._legacy_key = key_no
        return OK, crypto.tdes_cbc_encrypt(key, data[-8:], rnd_a[1:] + rnd_a[:1])

    def _get_key_settings(self, command: int, data: bytes) -> tuple[int, bytes]:
        if self._selected != bytes(3):
            app = self.applications[self._selected]
            return self._close(bytes([app.key_settings, 0x80 | len(app.keys)]))
        # PICCKeySettings: bit 2 set means CreateApplication needs no authentication.
        settings = 0x0F if self.free_create else 0x0B
        return self._close(bytes([settings, 0x01]))

    def _create_application(self, command: int, data: bytes) -> tuple[int, bytes]:
        header, _ = self._open(command, data, 5)
        if self._selected != bytes(3):
            raise _Status(PERMISSION_DENIED)
        if not self.free_create and self._authenticated_key() != 0:
            raise _Status(AUTHENTICATION_ERROR)
        aid, key_settings, key_settings2 = header[:3], header[3], header[4]
        if aid == bytes(3) or key_settings2 & 0xC0 != 0x80 or not 1 <= key_settings2 & 0x0F <= 14:
            raise _Status(PARAMETER_ERROR)
        if aid in self.applications:
            raise _Status(DUPLICATE_ERROR)
        self.applications[aid] = SimApplication(key_settings, [bytes(16)] * (key_settings2 & 0x0F))
        if self._legacy_key is not None:
            return OK, secrets.token_bytes(8)  # stands for the EV1 MAC, which the till does not check
        return self._close()

    def _create_file(self, command: int, data: bytes) -> tuple[int, bytes]:
        header, _ = self._open(command, data, 7)
        application = self._application()
        if not application.key_settings & 0x04 and self._authenticated_key() != 0:
            raise _Status(AUTHENTICATION_ERROR)
        file_no, option = header[0], header[1]
        rights, size = int.from_bytes(header[2:4], "little"), int.from_bytes(header[4:7], "little")
        if file_no > 31 or option != 0x03 or size == 0:
            raise _Status(PARAMETER_ERROR)
        for shift in (12, 8, 4, 0):
            if (rights >> shift) & 0xF < 0xE and (rights >> shift) & 0xF >= len(application.keys):
                raise _Status(PARAMETER_ERROR)
        if file_no in application.files:
            raise _Status(DUPLICATE_ERROR)
        application.files[file_no] = SimFile(rights, bytearray(size))
        return self._close()

    def _change_key(self, command: int, data: bytes) -> tuple[int, bytes]:
        application = self._application()
        authenticated = self._ev2.key_no if self._ev2 else self._ev1.key_no if self._ev1 else None
        if authenticated is None:
            raise _Status(AUTHENTICATION_ERROR)
        ev1 = self._ev1 is not None
        header, plain = self._open(command, data, 1, full=True)
        key_no = header[0]
        if key_no >= len(application.keys):
            raise _Status(NO_SUCH_KEY)
        change_key = application.key_settings >> 4
        if key_no == 0:
            if not application.key_settings & 0x01:
                raise _Status(PERMISSION_DENIED)
            needed = 0
        elif change_key == 0xF:
            raise _Status(PERMISSION_DENIED)
        else:
            needed = key_no if change_key == 0xE else change_key
        if authenticated != needed:
            raise _Status(AUTHENTICATION_ERROR)
        same = key_no == authenticated
        if ev1:  # 7.5.6.1, EV1: a CRC32 over the command, then one over the new key
            if len(plain) != 32 or (same and any(plain[21:])):
                raise _Status(INTEGRITY_ERROR)
            body = self._ev1_data(command, header, plain[:21], 17)
            crc_new_key = None if same else plain[21:25]
            if not same and any(plain[25:]):
                raise _Status(INTEGRITY_ERROR)
        else:
            if len(plain) != (17 if same else 21):
                raise _Status(LENGTH_ERROR)
            body, crc_new_key = plain[:17], None if same else plain[17:]
        if same:
            application.keys[key_no] = body[:16]
            self._ev2 = self._ev1 = None
            return OK, b""
        new_key = crypto.xor(body[:16], application.keys[key_no])
        if crc_new_key != crypto.crc32(new_key):
            raise _Status(INTEGRITY_ERROR)
        application.keys[key_no] = new_key
        return self._close()

    def _file(self, file_no: int, shifts: tuple[int, ...]) -> SimFile:
        application = self._application()
        if file_no not in application.files:
            raise _Status(FILE_NOT_FOUND)
        file = application.files[file_no]
        rights = [(file.access_rights >> shift) & 0xF for shift in shifts]
        if all(right == 0xF for right in rights):
            raise _Status(PERMISSION_DENIED)
        if 0xE not in rights and self._authenticated_key() not in rights:
            raise _Status(AUTHENTICATION_ERROR)
        return file

    def _read(self, command: int, data: bytes) -> tuple[int, bytes]:
        header, _ = self._open(command, data, 7)
        file = self._file(header[0], (12, 4))
        offset, length = int.from_bytes(header[1:4], "little"), int.from_bytes(header[4:7], "little")
        if offset + length > len(file.data):
            raise _Status(BOUNDARY_ERROR)
        return self._close(bytes(file.data[offset : offset + (length or len(file.data))]), full=True)

    def _write(self, command: int, data: bytes) -> tuple[int, bytes]:
        ev1 = self._ev1 is not None
        header, payload = self._open(command, data, 7, full=True)
        file = self._file(header[0], (8, 4))
        offset, length = int.from_bytes(header[1:4], "little"), int.from_bytes(header[4:7], "little")
        if ev1:
            payload = self._ev1_data(command, header, payload, length)
        if length != len(payload):
            raise _Status(LENGTH_ERROR)
        if offset + length > len(file.data):
            raise _Status(BOUNDARY_ERROR)
        file.data[offset : offset + length] = payload
        return self._close()
