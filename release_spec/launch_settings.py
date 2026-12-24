"""Resolve typed launch settings against the selected recipe and reviewed mode policy.

A missing setting inherits the exact recipe tokens. A missing parser has no
reviewed choices, so it has no control. An existing parser can be retained or
removed. Automatic tool choice requires a tool parser after all edits.
"""
from __future__ import annotations

import copy
import re

from . import serving
from .catalog_policy import AUTO, AUTO_SWITCHES, OPTION
from .schema import FORBIDDEN_ENGINE_FLAGS, ReleaseSpecError, require_public_string
from .serving import invalid

KIND = "pulsar-launch-settings"
SCHEMA_VERSION = 1

# Integer representation limits, independent of the engine's actual capacity.
MAX_COUNT = 2**31 - 1
MAX_BYTES = 2**63 - 1

# Only this complete pair of published recipes establishes an increase.
# Neither their model name nor their context lengths authorize other recipes.
SHORT_SPEC = "154ea1726af4dd9f4a9e4ef14be4d476d0c7082ff0851b6e5ab19e8921dd8b3f"
LONG_SPEC = "e5957c46d433180640165d888f7543ee31cb81dfb725e93b6259a4c83827dc60"

# Insertion order for settings without an existing argument.
FLAGS = {
    "context_tokens": "--max-model-len",
    "max_concurrency": "--max-num-seqs",
    "batch_tokens": "--max-num-batched-tokens",
    "kv_cache": "--kv-cache-memory-bytes",
    "prefix_caching": "--enable-prefix-caching",
    "tool_parser": "--tool-call-parser",
    "reasoning_parser": "--reasoning-parser",
    "automatic_tool_choice": AUTO,
}
SITE = {"api_port", "served_name"}
PARSERS = {"tool_parser", "reasoning_parser"}
PREFIX_OFF = "--no-enable-prefix-caching"
SWITCHES = {
    "prefix_caching": {FLAGS["prefix_caching"], PREFIX_OFF, "--disable-prefix-caching"},
    "automatic_tool_choice": AUTO_SWITCHES,
    "chunked_prefill": {"--enable-chunked-prefill", "--no-enable-chunked-prefill", "--disable-chunked-prefill"},
}
NAMES = {flag: name for name, flag in FLAGS.items()}
NAMES.update({flag: name for name, flags in SWITCHES.items() for flag in flags})
NAMES.update({"--gpu-memory-utilization": "utilization", "--mamba-cache-mode": "mamba_mode",
              "--num-gpu-blocks-override": "fixed_blocks",
              "--long-prefill-token-threshold": "long_prefill"})


def _read(selected):
    """Record typed defaults and half-open token spans. Do not reserialize unrelated flags."""
    args = selected["recipe"]["engine_args"]
    values, spans = {}, {}
    for i, token in enumerate(args):
        if not token.startswith("--"):
            continue
        flag, inline, value = token.partition("=")
        flag = flag.replace("_", "-")
        if flag == "--":
            invalid("recipe.engine_args", "standalone -- prevents launch settings")
        if flag in FORBIDDEN_ENGINE_FLAGS or flag in {"--master-addr", "--master-port", "--node-rank", "--nnodes"}:
            invalid("recipe.engine_args", f"{flag} conflicts with deployment settings")
        name = NAMES.get(flag)
        if not name:
            continue
        if name in spans:
            invalid("recipe.engine_args", f"duplicate or conflicting {flag}")
        following = args[i + 1] if i + 1 < len(args) else None
        end = i + 1
        if name in SWITCHES:
            if inline or (following is not None and not OPTION.match(following)):
                invalid("recipe.engine_args", f"{flag} takes no value")
            value = flag.startswith("--enable-")
        else:
            if not inline:
                value, end = following, i + 2
            if not value or not value.strip() or value.startswith("-"):
                invalid("recipe.engine_args", f"{flag} requires a value")
            if name in {"context_tokens", "max_concurrency", "batch_tokens", "kv_cache", "long_prefill"}:
                # Do not guess at units or the numeric value of a native default.
                if not re.fullmatch(r"[0-9]{1,19}", value):
                    invalid("recipe.engine_args", f"{flag} has no verified integer value")
                value = int(value)
                if value > (MAX_BYTES if name == "kv_cache" else MAX_COUNT) or (not value and name != "long_prefill"):
                    invalid("recipe.engine_args", f"{flag} is out of range")
                if name == "kv_cache":
                    value = {"mode": "bytes_per_gpu", "bytes": value}
        spans[name] = (i, end)
        values[name] = value
    if "fixed_blocks" in values:
        values.pop("kv_cache", None)
    else:
        values.setdefault("kv_cache", {"mode": "auto"})
    return values, spans


