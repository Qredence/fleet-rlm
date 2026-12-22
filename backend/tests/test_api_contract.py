"""The HTTP contract clients rely on: routes, access, inputs, status codes and success bodies."""

from fleet_rlm import api


def _shape(node, schemas):
    """Reduce a schema to field names and types, so renaming a model is not a contract change."""
    if ref := node.get("$ref"):
        return _shape(schemas[ref.rpartition("/")[2]], schemas)
    if options := node.get("anyOf") or node.get("oneOf"):
        shapes = [_shape(option, schemas) for option in options]
        return " | ".join(shapes) if all(isinstance(s, str) for s in shapes) else {"any": shapes}
    if fields := node.get("properties"):
        required = node.get("required", ())
        return {
            name if name in required else f"{name}?": _shape(field, schemas)
            for name, field in fields.items()
        }
    if "items" in node:
        return [_shape(node["items"], schemas)]
    leaf = {key: value for key, value in node.items() if key not in {"title", "description"}}
    if isinstance(extra := leaf.get("additionalProperties"), dict):
        leaf["additionalProperties"] = _shape(extra, schemas)
    if set(leaf) <= {"type", "format"}:
        return ":".join(leaf.values()) or "any"
    return leaf


def _names(shape):
    """Field names of a request body, including an optional one."""
    options = shape.get("any", [shape])
    return [name for option in options if isinstance(option, dict) for name in option]


def _operation(operation, schemas):
    body = operation.get("requestBody", {}).get("content", {})
    return {
        "authenticated": "security" in operation,
        "parameters": [
            f"{item['in']} {item['name']}{'' if item['required'] else '?'}"
            for item in operation.get("parameters", [])
        ],
        "body": {
            media: _names(_shape(content["schema"], schemas)) for media, content in body.items()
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
