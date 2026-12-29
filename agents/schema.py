"""
A small JSON Schema checker for LLM output, with no extra dependencies.

It covers the subset YAAS uses in its response schemas: type, properties,
required, items, enum, minItems/maxItems and minLength. Gemini enforces the
schema itself in JSON mode; this checks what the fallback LLMs (Groq,
OpenRouter, Pollinations) send back, which only *asked* nicely.
"""
import json

_TYPES = {
    "object":  dict,
    "array":   list,
    "string":  str,
    "integer": int,
    "number":  (int, float),
    "boolean": bool,
}


def validate(value, schema: dict, path: str = "$") -> list:
    """Return a list of problems ("$.claims[2].verdict: not one of [...]"); [] means valid."""
    problems = []
    want = schema.get("type")
    if want:
        py = _TYPES[want]
        # bool is an int in Python; never let True pass as a number
        if not isinstance(value, py) or (want in ("integer", "number") and isinstance(value, bool)):
            return [f"{path}: expected {want}, got {type(value).__name__}"]

    if "enum" in schema and value not in schema["enum"]:
        problems.append(f"{path}: {value!r} is not one of {schema['enum']}")

    if want == "string" and len(value) < schema.get("minLength", 0):
        problems.append(f"{path}: shorter than {schema['minLength']} characters")

    if want == "array":
        if len(value) < schema.get("minItems", 0):
            problems.append(f"{path}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            problems.append(f"{path}: more than {schema['maxItems']} items")
        if "items" in schema:
            for i, item in enumerate(value):
                problems += validate(item, schema["items"], f"{path}[{i}]")

    if want == "object":
        for key in schema.get("required", []):
            if key not in value:
                problems.append(f"{path}: missing '{key}'")
        for key, sub in schema.get("properties", {}).items():
            if key in value:
                problems += validate(value[key], sub, f"{path}.{key}")
    return problems


def describe(schema: dict) -> str:
    """The schema as compact JSON, for prompts sent to LLMs without a JSON mode."""
    return json.dumps(schema, separators=(",", ":"))
