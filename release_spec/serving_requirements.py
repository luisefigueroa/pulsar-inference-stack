"""Public, site-independent defaults and constraints of a verified serving spec.

This projection never joins observations, resolves an overlay or changes identity.
"""
from __future__ import annotations

from . import flare_requirements as fixed
from .catalog_policy import AUTO, AUTO_SWITCHES, OPTION
from .serving import identity_fields

SCHEMA_VERSION = 1
DEFAULT_PORT = 8000
FLARE_ACCESS = {"prepare_option": "--grant-flare-access", "uid": fixed.UID,
                "files": fixed.FILE_ACCESS, "directories": fixed.DIRECTORY_ACCESS}


def ring_pattern(container_env) -> bool:
    """Only one whole NCCL_ALGO=Ring declaration selects a vLLM loop."""
    values = [item.partition("=")[2] for item in container_env or []
              if isinstance(item, str) and item.startswith("NCCL_ALGO=")]
    return len(values) == 1 and values[0].lower() == "ring"


def start_support(spec):
    """Ordinary Start support from the document alone, independent of readiness."""
    if spec.get("schema_version") not in (2, 3):
        return False, "historical_spec"
    if "kv_cache_limit" in spec["recipe"].get("engine", {}):
        return False, "flare_cache_preview"
    if "guard" in spec["recipe"]["container"]:
        return False, "guard_unsupported"
    return True, None


def _declared(value):
    return {"status": "declared", "value": value}


def _unknown(reason):
    return {"status": "unknown", "reason": reason}


def _vllm_defaults(args):
    # Preserve literal engine tokens, including sizes with units. Do not
    # choose a winner for repeated spellings or assume an image default.
    values = {}
    prefix = {"--enable-prefix-caching", "--disable-prefix-caching", "--no-enable-prefix-caching"}
    for index, token in enumerate(args):
        if not token.startswith("--"):
            continue
        name, equals, value = token.partition("=")
        name = name.replace("_", "-")
        following = args[index + 1] if index + 1 < len(args) else None
        if name in AUTO_SWITCHES or name in prefix:
            switch = AUTO if name in AUTO_SWITCHES else "--enable-prefix-caching"
            unexpected = equals or (following is not None and not OPTION.match(following))
            values.setdefault(switch, []).append(None if unexpected else name == switch)
            continue
        value = value if equals else following
        if not value or not value.strip() or OPTION.match(value):
            value = None
        values.setdefault(name, []).append(value)

    def setting(flag):
        tokens = values.get(flag, [])
        if not tokens:
            return _unknown("engine_default")
        if len(tokens) != 1 or tokens[0] is None:
            return _unknown("ambiguous_arguments")
        return _declared(tokens[0])

    # Several distinct dotted options can describe one speculative configuration.
    parts = [setting(name) for name in values
             if name == "--speculative-config" or name.startswith("--speculative-config.")]
    speculative = _unknown("engine_default")
    if parts:
        speculative = (_declared(True) if all(item["status"] == "declared" for item in parts)
                       else _unknown("ambiguous_arguments"))

    return {"context_tokens": setting("--max-model-len"), "concurrency": setting("--max-num-seqs"),
            "cache_bytes_per_gpu": setting("--kv-cache-memory-bytes"),
            "gpu_memory_utilization": setting("--gpu-memory-utilization"),
            "batch_tokens": setting("--max-num-batched-tokens"), "prefix_caching": setting("--enable-prefix-caching"),
            "tool_parser": setting("--tool-call-parser"), "reasoning_parser": setting("--reasoning-parser"),
            "auto_tool_choice": setting(AUTO), "speculative_configured": speculative}


def serving_requirements(spec: dict) -> dict:
    """Describe a verified recipe without claiming any site check passed."""
    identity = identity_fields(spec)
    count = identity["geometry"]["nodes"]
    supported, reason = start_support(spec)
    historical = spec["schema_version"] == 1
    engine = spec.get("recipe", {}).get("engine")
    if engine is not None and engine["name"] != "flare":
        raise ValueError("unsupported serving engine")
    loop = bool(engine) or ring_pattern(identity.get("container_env"))
    placement = {"nodes": count, "cabling": "single" if count == 1 else "loop" if loop else "mesh",
                 "rails_per_link": 0 if count == 1 else 2, "saved_order_required": bool(engine)}
    result = {"schema_version": SCHEMA_VERSION, "status": "declared", "placement": placement,
              "engine": "historical" if historical else "flare" if engine else "vllm",
              "start_supported": supported, "start_unsupported_reason": reason,
              "mutable_controls": [], "defaults": {}, "constraints": {},
              "snapshot_access": None, "authentication": "unknown"}
    if historical:
        result["constraints"] = {"launch_controls": "historical_spec"}
    elif engine:
        from . import flare, launch_settings
        core = engine["core"]
        editable = launch_settings.controls(spec)
        cache = flare.cache_setting(engine)
        result.update(
            preview_controls=sorted(editable),
            authentication="required_rank_zero", snapshot_access=dict(FLARE_ACCESS),
            defaults={"port": _declared(fixed.API_PORT), "served_name": _declared(core["model_id"]),
                      "concurrency": _declared(engine["max_concurrency"]),
                      "cache_limit": _declared(cache.get("tokens", cache["mode"])),
                      "speculative_configured": _declared(engine["mtp_draft_tokens"] > 0),
                      "context_tokens": _unknown("runtime_limit_not_recorded"),
                      "tool_parser": _unknown("signed_deployment"), "reasoning_parser": _unknown("signed_deployment"),
                      "auto_tool_choice": _unknown("signed_deployment")},
            constraints={"launch_controls": "preview_only", "settings": editable,
                         "cache_scope": "shared_tokens", "speculative_decoding": "locked",
                         "max_concurrency": core["max_concurrency"],
                         "context_ceiling_tokens": _unknown("package_limit_not_recorded"),
                         "rendezvous_port": fixed.RENDEZVOUS_PORT, "relay": engine["relay"],
                         "site_checks": [*fixed.FILES, "snapshot_access"],
                         "unsupported": ["batch_tokens", "memory_warning_override", "replace", "pull_image",
                                         "skip_preflight", "memory_estimate", "custom_placement"]})
    else:
        from .launch_settings import controls
        editable = controls(spec)
        result.update(authentication="site_configured", mutable_controls=sorted(editable),
                      defaults={"port": _declared(DEFAULT_PORT), "served_name": _declared(identity["model_id"]),
                                **_vllm_defaults(identity["engine_args"])},
                      constraints={"launch_controls": reason or ("typed_settings" if editable else "ambiguous_arguments"),
                                   "settings": editable,
                                   "speculative_decoding": "reviewed_pair" if "speculative_decoding" in editable else "locked",
                                   "site_overlays": ["port", "served_name"]})
    return result
