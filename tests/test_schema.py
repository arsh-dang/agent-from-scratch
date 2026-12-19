"""Minimal JSON-schema validation for tool arguments (SPEC section 6)."""

from typing import Any

import pytest

from agent.tools.schema import validate

OBJ: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "n": {"type": "integer", "minimum": 1, "maximum": 30},
        "ratio": {"type": "number"},
        "flag": {"type": "boolean"},
        "mode": {"type": "string", "enum": ["a", "b"]},
        "tags": {"type": "array", "items": {"type": "string"}},
        "nested": {
            "type": "object",
            "properties": {"x": {"type": "integer"}},
            "required": ["x"],
        },
    },
    "required": ["path"],
    "additionalProperties": False,
}


def test_valid_arguments_pass() -> None:
    args = {"path": "a", "n": 5, "ratio": 1, "flag": True, "mode": "a", "tags": ["x"]}
    assert validate(args, OBJ) == []


def test_missing_required_is_reported() -> None:
    errors = validate({}, OBJ)
    assert any("path" in e and "required" in e for e in errors)


@pytest.mark.parametrize(
    ("args", "needle"),
    [
        ({"path": 5}, "path"),
        ({"path": "a", "n": "5"}, "n"),
        ({"path": "a", "n": 5.5}, "n"),
        ({"path": "a", "n": True}, "n"),  # bool is not an integer
        ({"path": "a", "ratio": "x"}, "ratio"),
        ({"path": "a", "flag": 1}, "flag"),
        ({"path": "a", "tags": "x"}, "tags"),
        ({"path": "a", "tags": [1]}, "tags[0]"),
        ({"path": "a", "nested": {}}, "nested"),
        ({"path": "a", "nested": {"x": "s"}}, "nested.x"),
    ],
)
def test_wrong_types_are_reported_with_the_field_name(args: dict[str, Any], needle: str) -> None:
    errors = validate(args, OBJ)
    assert errors
    assert any(needle in e for e in errors)


def test_enum_and_range_violations() -> None:
    assert validate({"path": "a", "mode": "z"}, OBJ)
    assert validate({"path": "a", "n": 0}, OBJ)
    assert validate({"path": "a", "n": 31}, OBJ)
    assert validate({"path": "a", "n": 30}, OBJ) == []


def test_unknown_property_rejected_when_additional_properties_is_false() -> None:
    errors = validate({"path": "a", "extra": 1}, OBJ)
    assert any("extra" in e for e in errors)


def test_unknown_property_allowed_by_default() -> None:
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    assert validate({"a": "x", "b": 1}, schema) == []


def test_non_object_arguments_rejected() -> None:
    assert validate("path=a", OBJ)  # type: ignore[arg-type]
    assert validate(["a"], OBJ)  # type: ignore[arg-type]


def test_null_type_and_union_types() -> None:
    schema = {"type": "object", "properties": {"a": {"type": ["string", "null"]}}}
    assert validate({"a": None}, schema) == []
    assert validate({"a": "x"}, schema) == []
    assert validate({"a": 1}, schema)


def test_error_messages_never_echo_values() -> None:
    secret = "sk-ant-secret-in-args"
    errors = validate({"path": 5, "mode": secret, "extra": secret}, OBJ)
    assert errors
    assert all(secret not in e for e in errors)


def test_schema_without_type_accepts_anything() -> None:
    assert validate({"a": 1}, {}) == []


def test_many_errors_are_capped() -> None:
    schema = {"type": "object", "properties": {f"p{i}": {"type": "integer"} for i in range(50)}}
    errors = validate({f"p{i}": "x" for i in range(50)}, schema)
    assert 0 < len(errors) <= 10


def test_echoed_property_names_are_capped() -> None:
    schema = {"type": "object", "properties": {}, "additionalProperties": False}
    errors = validate({"k" * 5000: 1}, schema)
    assert errors
    assert all(len(e) < 200 for e in errors)


def test_enum_does_not_treat_true_as_one() -> None:
    schema = {"type": "object", "properties": {"a": {"enum": [1, 2]}}}
    assert validate({"a": 1}, schema) == []
    assert validate({"a": True}, schema)
    assert validate({"a": 1.0}, schema) == []  # 1.0 is a number equal to 1; allowed


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_numbers_are_rejected(bad: float) -> None:
    schema = {"type": "object", "properties": {"a": {"type": "number"}}}
    assert validate({"a": bad}, schema)


def test_huge_argument_lists_stop_at_the_error_cap_quickly() -> None:
    schema = {
        "type": "object",
        "properties": {"xs": {"type": "array", "items": {"type": "integer"}}},
    }
    errors = validate({"xs": ["bad"] * 200_000}, schema)
    assert len(errors) == 10
