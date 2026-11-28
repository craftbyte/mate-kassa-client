"""Acceptance 15, 17, 18 and 21 on a real till process.

The test plays the UI over the local API and then searches what the process
left behind, as bytes: the database files (WAL included), everything it wrote
to stdout and stderr, every HTTP answer and every WebSocket message.
"""

import base64
import hashlib
import hmac
import threading
import time

from .conftest import FAST_PIN, TillProcess, wait_for

PEPPER = bytes(range(200, 232))
PINS = ["91827364", "64554601", "77711122"]  # set, changed to, tried wrongly
CARD_NAME = "zofka.kartica"  # an account that is only ever named by its card
CARD_UNKNOWN = ["04A1B2C3D4E5F680", "mallory.on.a.card"]  # a UID-like string, an unknown name


def pin_hash(till: TillProcess, account_id: str) -> str | None:
    with till.db.read() as conn:
        row = conn.execute("SELECT pin_hash FROM accounts WHERE account_id = ?", (account_id,))
        return row.fetchone()[0]


def secret_forms(account_id: str, hashes: list[str]) -> set[bytes]:
    """Every shape in which a PIN, the pepper or a hash could have leaked."""
    forms = {pin.encode() for pin in PINS}
    forms |= {PEPPER, PEPPER.hex().encode(), base64.b64encode(PEPPER), repr(PEPPER).encode()}
    forms |= {PEPPER.decode("latin-1").encode("utf-8")}
    for pin in PINS:
        mac = hmac.new(PEPPER, f"{account_id}:{pin}".encode(), hashlib.sha256)
        forms |= {mac.hexdigest().encode(), mac.digest()}
    for phc in hashes:
        forms |= {phc.encode(), *(part.encode() for part in phc.split("$")[4:])}  # salt, digest
    return forms


def play_the_ui(till: TillProcess, call, outputs: list[bytes]) -> tuple[str, list[str]]:
    """Everything that handles a PIN or a card; returns the account and its three hashes."""
    created = call("POST", "/api/accounts", {"name": CARD_NAME, "pin": PINS[0]}).json()
    account_id = created["account"]["account_id"]
    auth = {"Authorization": f"Bearer {created['token']}"}
    pin_url = f"/api/accounts/{account_id}/pin"
    hashes = [pin_hash(till, account_id)]
    assert hashes[0].startswith("$argon2id$") and hashes[0].encode() in till.disk_bytes()

    # 17: change the PIN, and the old hash is gone from the files of a running till.
    assert call("POST", "/api/auth", {"account_id": account_id, "pin": PINS[2]}).status_code == 401
    wrong = call("POST", pin_url, {"pin": PINS[1], "current_pin": PINS[2]}, auth)
    assert wrong.status_code == 401
    assert call("POST", pin_url, {"pin": PINS[1], "current_pin": PINS[0]}, auth).status_code == 200
    hashes.append(pin_hash(till, account_id))
    on_disk = till.disk_bytes()
    assert hashes[1] != hashes[0] and hashes[1].encode() in on_disk
    for part in (hashes[0], *hashes[0].split("$")[4:]):
        assert part.encode() not in on_disk, "the old PIN hash is still in the database files"
    assert call("POST", "/api/auth", {"account_id": account_id, "pin": PINS[0]}).status_code == 401

    assert call("POST", pin_url, {"pin": None, "current_pin": PINS[1]}, auth).status_code == 200
    assert pin_hash(till, account_id) is None
    assert hashes[1].rsplit("$", 1)[1].encode() not in till.disk_bytes()
    assert call("POST", pin_url, {"pin": PINS[0]}, auth).status_code == 200
    hashes.append(pin_hash(till, account_id))

    # 18: everything else that handles a PIN, malformed requests included.
    token = call("POST", "/api/auth", {"account_id": account_id, "pin": PINS[0]}).json()["token"]
    auth = {"Authorization": f"Bearer {token}"}
    assert call("GET", f"/api/accounts/{account_id}", auth=auth).status_code == 200
    topup = {"account_id": account_id, "method": "bank", "amount_cents": 2000}
    assert call("POST", "/api/topups", topup, auth).json()["qr"]["upn_svg"]
    call("POST", "/api/auth", {"account_id": account_id, "pin": PINS[2] + "x"})
    call("POST", "/api/auth", {"account_id": 5, "pin": [PINS[2]]})
    call("POST", "/api/accounts", {"name": "a", "pin": PINS[2]})
    call("POST", pin_url, {"pin": PINS[2] + "99999999", "current_pin": PINS[0]}, auth)
    for _ in range(6):  # into the lockout
        call("POST", "/api/auth", {"account_id": account_id, "pin": PINS[2]})
    assert call("POST", "/api/auth", {"account_id": account_id, "pin": PINS[0]}).status_code == 423

    # 21: card reads, known and unknown, write nothing and are not logged.
    events_before = len(till.events())
    till.scan(CARD_NAME, "card")
    for text in CARD_UNKNOWN:
        till.scan(text, "card")
    # "No account named NAME" offers New account, which first asks whether the name is free.
    assert call("GET", f"/api/accounts?q={CARD_UNKNOWN[1]}").json() == {"accounts": []}
    assert call("GET", f"/api/accounts?q={CARD_NAME}").json()["accounts"][0]["has_pin"] is True
    till.scan(CARD_NAME.upper(), "scanner")  # a printed username code
    call("GET", "/api/status")
    call("GET", "/api/config")
    call("POST", "/api/sync")
    wait_for(lambda: till.status()["last_error"], what="for a sync attempt to fail and be logged")
    till.scan("the-last-scan", "scanner")
    wait_for(lambda: any(b"the-last-scan" in message for message in outputs))
    assert len(till.events()) == events_before
    return account_id, hashes


