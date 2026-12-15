"""Flow ``inputs:`` declarations: parsing, type checks, run-time binding.

Two declaration forms (both under ``inputs:``)::

    inputs:
      code: string                       # short form: required, typed
      table:                             # long form
        type: number                     # string | number | bool (default string)
        default: 1                       # having a default makes it optional
        required: false                  # optional: MUST also give a default (rejected otherwise)
        description: "Table number"

Types: ``string`` (any scalar), ``number`` (int/float or numeric text), ``bool``
(true/false or "true"/"false"). Aliases: str, int, integer, float, boolean.
Values are bound as strings (bool -> "true"/"false").
"""

from __future__ import annotations

_TYPE_ALIASES = {
    "string": "string", "str": "string",
    "number": "number", "int": "number", "integer": "number", "float": "number",
    "bool": "bool", "boolean": "bool",
}
_SPEC_KEYS = frozenset({"type", "default", "required", "description"})


def parse_input_specs(inputs) -> tuple[dict, list[str]]:
    """Normalise ``inputs:`` into {name: {type, required, has_default, default}}."""
    specs: dict = {}
    errors: list[str] = []
    if not inputs:
        return specs, errors
    if not isinstance(inputs, dict):
        return specs, ["flow 'inputs' must be a mapping"]

    for name, raw in inputs.items():
        name = str(name)
        if raw is None or isinstance(raw, str):
            raw = {"type": raw or "string"}
        if not isinstance(raw, dict):
            errors.append(f"input '{name}': must be a type name or a mapping "
                          f"(type/default/required/description)")
            continue
        unknown = sorted(set(raw) - _SPEC_KEYS)
        if unknown:
            errors.append(f"input '{name}': unknown keys {unknown} "
                          f"(valid: {sorted(_SPEC_KEYS)})")
        tname = str(raw.get("type", "string")).strip().lower()
        type_ = _TYPE_ALIASES.get(tname)
        if type_ is None:
            errors.append(f"input '{name}': unknown type '{raw.get('type')}' "
                          f"(valid: string, number, bool)")
            type_ = "string"
        required = raw.get("required", True)
        if not isinstance(required, bool):
            errors.append(f"input '{name}': 'required' must be true or false")
            required = True
        if not required and "default" not in raw:
            errors.append(
                f"input '{name}': optional input (required: false) has no default — "
                f"any ${{{name}}} reference would fail as unresolved_var; "
                f"add a `default:` (e.g. default: \"\") or make it required")
        spec = {"type": type_, "required": required,
                "has_default": "default" in raw, "default": None}
        if spec["has_default"]:
            coerced, err = coerce_input(name, type_, raw["default"])
            if err:
                errors.append(f"input '{name}': default is invalid — {err}")
            spec["default"] = coerced
        specs[name] = spec
    return specs, errors


def coerce_input(name: str, type_: str, value) -> tuple[str | None, str]:
    """Check ``value`` against ``type_``; return (string form, error)."""
    if isinstance(value, (dict, list)):
        return None, f"expected {type_}, got {type(value).__name__}"
    if type_ == "bool":
        if isinstance(value, bool):
            return ("true" if value else "false"), ""
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            return value.strip().lower(), ""
        return None, f"expected bool (true/false), got {value!r}"
    if type_ == "number":
        if isinstance(value, bool):
            return None, f"expected number, got {value!r}"
        if isinstance(value, (int, float)):
            return str(value), ""
        try:
            float(str(value).strip())
        except ValueError:
            return None, f"expected number, got {value!r}"
        return str(value).strip(), ""
    return str(value), ""


def bind_inputs(declared, given: dict | None,
                flow_vars: dict | None = None) -> tuple[dict, list[str]]:
    """Resolve run-time inputs against the declarations.

    Returns (values to merge over vars, errors). Declared inputs get their
    default when not given; a required input that is neither given, defaulted
    nor present in the flow's ``vars:`` is an error naming every missing one.
    Inputs that are not declared pass through unchanged.
    """
    specs, errors = parse_input_specs(declared)
    if errors:
        return {}, errors
    given = dict(given or {})
    flow_vars = flow_vars or {}
    values: dict = {k: v for k, v in given.items() if k not in specs}
    missing: list[str] = []
    for name, spec in specs.items():
        if name in given and given[name] is not None:
            coerced, err = coerce_input(name, spec["type"], given[name])
            if err:
                errors.append(f"input '{name}': {err}")
            else:
                values[name] = coerced
        elif spec["has_default"]:
            values[name] = spec["default"]
        elif name in flow_vars:
            continue  # vars: supplies the value
        elif spec["required"]:
            missing.append(name)
    if missing:
        errors.insert(0, f"missing required input(s): {', '.join(missing)} "
                         f"(pass them in `inputs`, or give them a default)")
    return values, errors
