import json

import pytest

from app.json_equality import json_equal


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("1e2", "100"),
        ("1e2", "100.0"),
        ("1.0", "1"),
        ("-0.0", "0"),
        ("-0.0", "0.0"),
        ("1e16", "10000000000000000"),
        # As floats and integers, Python calls these two different.
        ("1e23", "100000000000000000000000"),
        ("12345678901234567890123", "12345678901234567890123"),
        ('{"a": {"x": 1, "y": [1e2, null]}, "b": "é"}', '{"b": "é", "a": {"y": [100, null], "x": 1.0}}'),
        ('"\\u00e9"', '"é"'),
    ],
)
def test_equal_json(left, right):
    assert json_equal(json.loads(left), json.loads(right))
    assert json_equal(json.loads(right), json.loads(left))


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("true", "1"),
        ("false", "0"),
        ("true", "1.0"),
        ("false", "-0.0"),
        ("null", "false"),
        ("null", "0"),
        ('"1"', "1"),
        ("0.1", "0.10000000000000002"),
        ("9007199254740992", "9007199254740993"),
        ("9007199254740992.0", "9007199254740993"),
        ("12345678901234567890123", "12345678901234567890124"),
        ("[1, 2]", "[2, 1]"),
        ("[1]", "[1, 1]"),
        ("[]", "{}"),
        ('{"a": 1}', '{"b": 1}'),
        ('{"a": null}', "{}"),
        ('{"a": {"b": [true]}}', '{"a": {"b": [1]}}'),
        ('"é"', '"e\\u0301"'),
    ],
)
def test_different_json(left, right):
    assert not json_equal(json.loads(left), json.loads(right))
    assert not json_equal(json.loads(right), json.loads(left))


def test_deep_nesting_does_not_exhaust_the_stack():
    def nested(value):
        for _ in range(20_000):
            value = [value]
        return value

    assert json_equal(nested(1), nested(1.0))
    assert not json_equal(nested(1), nested(True))
