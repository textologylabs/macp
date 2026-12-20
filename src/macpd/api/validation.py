"""Apply the v3 request schemas and JSON encoding restrictions."""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from importlib.resources import files
from typing import Any

from macpd.store.wire import MAX_INTEGER, invalid

# The wire guide specifies these three shapes in prose.
# A permission level id, as in the session-start contract.
_LEVEL_ID: dict[str, Any] = {
    "type": "string",
    "minLength": 1,
    "maxLength": 64,
    "pattern": r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*(?![\s\S])",
}

_INLINE_SCHEMAS: dict[str, dict[str, Any]] = {
    "empty": {"type": "object", "additionalProperties": False},
    "session-action": {
        "oneOf": [
            {
                "type": "object",
                "properties": {"action": {"enum": ["stop-turn", "remove", "check"]}},
                "required": ["action"],
                "additionalProperties": False,
            },
            {
                "type": "object",
                "properties": {"action": {"const": "set-permissions"}, "permissions": _LEVEL_ID},
                "required": ["action", "permissions"],
                "additionalProperties": False,
            },
        ]
    },
    "session-patch": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1},
            "permissions": _LEVEL_ID,
            "model": {"type": "string", "minLength": 1},
        },
        "minProperties": 1,
        "additionalProperties": False,
    },
}


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise invalid()
        key.encode("utf-8")
        result[key] = value
    return result


def _integer(value: str) -> int:
    if len(value) > 17:
        raise invalid()
    result = int(value)
    if abs(result) > MAX_INTEGER:
        raise invalid()
    return result


def _decimal(value: str) -> int:
    decimal = Decimal(value)
    if abs(decimal) > MAX_INTEGER or decimal != decimal.to_integral_value():
        raise invalid()
    return int(decimal)


def _invalid_constant(value: str) -> Any:
    raise invalid()


@lru_cache(maxsize=8)
def _schema(name: str) -> dict[str, Any]:
    if name in _INLINE_SCHEMAS:
        return _INLINE_SCHEMAS[name]
    parsed: dict[str, Any] = json.loads(files(__package__).joinpath(f"{name}.json").read_bytes())
    return parsed


def body(name: str, raw: bytes) -> dict[str, Any]:
    schema = _schema(name)
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique,
            parse_int=_integer,
            parse_float=_decimal,
            parse_constant=_invalid_constant,
        )
        if not _valid(schema, schema, value):
            raise invalid()
    except (ValueError, RecursionError, InvalidOperation) as error:
        raise invalid() from error
    assert isinstance(value, dict)
    return value


def _valid(root: dict[str, Any], schema: dict[str, Any] | bool, value: Any) -> bool:
    if isinstance(schema, bool):
        return schema
    if "$ref" in schema:
        return _valid(root, root["$defs"][schema["$ref"].split("/")[-1]], value)
    if "const" in schema and (type(value) is not type(schema["const"]) or value != schema["const"]):
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    if "not" in schema and _valid(root, schema["not"], value):
        return False
    if "oneOf" in schema and sum(_valid(root, item, value) for item in schema["oneOf"]) != 1:
        return False
    if any(not _valid(root, item, value) for item in schema.get("allOf", ())):
        return False
    if "if" in schema and _valid(root, schema["if"], value):
        if not _valid(root, schema.get("then", {}), value):
            return False
    match schema.get("type"):
        case "object":
            if not isinstance(value, dict) or not (
                schema.get("minProperties", 0)
                <= len(value)
                <= schema.get("maxProperties", len(value))
            ):
                return False
            if "propertyNames" in schema and not all(
                _valid(root, schema["propertyNames"], key) for key in value
            ):
                return False
        case "string":
            if not isinstance(value, str):
                return False
            value.encode("utf-8")
            if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", len(value)):
                return False
            if "pattern" in schema and not re.search(schema["pattern"], value):
                return False
        case "boolean":
            return type(value) is bool
        case "integer":
            return type(value) is int and schema["minimum"] <= value <= schema["maximum"]
        case "array":
            if not isinstance(value, list):
                return False
            if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value)):
                return False
            if schema.get("uniqueItems") and any(item in value[:i] for i, item in enumerate(value)):
                return False
            return all(_valid(root, schema["items"], item) for item in value)
        case None:
            pass
        case _:
            raise RuntimeError("Unexpected schema keyword")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        if not all(key in value for key in schema.get("required", ())):
            return False
        if any(
            dependent in value and not all(key in value for key in needed)
            for dependent, needed in schema.get("dependentRequired", {}).items()
        ):
            return False
        if any(
            dependent in value and not _valid(root, rule, value)
            for dependent, rule in schema.get("dependentSchemas", {}).items()
        ):
            return False
        extra = schema.get("additionalProperties", True)
        if extra is False and value.keys() - properties.keys():
            return False
        if isinstance(extra, dict) and not all(
            _valid(root, extra, value[key]) for key in value.keys() - properties.keys()
        ):
            return False
        return all(
            _valid(root, rule, value[key]) for key, rule in properties.items() if key in value
        )
    return True
