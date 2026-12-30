"""Function parameter schemas. No retrieval, even for a reference in an unused branch."""

from __future__ import annotations

from typing import Any

from .errors import ProviderError


def _invalid(reason: str) -> ProviderError:
    return ProviderError("invalid_tool_schema", f"Invalid tool parameters: {reason}.", 400)


def _check_strict(part: dict | bool) -> None:
    if part is False:
        return
    # An untyped schema like {} admits objects and arrays even without properties or items.
    # Branches and reference targets are themselves checked by the resource walk.
    if part is True or not part.keys() & {"type", "const", "enum", "$ref", "allOf", "anyOf", "oneOf"}:
        raise _invalid("strict values require a type, fixed value, local reference or constrained branches")
    kind = part.get("type")
    kinds = kind if isinstance(kind, list) else [kind]
    if "object" in kinds or "properties" in part:
        if part.get("additionalProperties") is not False or "patternProperties" in part:
            raise _invalid("strict objects require additionalProperties: false and fixed properties")
        if set(part.get("required", [])) != part.get("properties", {}).keys():
            raise _invalid("strict objects must require all their properties")
    if "array" in kinds and ("items" not in part or isinstance(part["items"], list) and "additionalItems" not in part):
        raise _invalid("strict arrays require a schema for every item")


def _check_resources(root, registry, strict: bool) -> None:
    # Walk schemas, not arbitrary JSON: properties named '$ref' and examples are data.
    resolver = registry.resolver_with_root(root)
    resources = [root]
    refs = []
    for resource in resources:
        part = resource.contents
        if strict:
            _check_strict(part)
        if isinstance(part, bool):
            continue
        if resource is not root and ("$id" in part or "$schema" in part):
            raise _invalid("nested schema resources are not supported")
        for key in ("$ref", "$dynamicRef", "$recursiveRef"):
            if key in part:
                ref = part[key]
                if not isinstance(ref, str) or not ref.startswith("#"):
                    raise _invalid("only local schema references are supported")
                refs.append(ref)
        resources.extend(resource.subresources())
    targets = {id(resource.contents) for resource in resources}
    for ref in refs:
        try:
            target = resolver.lookup(ref).contents
        except Exception:
            raise _invalid("unresolved local schema reference") from None
        if id(target) not in targets:
            raise _invalid("reference does not point to a schema")


def compile_schema(schema: dict, strict: bool) -> Any:
    # The tray can update an existing installation with --no-deps. Plain chat still works.
    try:
        from jsonschema import Draft7Validator, Draft201909Validator, Draft202012Validator
        from jsonschema.validators import validator_for
        from referencing import Registry
        from referencing.jsonschema import specification_with
    except ImportError:
        raise ProviderError("tool_validation_unavailable", "Install jsonschema>=4.23 and referencing>=0.35 "
                            "to validate function tools.", 503) from None

    if not isinstance(schema, dict) or schema.get("type", "object") != "object":
        raise _invalid("expected a JSON Schema for an object")
    try:
        cls = validator_for(schema, default=None) if "$schema" in schema else Draft202012Validator
        if cls not in (Draft7Validator, Draft201909Validator, Draft202012Validator):
            raise _invalid("expected draft 7, 2019-09 or 2020-12")
        cls.check_schema(schema)
        registry = Registry()
        spec = specification_with(cls.META_SCHEMA["$id"])
        _check_resources(spec.create_resource(schema), registry, strict)
        return cls(schema, registry=registry, format_checker=cls.FORMAT_CHECKER)
    except ProviderError:
        raise
    except Exception:
        # The library's error includes the schema and can contain private examples.
        raise _invalid("malformed JSON Schema") from None


def check_arguments(validator, arguments: dict) -> None:
    try:
        valid = validator.is_valid(arguments)
    except Exception:
        raise _invalid("cannot evaluate the schema or its references") from None
    if not valid:
        raise ProviderError("invalid_tool_arguments", "Tool arguments do not match the declared JSON Schema.")
