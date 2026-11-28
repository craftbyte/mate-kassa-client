"""The bank top-up reference of spec 2.6: ZBS model SI11, two numbers with check digits."""

MAX_DIGITS = 12  # per number, check digit included


def check_digit(digits: str) -> int:
    """Modulus 11: weights start at 2 on the right and rise by 1 towards the left."""
    total = sum(int(digit) * weight for weight, digit in enumerate(reversed(digits), start=2))
    check = 11 - total % 11
    return 0 if check >= 10 else check


def bank_reference(device_no: int, device_seq: int) -> str:
    """`SI11<device_no><check>-<device_seq><check>`: unique without asking the server."""
    return f"SI11{_with_check_digit(device_no)}-{_with_check_digit(device_seq)}"


def _with_check_digit(number: int) -> str:
    digits = str(number)
    if number < 1 or len(digits) >= MAX_DIGITS:
        raise ValueError(f"a reference number has 1 to {MAX_DIGITS - 1} digits before its check digit")
    return f"{digits}{check_digit(digits)}"