def test_17_18_21_no_secret_and_no_card_data_is_left_anywhere(seeded_till):
    till = seeded_till(pepper=PEPPER)
    outputs: list[bytes] = []  # every HTTP answer and WebSocket message

    def call(method: str, url: str, body: dict | None = None, auth: dict | None = None):
        response = till.http.request(method, url, json=body, headers=auth or {})
        outputs.append(response.content)
        return response

    def listen(ws) -> None:
        try:
            for message in ws:
                outputs.append(message.encode())
        except Exception:  # the connection was closed
            pass

    with till.messages() as ws:
        threading.Thread(target=listen, args=(ws,), daemon=True).start()
        account_id, hashes = play_the_ui(till, call, outputs)
    sent = b"\n".join(outputs)
    assert sent.count(b'"type":"username"') == 1  # the repeat within 2 s was dropped
    assert all(text.encode() in sent for text in CARD_UNKNOWN)  # the UI was told, nobody else

    def check(final: bool) -> None:
        files, log = till.disk_bytes(), till.log.encode()
        assert b"Uvicorn running" in log and b"sync: unreachable" in log  # the capture works
        for secret in secret_forms(account_id, hashes):
            assert secret not in log, "a secret shows in the log"
            assert secret not in sent, "a secret shows in an HTTP answer or a WebSocket message"
            if secret != hashes[2].encode() and secret not in hashes[2].encode():
                assert secret not in files, "a secret shows in the database files"
        assert till.token.encode() not in log + sent
        assert b"pin_hash" not in sent and b"argon2" not in log + sent
        for text in CARD_UNKNOWN:
            assert text.encode() not in files and text.encode() not in log
            assert text.lower().encode() not in files + log
        # The known username is in the database only because the account has it.
        assert CARD_NAME.encode() not in log and CARD_NAME.upper().encode() not in files + log
        if final:
            assert hashes[2].encode() in files  # the search does find what is there

    check(final=False)
    till.stop()  # a clean shutdown must not write anything new either
    check(final=True)


def test_15_the_lock_survives_a_restart_and_clears_on_a_correct_pin(seeded_till):
    till = seeded_till(pin=FAST_PIN | {"lock_first_seconds": 3, "lock_max_seconds": 6})
    ana = till.new_account("ana", pin="4821")
    auth = {"account_id": ana.account_id}

    def attempt(pin: str) -> tuple[int, int]:
        response = till.http.post("/api/auth", json=auth | {"pin": pin})
        return response.status_code, response.json().get("retry_after_seconds", 0)

    assert [attempt("0000")[0] for _ in range(4)] == [401] * 4
    assert attempt("0000") == (423, 3)  # the fifth wrong PIN locks
    locked_at = time.monotonic()
    assert attempt("4821")[0] == 423  # the right PIN does not help while locked

    till.kill()
    till.start()
    status, left = attempt("4821")
    assert status == 423 and 1 <= left <= 3  # still locked after the restart

    time.sleep(max(0, locked_at + 3.1 - time.monotonic()))
    assert attempt("0000") == (423, 6)  # the count survived too: the lock doubles
    time.sleep(6.1)
    assert attempt("4821")[0] == 200  # a correct PIN clears the count
    assert [attempt("0000")[0] for _ in range(4)] == [401] * 4
    assert attempt("4821")[0] == 200
