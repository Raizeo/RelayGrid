"""Payload schemas: the accepted JSON Schema subset, compatibility, and validation.

The subset has no ``$ref``, ``pattern`` or combinators. That keeps validation local
and bounded, and keeps the compatibility rule small enough to be checked exactly.
"""

import json
from itertools import islice
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

MAX_SCHEMA_BYTES = 64 * 1024
MAX_SCHEMA_DEPTH = 20
MAX_ERRORS = 20
DIALECT = "https://json-schema.org/draft/2020-12/schema"

LOWER_BOUNDS = ("minimum", "minLength", "minItems")
UPPER_BOUNDS = ("maximum", "maxLength", "maxItems")
KEYWORDS = frozenset(
    ("$schema", "title", "description", "type", "enum", "properties", "required",
     "additionalProperties", "items", *LOWER_BOUNDS, *UPPER_BOUNDS)
)


def _check_limits(document: Any) -> None:
    """Runs before anything recursive sees the document."""
    stack = [(document, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, str) and "\x00" in value:
            raise ValueError("Schema must not contain NUL characters")
        if not isinstance(value, (dict, list)):
            continue
        if depth > MAX_SCHEMA_DEPTH:
            raise ValueError(f"Schema is nested deeper than {MAX_SCHEMA_DEPTH} levels")
        if isinstance(value, dict):
            stack.extend((key, depth) for key in value)
            value = value.values()
        stack.extend((item, depth + 1) for item in value)
    try:
        encoded = json.dumps(
            document, allow_nan=False, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    except ValueError as exc:
        raise ValueError("Schema must contain only RFC 8259 JSON values") from exc
    if len(encoded) > MAX_SCHEMA_BYTES:
        raise ValueError(f"Schema is larger than {MAX_SCHEMA_BYTES} bytes")


def _check_keywords(schema: Any) -> None:
    if not isinstance(schema, dict):
        raise ValueError("Every subschema must be an object")
    if unsupported := sorted(set(schema) - KEYWORDS):
        raise ValueError(f"Unsupported schema keyword: {unsupported[0][:64]}")
    if schema.get("$schema", DIALECT) != DIALECT:
        raise ValueError("Only JSON Schema draft 2020-12 is supported")
    for child in schema.get("properties", {}).values():
        _check_keywords(child)
    if "items" in schema:
        _check_keywords(schema["items"])
    if not isinstance(extra := schema.get("additionalProperties", True), bool):
        _check_keywords(extra)


def check_document(document: dict[str, Any]) -> None:
    """Raise ValueError unless the document can be registered."""
    _check_limits(document)
    try:
        Draft202012Validator.check_schema(document)
    except SchemaError:
        # The library's message quotes the document.
        raise ValueError("Not a valid JSON Schema draft 2020-12 document") from None
    _check_keywords(document)


def _types(schema: dict) -> set[str] | None:
    if "type" not in schema:
        return None
    declared = schema["type"]
    types = set(declared if isinstance(declared, list) else [declared])
    return types | {"integer"} if "number" in types else types


def _values(schema: dict) -> set[str] | None:
    if "enum" not in schema:
        return None
    return {json.dumps(value, sort_keys=True) for value in schema["enum"]}


def breaking_changes(old: Any, new: Any, path: str = "$") -> list[str]:
    """Where ``new`` may reject a value that ``old`` accepted.

    An empty list means every payload valid under ``old`` is valid under ``new``.
    The rule errs towards reporting a change as breaking.
    """
    if old is False or new is True or new == {}:
        return []
    if new is False:
        return [f"{path}: no longer allowed"]
    old = {} if old is True else old
    problems = []

    for keyword, read in (("type", _types), ("enum", _values)):
        before, after = read(old), read(new)
        if after is not None and (before is None or not before <= after):
            problems.append(f"{path}: {keyword} added or narrowed")
    for keyword in LOWER_BOUNDS:
        if keyword in new and (keyword not in old or new[keyword] > old[keyword]):
            problems.append(f"{path}: {keyword} added or raised")
    for keyword in UPPER_BOUNDS:
        if keyword in new and (keyword not in old or new[keyword] < old[keyword]):
            problems.append(f"{path}: {keyword} added or lowered")
    for name in sorted(set(new.get("required", [])) - set(old.get("required", []))):
        problems.append(f"{path}.{name}: newly required")

    old_extra = old.get("additionalProperties", True)
    new_extra = new.get("additionalProperties", True)
    old_properties = old.get("properties", {})
    new_properties = new.get("properties", {})
    for name in sorted(set(old_properties) | set(new_properties)):
        problems += breaking_changes(
            old_properties.get(name, old_extra),
            new_properties.get(name, new_extra),
            f"{path}.{name}",
        )
    problems += breaking_changes(old_extra, new_extra, f"{path}.*")
    problems += breaking_changes(
        old.get("items", True), new.get("items", True), f"{path}[]"
    )
    return problems


def payload_errors(document: dict, payload: dict) -> list[dict[str, Any]]:
    """Error details that name the place and the rule, never the submitted value."""
    details = []
    errors = Draft202012Validator(document).iter_errors(payload)
    for error in islice(errors, MAX_ERRORS):
        path = ["body", "payload", *error.absolute_path]
        locations = [path]
        if error.validator == "required":
            # The missing names come from the schema, not from the payload.
            locations = [
                [*path, name]
                for name in error.validator_value
                if name not in error.instance
            ]
        for loc in locations:
            detail = {
                "loc": loc,
                "msg": f"Payload violates the schema's '{error.validator}' rule",
                "type": f"schema.{error.validator}",
            }
            # There is one 'required' error for each missing name.
            if detail not in details:
                details.append(detail)
    return details[:MAX_ERRORS]
