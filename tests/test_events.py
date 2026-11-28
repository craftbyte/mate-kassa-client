import re
import uuid

from till.events import UUID7_PATTERN, _uuid7_local, timestamp, uuid7, validate_event


def test_uuid7_has_the_contract_form():
    assert re.fullmatch(UUID7_PATTERN, uuid7())


def test_local_uuid7_is_a_rising_version_7():
    ids = [_uuid7_local() for _ in range(5000)]  # far more than one per millisecond
    assert all(value.version == 7 and value.variant == uuid.RFC_4122 for value in ids)
    texts = [str(value) for value in ids]
    assert texts == sorted(texts) and len(set(texts)) == len(texts)
    assert all(re.fullmatch(UUID7_PATTERN, text) for text in texts)


def test_local_uuid7_starts_with_the_time():
    import time

    before = time.time_ns() // 1_000_000
    millis = _uuid7_local().int >> 80
    assert before <= millis <= before + 1000


def test_timestamp_is_utc_with_milliseconds_and_z():
    assert timestamp(0) == "1970-01-01T00:00:00.000Z"
    assert timestamp(1_795_600_800.1234) == "2026-11-25T10:00:00.123Z"
    event = {
        "id": uuid7(), "device_id": "t", "device_seq": 1, "location_id": None,
        "created_at": timestamp(1_795_600_800.5), "type": "x", "account_id": None,
        "amount": 0, "payload": {},
    }
    assert validate_event(event).created_at.endswith(".500Z")
