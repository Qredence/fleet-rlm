"""The HTTP contract clients rely on: routes, access, inputs, status codes and success bodies."""

from functools import partial

from fleet_rlm import api

LABELS = frozenset({"title", "description"})
# A handler may enforce a limit today and the request model tomorrow, so inputs don't pin limits.
LIMITS = frozenset(
    "minLength maxLength pattern minimum maximum exclusiveMinimum exclusiveMaximum".split()
)


def _shape(node, schemas, ignore=LABELS):
    """Reduce a schema to field names and types, so renaming a model is not a contract change."""
    shape = partial(_shape, schemas=schemas, ignore=ignore)
    if ref := node.get("$ref"):
        return shape(schemas[ref.rpartition("/")[2]])
    if options := node.get("anyOf") or node.get("oneOf"):
        shapes = [shape(option) for option in options]
        return " | ".join(shapes) if all(isinstance(s, str) for s in shapes) else {"any": shapes}
    if fields := node.get("properties"):
        required = node.get("required", ())
        closed = {"other fields": "rejected"} if node.get("additionalProperties") is False else {}
        return {
            name if name in required else f"{name}?": shape(field) for name, field in fields.items()
        } | closed
    if "items" in node:
        return [shape(node["items"])]
    leaf = {key: value for key, value in node.items() if key not in ignore}
    if isinstance(extra := leaf.get("additionalProperties"), dict):
        leaf["additionalProperties"] = shape(extra)
    if set(leaf) <= {"type", "format"}:
        return ":".join(leaf.values()) or "any"
    return leaf


def _operation(operation, schemas):
    accepted = partial(_shape, schemas=schemas, ignore=LABELS | LIMITS)
    body = operation.get("requestBody", {})
    return {
        "authenticated": "security" in operation,
        "parameters": {
            f"{item['in']} {item['name']}{'' if item['required'] else '?'}": accepted(
                item["schema"]
            )
            for item in operation.get("parameters", [])
        },
        "body": {
            f"{media}{'' if body.get('required') else '?'}": accepted(content["schema"])
            for media, content in body.get("content", {}).items()
        },
        # Validation error bodies may change. Every other response may not.
        "responses": {
            status: None
            if status == "422"
            else {
                media: _shape(content.get("schema", {}), schemas)
                for media, content in response.get("content", {}).items()
            }
            for status, response in operation["responses"].items()
        },
    }


def test_api_contract(golden):
    schema = api.app.openapi()
    schemas = schema["components"]["schemas"]
    golden(
        "api",
        {
            f"{method.upper()} {path}": _operation(operation, schemas)
            for path, operations in sorted(schema["paths"].items())
            for method, operation in sorted(operations.items())
        },
    )