def _supported(selected):
    recipe = selected.get("recipe", {})
    return (selected.get("schema_version") in serving.SUPPORTED_SPEC_SCHEMAS
            and "engine" not in recipe and "guard" not in recipe.get("container", {}))


def defaults(selected: dict) -> dict:
    """Return typed recipe settings. Site defaults belong to the deployment."""
    if "engine" in selected.get("recipe", {}):
        from . import flare
        engine = selected["recipe"]["engine"]
        return {"max_concurrency": engine["max_concurrency"], "kv_cache": flare.cache_setting(engine)}
    if not _supported(selected):
        return {}
    try:
        values, _ = _read(selected)
    except serving.SpecValidationError:
        return {}
    return {key: values[key] for key in FLAGS if key in values}


def _constraints(selected, values):
    def number(maximum):
        return {"type": "integer", "minimum": 1, "maximum": maximum}

    result = {"max_concurrency": number(MAX_COUNT), "batch_tokens": number(MAX_COUNT),
              "api_port": number(65535), "served_name": {"type": "string"}}
    if "fixed_blocks" not in values:
        result["kv_cache"] = {"type": "cache", "modes": ["auto", "bytes_per_gpu"],
                              "minimum": 1, "maximum": MAX_BYTES}
    if "context_tokens" in values:
        context = result["context_tokens"] = number(values["context_tokens"])
        context["minimum"] = max(1, values.get("long_prefill", 0))
        if selected["spec_id"] == SHORT_SPEC:
            context.update(maximum=1048576, reductions_through=values["context_tokens"],
                           reviewed_increase={"context_tokens": 1048576,
                                              "kv_cache": {"mode": "bytes_per_gpu", "bytes": 3544186880}})
    if "mamba_mode" not in values:
        result["prefix_caching"] = {"type": "boolean"}
    for name in ("tool_parser", "reasoning_parser"):
        if name in values:
            result[name] = {"type": "parser", "choices": [values[name]], "can_disable": True}
    if "tool_parser" in values:
        result["automatic_tool_choice"] = {"type": "boolean"}
    return result


def controls(selected: dict, *, edits=None, pairs=None) -> dict:
    """Describe editable fields for a verified selection. Ambiguous recipes stay locked."""
    if "engine" in selected.get("recipe", {}):
        from . import flare
        core = selected["recipe"]["engine"]["core"]
        return {"api_port": {"type": "integer", "minimum": 1, "maximum": 65535},
                "max_concurrency": {"type": "integer", "minimum": 1, "maximum": min(MAX_COUNT, core["max_concurrency"])},
                "kv_cache": {"type": "cache", "modes": list(flare.CACHE_MODES),
                             "minimum": 1, "maximum": flare.MAX_SHARED_TOKENS}}
    if not _supported(selected):
        return {}
    try:
        values, _ = _read(selected)
    except serving.SpecValidationError:
        return {}
    controls = _constraints(selected, values)
    from . import speculative_modes
    if pairs is None:
        pairs = speculative_modes.reviews_for(selected)
    if pairs:
        try:
            other = {k: v for k, v in (edits or {}).items() if k not in SITE and k != "speculative_decoding"}
            effective, _ = resolve_execution(selected, other)
        except ValueError:
            return controls  # Allow the operator to correct a partially edited combination.
        if effective["spec_id"] in pairs:
            controls["speculative_decoding"] = {"type": "mode", "choices": ["on", "off"]}
    return controls


