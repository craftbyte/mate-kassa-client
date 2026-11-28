import pytest

from helpers import contract
from till.reference import bank_reference, check_digit

VECTORS = contract("bank_reference.json")


@pytest.mark.parametrize("case", VECTORS["check_digits"], ids=lambda case: case["digits"])
def test_contract_check_digits(case):
    assert check_digit(case["digits"]) == case["check_digit"]


@pytest.mark.parametrize("case", VECTORS["references"], ids=lambda case: case["reference"])
def test_contract_references(case):
    assert bank_reference(case["device_no"], case["device_seq"]) == case["reference"]


def test_the_examples_of_the_spec():
    assert bank_reference(12, 4711) == "SI11124-47112"
    assert bank_reference(3, 123456).endswith("-1234560")  # a check digit of 0


def test_each_number_has_at_most_12_digits_with_its_check_digit():
    assert bank_reference(99999999999, 1) == "SI11999999999990-19"
    with pytest.raises(ValueError):
        bank_reference(1, 100000000000)
    with pytest.raises(ValueError):
        bank_reference(100000000000, 1)
    with pytest.raises(ValueError):
        bank_reference(0, 1)
