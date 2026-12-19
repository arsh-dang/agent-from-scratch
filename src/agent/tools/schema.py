"""A small JSON-schema validator for tool arguments.

It covers what tool schemas here need: `type` (one or a list), `properties`, `required`,
`additionalProperties: false`, `items`, `enum`, `minimum` and `maximum`. Unknown keywords are
ignored. Messages name the field and the expected type and never echo the argument value,
because values come from the model and may be large or sensitive.
"""

import math
from typing import Any

MAX_ERRORS = 10
MAX_NAME_ECHO = 50


def validate(arguments: Any, schema: dict[str, Any]) -> list[str]:
    """Return problems with `arguments` (empty when valid), at most `MAX_ERRORS` of them."""
    if not isinstance(arguments, dict):
        return ["arguments must be a JSON object"]
    errors: list[str] = []
    _check(arguments, schema, "", errors)
    return errors[:MAX_ERRORS]


def _check(value: Any, schema: dict[str, Any], path: str, errors: list[str]) -> None:
    if len(errors) >= MAX_ERRORS:
        return
    label = path or "arguments"
    expected = schema.get("type")
    if expected is not None:
        options = [expected] if isinstance(expected, str) else list(expected)
        if not any(_is_type(value, option) for option in options):
            errors.append(f"{label}: expected {' or '.join(options)}, got {_type_name(value)}")
            return
    if "enum" in schema and not _in_enum(value, schema["enum"]):
        allowed = ", ".join(repr(item) for item in schema["enum"])
        errors.append(f"{label}: must be one of {allowed}")
    if _is_type(value, "number"):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{label}: must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{label}: must be <= {schema['maximum']}")
    if isinstance(value, dict):
        _check_object(value, schema, path, errors)
    elif isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            if len(errors) >= MAX_ERRORS:
                return
            _check(item, schema["items"], f"{path}[{index}]", errors)


def _check_object(
    value: dict[str, Any], schema: dict[str, Any], path: str, errors: list[str]
) -> None:
    properties: dict[str, Any] = schema.get("properties", {})
    prefix = f"{path}." if path else ""
    for name in schema.get("required", []):
        if name not in value and len(errors) < MAX_ERRORS:
            errors.append(f"{prefix}{name}: required property missing")
    for name, item in value.items():
        if len(errors) >= MAX_ERRORS:
            return
        if name in properties:
            _check(item, properties[name], f"{prefix}{name}", errors)
        elif schema.get("additionalProperties") is False:
            errors.append(f"{prefix}{_short(name)}: unknown property")


def _is_type(value: Any, name: str) -> bool:
    if name == "string":
        return isinstance(value, str)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        if isinstance(value, bool) or not isinstance(value, int | float):
            return False
        return math.isfinite(value)  # NaN and infinity never satisfy a limit check
    if name == "boolean":
        return isinstance(value, bool)
    if name == "array":
        return isinstance(value, list)
    if name == "object":
        return isinstance(value, dict)
    if name == "null":
        return value is None
    return True  # an unknown type name in the schema is not our problem


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    for name in ("boolean", "integer", "number", "string", "array", "object"):
        if _is_type(value, name):
            return name
    return type(value).__name__


def _short(name: str) -> str:
    return name if len(name) <= MAX_NAME_ECHO else name[:MAX_NAME_ECHO] + "..."


def _in_enum(value: Any, allowed: list[Any]) -> bool:
    """Equality that does not treat True as 1 or False as 0."""
    return any(
        item == value and isinstance(item, bool) == isinstance(value, bool) for item in allowed
    )