def _number(value, maximum, path):
    if type(value) is not int or not 1 <= value <= maximum:
        invalid(path, f"expected an integer from 1 through {maximum}")


def _validate(name, value, constraint):
    path = "settings." + name
    if constraint["type"] == "integer":
        _number(value, constraint["maximum"], path)
    elif name == "served_name":
        component = r"[A-Za-z0-9][A-Za-z0-9._+-]*"
        if not isinstance(value, str) or not re.fullmatch(rf"{component}(?:/{component})*", value):
            invalid(path, "expected one nonempty public model alias")
        try:
            require_public_string(value, path=path)
        except ReleaseSpecError:
            invalid(path, "expected one public model alias")
    elif name == "kv_cache":
        if not isinstance(value, dict) or value.get("mode") not in constraint["modes"]:
            invalid(path, "expected mode auto or bytes_per_gpu")
        if value["mode"] == "auto":
            serving.closed(value, {"mode"}, path)
        else:
            serving.closed(value, {"mode", "bytes"}, path)
            _number(value["bytes"], MAX_BYTES, path + ".bytes")
    elif name in PARSERS:
        if isinstance(value, dict):
            serving.closed(value, {"enabled"}, path)
            if value["enabled"] is False:
                return
        if value not in constraint["choices"]:
            invalid(path, "retain the selected parser or disable it with {\"enabled\":false}")
    elif type(value) is not bool:
        invalid(path, "expected a boolean")


def _check_combination(values):
    context, batch = values.get("context_tokens"), values.get("batch_tokens")
    if batch and batch < values.get("max_concurrency", 1):
        invalid("settings.batch_tokens", "must be at least max_concurrency")
    if context and batch and values.get("chunked_prefill") is False and batch < context:
        invalid("settings.batch_tokens", "must cover context_tokens when chunked prefill is off")
    if context and context < values.get("long_prefill", 0):
        invalid("settings.context_tokens", "below --long-prefill-token-threshold")
    if values.get("automatic_tool_choice") and not isinstance(values.get("tool_parser"), str):
        invalid("settings.automatic_tool_choice", "requires a tool parser")


def _tokens(name, value):
    flag = FLAGS[name]
    if name == "kv_cache":
        return [] if value["mode"] == "auto" else [flag, str(value["bytes"])]
    if name in PARSERS:
        return [] if isinstance(value, dict) else [flag, value]
    if name == "prefix_caching":
        return [flag if value else PREFIX_OFF]
    if name == "automatic_tool_choice":
        # Disable by removing the opt-in. Repeating an existing negative
        # switch never reaches this rewrite and preserves its spelling.
        return [flag] if value else []
    return [flag, str(value)]


def resolve(selected: dict, document: dict) -> tuple[dict, dict]:
    """Return a canonical effective spec and only the site fields supplied by the caller."""
    effective, site, _, _ = resolve_review(selected, document)
    return effective, site


