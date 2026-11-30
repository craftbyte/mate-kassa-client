# Hackspace Till: the Raspberry Pi till

The till at a hackspace location: a Raspberry Pi with a touchscreen, a barcode
scanner and a card reader. A member scans items, taps their card or picks their
username, enters a PIN if they set one, and pays from their balance; anyone can
pay cash. The till completes every action with no network and syncs with the
[till server](../mate-kassa-server) in the background.

One Python process does everything: it owns the readers, the SQLite database
and the sync loop, and serves the touchscreen UI as a web page on
`http://127.0.0.1:8080`, shown in Chromium kiosk mode on the Pi. With both
readers set to `sim` the whole till runs on a laptop (Linux, macOS, Windows).

The specification is `Hackspace Till Raspberry Pi Till Spec.md`. Its section 2
is the contract shared with the server and wins over everything else;
`contract/` holds the server project's fixtures for it, copied in unchanged.

Python 3.12 or newer (`.python-version` pins 3.13, as on the Pi), FastAPI,
stdlib `sqlite3`, plain HTML/CSS/ES modules with no build step. Packaging and
commands use [uv](https://docs.astral.sh/uv/).

## Quick start in simulator mode

The short way is the emulator, which runs the server and one simulated till on
this machine:

```sh
./emulator.py            # or double-click emulator.command; in Zed: task "Emulator: server + till"
./emulator.py --reset    # throw its data away and start over
```

The first run creates a location, a few products, bank details and the till's
device. It opens the till in a till-sized window and the admin UI (password
`admin`) in the browser, and keeps all its data under `sim/`. Ctrl+C stops both.
It expects the server project in `../mate-kassa-server`; set `TILL_SERVER_DIR`
if it is elsewhere.

The steps below do the same by hand.

A till needs its server once, for the first sync, so start one first.

**1. The server**, in the server project, with a throwaway database:

```sh
cd ../mate-kassa-server
export TILL_ADMIN_PASSWORD=admin TILL_SESSION_SECRET=dev-secret TILL_DB_PATH=/tmp/till-server.db
uv run till-server serve
```

Log in at <http://127.0.0.1:8000/admin/> with that password, add the location
`kitchen` under **Locations** and a product or two under **Products**. Then, in
a second terminal, register the till; the command prints its token:

```sh
cd ../mate-kassa-server
TILL_DB_PATH=/tmp/till-server.db uv run till-server create-device till-sim "Simulator" kitchen
```

**2. The till**, in this project:

```sh
mkdir -p sim && cp config.sim.toml sim/config.toml
# put the token into sim/config.toml:  token = "<the token printed above>"
uv run till --config sim/config.toml run
```

Open <http://127.0.0.1:8080>. The page shows "Setting up" for a moment and then
Home with the product tiles. The **SIM** button opens a panel that injects
barcodes and card usernames, as the scanner and the card reader would. The database and
the pepper land in `sim/`, which git ignores; delete the folder to start over.

On Windows PowerShell set the variables with `$env:TILL_ADMIN_PASSWORD = 'admin'`
and so on, and copy the config with `Copy-Item`.

## Commands

```
till --config FILE run          start the backend and serve the UI
till --config FILE rebuild      recompute the projections (balances, names, PINs, voids) from the events
till --config FILE bench-pin    time one PIN check with the configured Argon2 parameters
till --config FILE card         print the card id of the member card on the PC/SC reader
till --config FILE card --write CARD_ID    set the card up and give it that id (a UUID)
```

`till card` is for checking a reader and a card by hand. Stop the till
service first, because the running backend reads cards too.

Without `--config` the file is `$TILL_CONFIG`, else `/etc/till/config.toml`.
A config that cannot work ends the command with one line on stderr and exit
code 2.

## Configuration

One TOML file. `config.sim.toml` lists every key with its default. Unknown
keys are an error, so a typo cannot fall back to a default unnoticed.

| Key | Meaning | Default |
| --- | --- | --- |
| `server_url` | Base URL of the server, without `/v1` | none; required |
| `device_id` | This till's id, as registered on the server | none; required |
| `token` | The device token from `till-server create-device` | none; required |
| `language` | `sl` or `en` | `sl` |
| `pepper_file` | The 32 secret bytes for PIN hashing, see below | `/etc/till/pepper` |
| `db_path` | The SQLite database | `/var/lib/till/till.db` |
| `host`, `port` | Where the local API and the UI listen. `host` must be a loopback address | `127.0.0.1`, `8080` |
| `backlight` | A directory under `/sys/class/backlight`. The till dims it when idle and sets it to full otherwise. Empty: only the page goes dark | empty |
| `username_repeat_seconds` | Ignore a repeat of the same scanned username for this long | `2` |

`[barcode]` and `[card]`, the two readers:

| Key | Meaning | Default |
| --- | --- | --- |
| `backend` | `[barcode]`: `evdev`, `serial` or `sim`. `[card]`: `pcsc`, `evdev`, `sim` or `none` | `evdev` |
| `device` | `/dev/input/by-id/...-event-kbd` for evdev, the port for serial. For pcsc: part of the reader's name, or empty for the first reader | none; required unless `pcsc`, `sim` or `none` |
| `terminator` | The key that ends a read: `enter` or `tab` | `enter` |

The hardware backends need their library: `uv sync --extra evdev` (Linux only),
`uv sync --extra serial` or `uv sync --extra pcsc`. Simulator mode is `[barcode] backend = "sim"`
together with `[card] backend = "sim"` or `"none"`; only then does the UI show
the debug panel and does the till create a missing pepper file itself.

`[desfire]`, required by `[card] backend = "pcsc"` (see "Member cards" below):

| Key | Meaning | Default |
| --- | --- | --- |
| `aid` | The application id on the card: 6 hex digits, written as a number. `F54230` goes to the card as `30 42 F5` | none; required |
| `file` | The file number, 0 to 31 | none; required |
| `key` | The AES-128 key every card's keys are derived from, 32 hex digits. The same on every till | none; required |
| `cmk_providers` | Where the master key of a card that is being written comes from, tried in order: `zeros`, `emk`, `aes` or `package.module:function` | `["zeros"]` |
| `emk_master_keys` | Site master keys of the `emk` provider: 3K3DES keys of 48 hex digits | `[]` |
| `aes_cmks` | Static AES-128 master keys of the `aes` provider: 32 hex digits each | `[]` |

`[fido]`, optional, only with `[card] backend = "pcsc"` (see "Member keys" below):

| Key | Meaning | Default |
| --- | --- | --- |
| `rp_id` | The relying-party id (a host name) the card id is stored under on a FIDO2 key. The same on every till | none; required in the table |

`[swisspass]`, optional, only with `[card] backend = "pcsc"` (see "Member cards:
SwissPass" below): an empty table turns it on. It has no keys — the SwissPass CA
is pinned in the code and only a genuine, in-date SwissPass is accepted.

`[pin]`:

| Key | Meaning | Default |
| --- | --- | --- |
| `argon2_memory_kib`, `argon2_passes`, `argon2_lanes` | Argon2id parameters for new PIN hashes. Existing hashes carry their own | `65536`, `3`, `1` |
| `lock_after_wrong` | Wrong PINs in a row before an account is locked | `5` |
| `lock_first_seconds` | Length of the first lock; each further wrong PIN doubles it | `60` |
| `lock_max_seconds` | The longest lock | `3600` |

`[ui]`:

| Key | Meaning | Default |
| --- | --- | --- |
| `cart_idle_seconds` | Idle time before the cart's 10-second countdown | `60` |
| `dim_after_minutes` | Idle time before the screen dims | `10` |
| `sound` | Tones for success and error | `true` |
| `topup_min_cents`, `topup_max_cents` | Limits of a top-up | `100`, `50000` |

`[sync]`, in seconds; the defaults are the values of the spec and there is
rarely a reason to change them:

| Key | Meaning | Default |
| --- | --- | --- |
| `interval_seconds` | Time between cycles | `15` |
| `after_event_seconds` | Delay of the cycle that follows a local event | `1` |
| `device_check_seconds` | Time between `GET /v1/device/me` calls | `300` |
| `request_timeout_seconds` | Timeout of one request | `10` |
| `backoff_min_seconds`, `backoff_max_seconds` | Wait after a failed cycle; doubles from the first to the second | `5`, `60` |
| `online_within_seconds` | The till counts as online this long after a full cycle | `60` |

## Member cards

With `[card] backend = "pcsc"` the till reads and writes MIFARE DESFire EV3,
EV2 and EV1 cards itself, on any PC/SC reader. A card holds a random card id, and the till
proves the card's key before it believes it. A `card_added` event ties that id
to an account, so a tap opens the account **without the PIN**. A card is
written from the account's Manage screen ("Write card"): the member names the
card, enters the current PIN when the account has one, and holds the card to
the reader.

With this backend the scanner no longer opens accounts by username: a member
taps a card instead, so the lookup (4.3) resolves only products, and a username
printed as a barcode is treated as unknown rather than opening that account.

A lost card is removed in the server's admin UI, on the account's page, where
each card is listed with its name. That writes a `card_removed` event, and
every till stops accepting the card with its next sync. Until a till has
synced, and while it is offline, the card still works there. Likewise a new
card works on another till only after that till has pulled its `card_added`.

What is on a card:

| | |
| --- | --- |
| Application | `aid`, with 3 AES keys. Key settings `0x09`: keys change with key 0, files are created and listed with key 0 only |
| Key 0 | Application master key; also creates the file and changes its settings |
| Key 1 | Reads the file |
| Key 2 | Reads and writes the file |
| File `file` | Standard data file, 16 bytes, encrypted on the air. Access: read key 1, write nobody (`F`), read-write key 2, change key 0 |
| Content | The card id: a random UUID as its 16 raw bytes, new with every write |

Each card has its own three keys, derived from `key` as NXP's AN10922
describes for AES-128:

```
key n = AN10922-AES128(key, UID || AID || n)
```

`UID` is the 7 bytes GetVersion returns, `AID` the 3 bytes in the order they
go to the card (`30 42 F5` for `aid = "F54230"`), and `n` one byte: 0, 1 or 2.

- **Reading**: GetVersion, SelectApplication, AuthenticateEV2First with key 1,
  ReadData. On a DESFire EV1, which GetVersion reports with hardware version
  1, the till uses AuthenticateAES and EV1 secure messaging instead, for
  reading and for writing; the card ends up the same. Any other card shows "This card is not known here".
- **Writing** a new card: authenticate at card level with the card master key
  (CMK), CreateApplication, CreateStdDataFile, ChangeKey for keys 1, 2 and 0,
  then WriteData with key 2 and a read back with key 1. A card that already has
  the application only gets a new card id, and the id it held before is removed
  from the account it belonged to, so a card can move to another account. A
  card pulled away half way is finished by the next try.
- **CMK providers**: a provider gets the UID and answers with the key bytes, a
  list of keys to try in that order, or `None` when it does not know the card. They are tried in the order of
  `cmk_providers` until the card accepts a key. `zeros` is built in: the key of
  a card as delivered. So is `emk`: for each key in `emk_master_keys` it
  answers with that key diversified by the UID into a 3K3DES key
  (`diversify_emk_master_key` in `src/till/desfire/crypto.py`), so a site with
  an old and a new master key lists both. So is `aes`: each key in `aes_cmks`
  is a static AES-128 master key, tried as it is and not diversified, for cards
  whose master key is the same on every card. Your own is `package.module:function`, importable in the
  till's environment; `src/till/desfire/cmk.py` shows the shape. A 16-byte
  key is tried as AES and, on a card whose master key is not AES (a card as
  delivered has a 2TDEA key), as 2TDEA. A 24-byte key is a 3TDEA (3K3DES) key.
  The till never changes the CMK.
- The till stores the card ids it wrote and their names, as events. It never
  stores a card's UID and logs nothing read from a card.
- Cards with random UID switched on are refused.

## Member keys

With a `[fido]` table (and `[card] backend = "pcsc"`) the same reader also
accepts **FIDO2 security keys** as member credentials, alongside DESFire cards.
A key carries the same kind of random card id, in a **resident (discoverable)
credential** whose *user handle* is the card id, under the configured `rp_id`.
Everything downstream is identical: a `card_added` ties the id to an account,
`card_removed` revokes it, and a tap opens the account without the PIN. A token
on the reader is auto-detected in order of specificity: a **SwissPass** card
first (see below), then a **FIDO2 key** (so a key that also emulates a DESFire
card is used as a key), then a **DESFire card**. A SwissPass is tried before FIDO
because it too has a FIDO applet that would otherwise claim it.

- **Reading** never uses user verification: the till asks for an assertion
  under `rp_id` and reads the user handle. It then **verifies the assertion
  signature** against the credential's public key, which was captured at
  enrollment and stored (with the credential id) in the `card_added` event — so
  every synced till can check it. A key that does not verify, or whose card is
  unknown or removed, opens nothing. The fresh random challenge of each read
  makes a captured answer useless next time.
- **Enrolling** ("Write card", same flow as a card) creates a resident
  credential with a new card id. User verification is used **only** when the
  key refuses to store a resident credential without it; then the till asks for
  the key's own PIN on screen and the member holds the key again. Re-enrolling a
  key adds a new credential; the newest wins on read and older ones are inert.
- `fido2` (Yubico's python-fido2) does the CTAP2, CBOR, COSE and PIN/UV work.
  It is an optional extra (`uv sync --extra fido`), imported only when `[fido]`
  is set, so a till without member keys needs neither it nor the reader.

## Member cards: SwissPass

With a `[swisspass]` table (and `[card] backend = "pcsc"`) the same reader also
accepts **SwissPass** contactless cards. Unlike a DESFire card or a FIDO2 key,
a SwissPass is **read-only**: nothing is written to it. It carries its own
CA-signed identity — a 16-byte **MediumID** and a P-256 card key bound by a
compact certificate — and the till uses the MediumID (as a UUID) directly as the
card id. So a `card_added` ties that MediumID to an account and a tap opens it,
exactly as for the other carriers; the card stores no till data.

- **Every tap is a two-part proof, with nothing stored per card.** The till
  verifies (1) the card's certificate chains to the pinned `SwissPass_CA_1` key
  and is in date — a genuine SwissPass, whose CA is trusted to issue unique
  MediumIDs — and (2) a fresh random challenge signed by that certificate's key —
  possession. A card that is not a genuine, in-date SwissPass, or cannot sign,
  opens nothing. The fresh challenge makes a captured answer useless next time.
- **Enrolling** ("Write card", same flow) runs the same two checks and records
  the MediumID; there is no PIN and nothing is written to the card.
- **The MediumID is public** — anyone can read it off the card. So the id is
  honoured only when read back from a genuine SwissPass: the `card_added` records
  the carrier (`card_type`), and a tap read from a DESFire or FIDO key, even one
  carrying that MediumID, opens nothing. (The same binding keeps any carrier's id
  from being replayed on another.)
- The protocol was reverse-engineered from the card (not an official spec) and
  the CA key was recovered from real certificates. `cryptography` (already a core
  dependency) does the ECDSA/ASN.1 work; the reader binding is the optional
  `swisspass` extra (`uv sync --extra swisspass`), imported only when
  `[swisspass]` is set.

## Sync, first run and recovery

- **Every action is local.** A sale, top-up, void or new account is one
  SQLite transaction (WAL, `synchronous=FULL`); the UI hears "done" after the
  commit. The server is never asked.
- **The sync loop** runs at start, one second after any local event and every
  15 seconds, on its own thread. A cycle checks the device (at start and every
  5 minutes), pushes pending events 500 at a time, pulls what is new and
  refreshes the catalogue. Failures back off from 5 to 60 seconds. The status
  bar shows a green dot while the last full cycle is less than a minute old,
  and the number of events still waiting to be pushed.
- **First run.** A till with an empty database shows "Setting up" and refuses
  to write until one full pull and one catalogue snapshot have arrived. This is
  the only time it needs the network.
- **Replacing a till.** Give the new till the same `device_id` and token. Its
  first sync pulls every event back, the old till's own included, and it
  continues numbering after the server's `last_device_seq`. Events that were
  never pushed from the dead SD card are lost; the spec accepts that. Never run
  two tills with one `device_id`.
- **Crash or power cut.** Everything the UI confirmed is on disk. After a
  restart only the cart is gone: it lives in the browser.
- **Push refused.** On `seq_reused` or `invalid_event` the till stops pushing,
  keeps selling and shows the error under Diagnostics (five presses on the clock in the
  status bar). It tries again at each 5-minute device check. After `seq_reused`
  the pull fails too (`seq_clash`): another till has used this `device_id`, and
  someone has to sort that out on the server.
- **Clock.** If the till's clock differs from the server's by more than two
  minutes, Diagnostics shows a warning. Nothing is blocked.
- **Projections.** Balances, names, PINs and voids are derived from the events
  and can be recomputed at any time with `till rebuild`.
- **Logs** go to stderr (journald on the Pi): start-up, sync errors once per
  change, and warnings. There is no access log, because a URL can carry a
  username. The last sync error is also kept in the database for Diagnostics.

## The pepper

PINs are hashed as `Argon2id(HMAC-SHA-256(pepper, account_id + ":" + pin))`.
The pepper is a file of exactly 32 random bytes, **the same on every till**,
readable only by the till's user. It is never stored in the database, an event
or a log, and the server does not have it.

```sh
head -c 32 /dev/urandom > pepper && chmod 600 pepper     # once, for all tills
```

- A real till does not start without its pepper file. Only the simulator
  creates one by itself.
- **Keep a copy somewhere safe and offline**, such as a password manager
  (`base64 < pepper`) or a sealed envelope. Without the pepper no existing PIN
  can be checked on a new or reinstalled till: every member with a PIN would
  need an admin to clear it on the server and would have to set it again.
- A till with a different pepper refuses every PIN that was set elsewhere. If
  PINs work on one till and not on another, compare the files' checksums.
- Someone who takes a till's storage has the pepper and the hashes, and can
  try every 4-digit PIN of an account within hours. The pepper protects the
  server database and the event log, not a stolen till.

Tune the Argon2 parameters so one check takes about half a second on the
slowest till, by running `till bench-pin` on it.

## Tests

```sh
uv run pytest --ignore tests/acceptance --ignore tests/ui     # unit and API tests, about 15 s
uv run pytest tests/acceptance                                # real till processes, about 90 s
uv run --group ui playwright install chromium                 # once, for the browser tests
uv run --group ui pytest tests/ui                             # the UI in headless Chromium
uv run pytest                                                 # everything that is installed
```

- **Unit and API tests** (`tests/test_*.py`) run the parts in-process: events
  and the contract fixtures, projections, ledger, PIN, QR codes, readers, the
  local API through FastAPI's test client, and the sync worker against
  `tests/fake_server.py`, an in-process fake of section 2.
- **Acceptance tests** (`tests/acceptance/`) start the till as it runs in
  production, `till run` as a separate process with its own config, pepper and
  database, and drive it over HTTP and WebSocket like the UI does. The network
  between a till and its server is a small relay that the tests cut, hang or
  turn into HTTP 500. `pytest -s tests/acceptance/test_speed.py` prints the
  measured response times.
- **Browser tests** (`tests/ui/`) drive the real page at 800×480 in simulator
  mode. They are skipped when Playwright or its Chromium is not installed.

### Against the real server

The tests in `tests/test_sync_servers.py` and `tests/acceptance/` that take a
server run twice: against the fake and against the real server. The real one
is started once per test run from `../mate-kassa-server` on a free port with a
temporary database (`uv run --frozen --no-sync --project ... till-server serve`),
so nothing in that project changes. Without the project, or if it does not
start, those tests are skipped, not failed.

| Variable | Meaning |
| --- | --- |
| `TILL_TEST_SERVER_PROJECT` | Folder of the server project, if it is not `../mate-kassa-server` |
| `TILL_TEST_SERVER_URL`, `TILL_TEST_SERVER_TOKEN` | A server that is already running, and a device token for it. Enables one more, read-only test: a till with an empty database does its first sync against it and pushes nothing |

```sh
TILL_TEST_SERVER_URL=http://10.8.0.1:8000 TILL_TEST_SERVER_TOKEN=... \
  uv run pytest tests/test_sync_servers.py -k TILL_TEST_SERVER_URL
```

## Acceptance (spec 7.3)

"Processes" means `tests/acceptance/`; fake/real means the test runs against
both servers.

| No. | Item | Covered by |
| --- | --- | --- |
| 1 | Offline session of 50 sales, 5 top-ups, 3 voids, 2 new accounts; one sync delivers every event once, in order | `acceptance/test_sync_processes.py::test_1_…` (processes, fake/real); `test_sync_servers.py::test_1_…` |
| 2 | Kill during a burst of sales; nothing confirmed is lost, no gap or repeat in `device_seq` | `acceptance/test_crash.py`: SIGKILL four times under four concurrent clients. A kill is not a power cut: durability on the Pi's SD card rests on `synchronous=FULL` and is **not tested here** |
| 3 | Server unreachable, slow or returning 500: UI response times do not change | `acceptance/test_server_trouble.py` (timed against a healthy baseline); `test_sync_worker.py::test_server_trouble_never_slows_the_ui` |
| 4 | Two tills sell to one account offline; same balance after sync | `acceptance/test_sync_processes.py::test_4_…` (fake/real); `test_sync_servers.py::test_4_…` |
| 5 | Two offline tills create the same username; `name` and `name#2` on both | `acceptance/test_sync_processes.py::test_5_…` (fake/real); `test_sync_servers.py::test_5_…`; picker: `ui/test_screens.py::test_picker_shows_a_username_clash_…` |
| 6 | Two tills void the same sale; reversed once | `acceptance/test_sync_processes.py::test_6_…` (fake/real); `test_sync_servers.py::test_6_…` |
| 7 | A wiped till recovers and continues at `last_device_seq + 1` | `acceptance/test_sync_processes.py::test_7_…` (fake/real); `test_sync_servers.py::test_7_…` |
| 8 | A price change shows on an online till within 30 s; earlier sales keep their price | `acceptance/test_sync_processes.py::test_8_…` (real server, the real 15-second loop); `test_sync_servers.py::test_8_…`; `test_sync_worker.py::test_a_price_change_reaches_a_running_till` |
| 9 | Unknown scan shows its message and writes nothing; a string that is both resolves to the product | `acceptance/test_flows.py::test_9_…`; `test_lookup.py::test_acceptance_9_…`; the message on screen: `ui/test_inputs.py::test_acceptance_09_…` |
| 10 | A reader that is unplugged and plugged back in works again | `test_readers.py::test_acceptance_10_…` with fake devices. **Manual on the Pi:** unplug the scanner, then the card reader; Diagnostics shows each as offline; plug back in and scan within a few seconds, without a restart |
| 11 | Projection property test: any order of the fixture events gives the expected state | `test_contract.py::test_projection_in_any_order_and_any_paging` (Hypothesis) |
| 12 | The QR checks of section 6, UPN QR and EPC QR | `test_upnqr.py`, `test_epcqr.py`, `test_reference.py`; on screen: `ui/test_screens.py::test_qr_code_is_black_on_white_…`. **Manual:** scan a UPN QR with two Slovenian banking apps and an EPC QR with two SEPA banking apps from elsewhere, from the real screen; each must show a prefilled payment (recipient, IBAN, amount, the `SI11…` reference; č, š, ž intact) |
| 13 | Every row of the table in 5.2 has a UI test in simulator mode | `ui/test_inputs.py::test_row_01_…` to `test_row_11_…` |
| 14 | A PIN set on one till is accepted on another after sync, a wrong one refused, with the server unreachable | `acceptance/test_sync_processes.py::test_14_…` (fake/real); `test_sync_servers.py::test_14_…` |
| 15 | Five wrong PINs lock for a minute; the lock doubles, survives a restart, clears on a correct PIN | `test_security.py::test_15_…`, `test_pin.py` (the real times, on a fake clock); `acceptance/test_secrets.py::test_15_…` (a killed and restarted process, lock shortened to 3 s) |
| 16 | No request can read or charge an account with a PIN without a valid session token | `test_security.py::test_16_…` (every route); `acceptance/test_flows.py::test_16_20_…` |
| 17 | After a PIN change the old hash is gone from the local database | `acceptance/test_secrets.py::test_17_18_21_…` (the bytes of the database files, WAL included); `test_security.py::test_17_…` |
| 18 | PIN, pepper and hashes appear in no log, WebSocket message or status | `acceptance/test_secrets.py::test_17_18_21_…` (process output, every answer and message); `test_security.py::test_18_…` |
| 19 | One PIN check takes 0.3 to 1 s on the target Pi | **Manual on the Pi:** `till bench-pin`, then adjust `[pin]` until it reports about 0.5 s. `acceptance/test_speed.py::test_19_…` only checks the command and an upper bound on this machine |
| 20 | A username from the card reader or a barcode, with a filled cart, charges that account, after the PIN when one is set | `ui/test_inputs.py::test_acceptance_20_…` and `test_row_02_…`; backend: `acceptance/test_flows.py::test_16_20_…` |
| 21 | Database, events and logs hold no card UID and no other card data | `acceptance/test_secrets.py::test_17_18_21_…`; `test_lookup.py::test_acceptance_21_…` |
| 22 | With the card backend `none`, every flow works through the picker | `acceptance/test_flows.py::test_22_…`; `test_lookup.py::test_acceptance_22_…` |

Speed (spec 5.4: on a Pi 4, scan to cart update under 150 ms, everything but
the PIN check under 300 ms) is checked by `acceptance/test_speed.py` on the
machine that runs the tests, with 150 accounts and some 500 events in the
database. On an Apple-silicon laptop a scan reaches the UI in about 1 ms,
reads and writes take 1 to 4 ms, and a bank top-up with both QR codes about
18 ms; a PIN check with the spec's parameters takes about 60 ms there. **These
are not Pi figures.** On the Pi, SD-card `fsync` and the pure-Python QR
generation will dominate; measure there with the browser's network panel or
`curl -w '%{time_total}'` against the same requests.

## Deployment

`deploy/ansible` installs the till with its Chromium kiosk on freshly flashed
Raspberry Pi OS Lite (64-bit, Trixie) over SSH, on every host in the `tills`
group. The server runs on Coolify at `https://mate.coolify.pve.si` (see the
server's README); `till_server_url` in `group_vars/all.yml` names it.

For each till, once:

1. In the server's admin UI, under Devices, create a device whose id equals the
   till's `till_device_id` in `inventory.yml`, at its location.
2. Save the token it shows, which appears only once, as
   `deploy/ansible/credentials/<host>.token`, for example
   `credentials/garaza-kassa.token`.

Then:

```sh
cd deploy/ansible
# edit inventory.yml: addresses, device ids, reader devices
uvx --python 3.13 --from ansible-core --with ansible ansible-playbook site.yml -K
```

`-K` asks for the sudo password. With Ansible installed, `ansible-playbook
site.yml -K` is enough. Running it again is safe and is also how to update.

What it sets up:

- **Till** (`/opt/till`): the backend as user `till` (groups `input` and
  `video`), `/etc/till/config.toml`, the pepper, and the database in
  `/var/lib/till`.
- **Member cards**, on a till with `till_card_backend: pcsc`: pcscd, a polkit
  rule that lets the backend use the reader, and the `[desfire]` table from
  `till_desfire_aid`, `till_desfire_file` and `credentials/desfire.key`. Put an
  existing key into that file (32 hex digits) before the first run, or the
  playbook makes a new one. Like the pepper it is the same on every till and
  must be kept: cards written with it are unreadable without it. For the `emk`
  CMK provider, add `emk` to `till_desfire_cmk_providers` and put the site
  master keys into `credentials/emk_master_keys`, one per line; for the `aes`
  provider, add `aes` and put the static AES-128 keys into
  `credentials/aes_cmks`, one per line.
- **Kiosk**: `till-kiosk.service` runs Chromium under cage on the first
  console as user `kiosk`, and takes the place of the login prompt there. It
  opens the page as `/?kiosk`, which hides the mouse pointer.
- **Token**: the playbook checks the token and the device id against the
  server before it changes anything, then keeps the token in
  `/etc/till/device-token`.
- **Change of server**: when `till_server_url` differs from the one the till
  was set up for, the till's database is moved to
  `/var/lib/till/from-old-server-<time>/` and the till starts empty against the
  new server. Sales that were never pushed to the old server stay in that
  directory and are not carried over.
- **A server by Ansible instead of Coolify**: list a host in the `server` group
  and point `till_server_url` at it. It gets the server from
  `../mate-kassa-server` with systemd and the nightly backup timer, and tills
  without a token file are registered on it automatically. A host taken out of
  that group again has its server stopped and disabled; its data stays.

`deploy/ansible/credentials/` on the machine that runs the playbook holds the
device tokens and `pepper.b64`, which is generated on the first run. Keep that
directory; it is the safe copy of the pepper, and every further till gets the
same one from it.

Settings worth knowing, per host in `inventory.yml` or for all in
`group_vars/all.yml`:

| Variable | Meaning | Default |
| --- | --- | --- |
| `till_barcode_backend`, `till_barcode_device` | Scanner backend and its `/dev/input/by-id/...` path | `sim`, empty |
| `till_card_backend`, `till_card_device` | Card reader backend and path | `sim`, empty |
| `till_backlight` | Backlight directory; empty picks the first one under `/sys/class/backlight` | empty |
| `till_argon2_memory_kib`, `till_argon2_passes`, `till_argon2_lanes` | PIN hashing cost. Keep it the same on every till, tuned for the slowest one; check with `till bench-pin` on the Pi | `65536`, `1`, `1` |
| `till_language` | `sl` or `en` | `sl` |
| `till_server_url` | The server the tills sync with | `https://mate.coolify.pve.si` |
| `till_enable_overlay` | Turn the read-only overlay on as the last step | `false` |

The overlay needs `/var/lib/till` on its own partition; the playbook checks
that and does not create it. With the overlay on, turn it off
(`sudo raspi-config nonint do_overlayfs 1`, reboot) before running the
playbook again.

On the Pi:

```sh
systemctl status till till-kiosk
journalctl -u till -f
sudo -u till /opt/till/.venv/bin/till --config /etc/till/config.toml bench-pin
```
