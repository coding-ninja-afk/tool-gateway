from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012


def validator(schema):
    # An empty registry has no remote retrieval callback.
    return Draft202012Validator(schema, registry=Registry())


def constraint_message(issue, prefix):
    path = prefix + issue.json_path[1:]
    if issue.validator == "required":
        missing = next(name for name in issue.validator_value if name not in issue.instance)
        path += f".{missing}"
    return f"{path}: {issue.validator}"


def check_schema(schema):
    try:
        Draft202012Validator.check_schema(schema)
        resolver = Registry().resolver_with_root(DRAFT202012.create_resource(schema))
        check_references(schema, resolver)
    except SchemaError as exc:
        raise ValueError(constraint_message(exc, "schema")) from exc
    except Unresolvable as exc:
        raise ValueError("Unresolved local schema reference") from exc
    return schema


def check_references(node, resolver):
    if isinstance(node, list):
        for item in node:
            check_references(item, resolver)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key in ("$ref", "$dynamicRef", "$recursiveRef") and isinstance(value, str):
                if not value.startswith("#"):
                    raise ValueError("External schema references are not allowed")
                target = resolver.lookup(value).contents
                if not isinstance(target, (dict, bool)):
                    raise ValueError("Reference must point to a schema")
            else:
                check_references(value, resolver)
