"""Keep catalog decoding fixed except for an exactly reviewed plain recipe.

Call with verified selected and effective specs. Historical plan validation
must stay independent of the current catalog.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

from . import serving
from .catalog_policy import OPTION
from .immutable_io import parse_strict_json

_CONFIG = "--speculative-config"
# Also protect older individual options, negations and their environment
# equivalents. A file argument can introduce options outside the recipe.
_DECODING = re.compile(
    r"(?:^|[-.])(?:specul|spec(?:-|$)|draft(?:-|$)|mtp(?:-|$)|ngram(?:-|$)|"
    r"num-lookahead|typical-acceptance|rejection-sampl|adaptive-verification|num-nextn-predict)"
)
_INDIRECT = {"--config-file", "--config-path", "--vllm-config", "-sc"}
_LOCKED = "speculative decoding is locked for this catalog spec. Keep the selected decoding settings."


def _reject():
    serving.invalid("recipe.engine_args", _LOCKED)


def _value(text: str):
    """Dotted arguments can carry literal names as well as JSON values."""
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_:/.-]*", text) and text not in ("true", "false", "null"):
        return text
    return parse_strict_json(text.encode(), label="speculative configuration")


def _indirect(value):
    if isinstance(value, dict):
        return any(_DECODING.search(key.lower().replace("_", "-")) or _indirect(item)
                   for key, item in value.items())
    if isinstance(value, list):
        return any(_indirect(item) for item in value)
    return False


def _configuration(args: list[str], *, consumed=None) -> str:
    """Compare a JSON object or distinct dotted fields, without editing argv."""
    config = None
    fields = set()
    for index, token in enumerate(args):
        if not token.startswith("-"):
            continue
        name, equals, inline = token.partition("=")
        root, dot, suffix = name.partition(".")
        root = root.replace("_", "-")
        if root != _CONFIG:
            option = name.replace("_", "-").lower()
            raw = inline if equals else (args[index + 1] if index + 1 < len(args) else "")
            if raw.lstrip().startswith(("{", "[")) and _indirect(_value(raw)):
                _reject()
            if (root in _INDIRECT or _CONFIG.startswith(root) or "--config".startswith(root)
                    or (root.startswith("-c") and not root.startswith("-cc"))
                    or _DECODING.search(option)):
                _reject()
            continue
        following = args[index + 1] if index + 1 < len(args) else None
        value = inline if equals else following
        if not value or not value.strip() or OPTION.match(value):
            _reject()
        if consumed is not None:
            consumed.add(index)
            if not equals:
                consumed.add(index + 1)
        if not dot:
            if config is not None:
                _reject()
            config = parse_strict_json(value.encode(), label="speculative configuration")
            if not isinstance(config, dict):
                _reject()
            continue
        if config is not None and not fields:
            _reject()  # JSON and dotted forms cannot be mixed.
        if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", suffix, re.ASCII):
            _reject()
        if config is None:
            config = {}
        # A parent assignment and a nested assignment would require choosing
        # merge semantics. Only allow independent leaves.
        parts = suffix.split(".")
        current = config
        for depth, key in enumerate(parts[:-1], 1):
            if ".".join(parts[:depth]) in fields:
                _reject()
            current = current.setdefault(key, {})
        if parts[-1] in current:
            _reject()
        current[parts[-1]] = _value(value)
        fields.add(suffix)
    # Distinguish absence from {}, and true from 1, even in nested objects.
    return json.dumps(config, sort_keys=True, allow_nan=False)


def _environment(recipe: dict) -> list[str]:
    return [item for item in recipe["container_env"]
            if _DECODING.search(item.partition("=")[0].lower().replace("_", "-"))]


def plain_arguments(recipe: dict) -> list[str]:
    """Remove exactly the same validated option spans that the override lock compares."""
    args = recipe["engine_args"]
    consumed = set()
    config = json.loads(_configuration(args, consumed=consumed))
    if not config or _environment(recipe) or "--" in args:
        serving.invalid("recipe.engine_args", "no unambiguous speculative configuration to disable")
    if recipe.get("required_snapshots"):
        serving.invalid("recipe.required_snapshots", "disabling speculation would orphan a named snapshot")
    return [value for index, value in enumerate(args) if index not in consumed]


def check_decoding(selected: dict, effective: dict, catalog_root: Path) -> str | None:
    """A catalog spec remains locked when selected through a private file."""
    if selected["spec_id"] == effective["spec_id"]:
        return
    # A verified ID binds the entire recipe. Never use the source path or
    # metadata to infer membership, or treat an unreadable entry as private.
    try:
        (Path(catalog_root) / f'{selected["spec_id"]}.json').lstat()
    except FileNotFoundError:
        return
    except OSError:
        serving.invalid("selected_spec_id", "cannot check catalog membership for speculative decoding")

    before, after = selected["recipe"], effective["recipe"]
    for key in ("model", "required_snapshots"):
        if before.get(key) != after.get(key):
            serving.invalid("recipe." + key, _LOCKED)
    if "engine" in before or "engine" in after:
        for key in ("core", "mtp_draft_tokens", "adaptive_verification_alpha"):
            if before.get("engine", {}).get(key) != after.get("engine", {}).get(key):
                from .speculative_modes import alternate_digest
                return alternate_digest(selected, effective)
        return
    if _environment(before) != _environment(after):
        serving.invalid("recipe.container_env", _LOCKED)
    if before["engine_args"] == after["engine_args"]:
        return
    try:
        changed = _configuration(before["engine_args"]) != _configuration(after["engine_args"])
    except (ValueError, RecursionError):
        _reject()
    if changed:
        from .speculative_modes import alternate_digest
        return alternate_digest(selected, effective)