def resolve_review(selected, document):
    """Use one policy snapshot for the resolved mode, choices and review ID."""
    selected = serving.verify_spec(selected)
    serving.closed(document, {"kind", "schema_version", "selected_spec_id", "settings"}, "launch_settings")
    if (document["kind"] != KIND or type(document["schema_version"]) is not int
            or document["schema_version"] != SCHEMA_VERSION):
        invalid("launch_settings", "expected pulsar-launch-settings schema 1")
    if document["selected_spec_id"] != selected["spec_id"]:
        invalid("selected_spec_id", "does not match the selected spec")
    edits = document["settings"]
    if not isinstance(edits, dict):
        invalid("settings", "expected an object")
    mode = edits.get("speculative_decoding")
    if "speculative_decoding" in edits:
        serving.choice(mode, ("on", "off"), "settings.speculative_decoding")
        edits = {k: v for k, v in edits.items() if k != "speculative_decoding"}
    effective, site = resolve_execution(selected, edits) if edits else (selected, {})
    from . import speculative_modes
    pairs = speculative_modes.reviews_for(selected)
    pair = pairs.get(effective["spec_id"])
    if mode is not None:
        if not pair:
            invalid("settings.speculative_decoding", "speculative decoding is locked. No reviewed pair matches "
                    "these execution settings. Restore the original mode or undo the other edits.")
        if mode == "off":
            effective = speculative_modes.plain_spec(effective)
            if effective["spec_id"] != pair[0]:
                invalid("settings.speculative_decoding", "the plain recipe differs from its review")
    return effective, site, pairs, pair[1] if pair else None


def _resolve_flare(selected, edits):
    from . import flare
    constraints = controls(selected)
    for key, value in edits.items():
        if key == "context_tokens":
            invalid("settings.context_tokens", "Flare has a shared cache and cannot set a per-request context")
        if key not in constraints:
            invalid("settings." + key, "unsupported Flare setting")
        if key == "kv_cache":
            flare.validate_cache(value, "settings.kv_cache")
        elif key == "api_port":
            flare.validate_api_port(value)
        else:
            _validate(key, value, constraints[key])
    site = {"api_port": edits["api_port"]} if "api_port" in edits else {}
    effective = copy.deepcopy(selected)
    engine = effective["recipe"]["engine"]
    if "max_concurrency" in edits:
        engine["max_concurrency"] = edits["max_concurrency"]
    if "kv_cache" in edits:
        cache = edits["kv_cache"]
        if cache["mode"] == "memory":
            engine.pop("kv_cache_limit", None)
        else:
            engine["kv_cache_limit"] = {"schema_version": flare.CACHE_SCHEMA_VERSION, **cache}
    if effective == selected:
        return selected, site
    effective.update(spec_id=serving.spec_id(effective["recipe"]), state="candidate", review=None)
    return serving.verify_spec(effective), site


def resolve_execution(selected, edits):
    """Derive the on-side recipe without consulting policy, also used to validate pairs."""
    if "engine" in selected["recipe"]:
        return _resolve_flare(selected, edits)
    if not _supported(selected):
        invalid("settings", "launch edits are unavailable for guarded recipes")

    values, spans = _read(selected)
    constraints = _constraints(selected, values)
    for name, value in edits.items():
        if name not in constraints:
            if name in ("prefix_caching", "automatic_tool_choice") and type(value) is bool and value is values.get(name):
                continue
            if name == "context_tokens":
                invalid("settings.context_tokens", "no verified context limit for this recipe")
            if name == "kv_cache":
                invalid("settings.kv_cache", "locked by --num-gpu-blocks-override")
            invalid("settings." + name, "unknown or unsupported setting for this recipe")
        _validate(name, value, constraints[name])
    _check_combination({**values, **edits})

    args = list(selected["recipe"]["engine_args"])
    replacements = []
    for name in FLAGS:
        if name in edits and edits[name] != values.get(name):
            tokens = _tokens(name, edits[name])
            if name in spans:
                replacements.append((*spans[name], tokens))
            else:
                args.extend(tokens)
    for start, end, tokens in sorted(replacements, reverse=True):
        args[start:end] = tokens
    effective = serving.apply_overrides(selected, {"engine_args": args})
    if ("context_tokens" in edits and edits["context_tokens"] > values["context_tokens"]
            and effective["spec_id"] != LONG_SPEC):
        invalid("settings.context_tokens", "only the reviewed increase to 1048576 tokens with 3544186880 cache bytes "
                "per GPU and unchanged scheduler and parser settings is available")
    return effective, {key: value for key, value in edits.items() if key in SITE}
