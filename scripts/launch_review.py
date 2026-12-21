"""One launch review for Start, its child launchers and the Serve menu."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from release_spec import flare, flare_requirements, launch_settings as launch, serving, speculative_modes
from release_spec.normalize import canonical_json_digest

POLICY_VERSION = 2


def site_entry(selected, repo):
    from scripts.release_consumer import load_overlay, overlay_for_spec, OVERLAY_FILENAME
    path = os.environ.get("PULSAR_OVERLAY_PATH") or Path(repo) / OVERLAY_FILENAME
    return overlay_for_spec(load_overlay(path), selected)


def resolved_profile(selected, document, entry):
    """Edit only the two deployment fields after resolving the selected overlay."""
    effective, changes, _, _ = _resolution(selected, document)
    return effective, _deployment(selected, changes, entry)


def _resolution(selected, document):
    edits = document.get("settings") if isinstance(document, dict) else None
    if "engine" in selected["recipe"] and isinstance(edits, dict) and "speculative_decoding" in edits:
        raise ValueError("Flare speculative decoding is fixed for this adapter")
    return launch.resolve_review(selected, document)


def _deployment(selected, changes, entry):
    if "engine" in selected["recipe"]:
        if entry.get("served_name") != selected["recipe"]["engine"]["core"]["model_id"] or entry.get("placement"):
            raise ValueError("Flare requires the core model name and saved ring order")
        flare.validate_api_port(entry.get("port"))
    bound = {**entry, "port": changes.get("api_port", entry["port"]),
             "served_name": changes.get("served_name", entry["served_name"])}
    return bound


def _site_binding(selected, entry):
    if "engine" not in selected["recipe"]:
        return entry
    # Only the digest leaves the controller. The key is never read here.
    return {**entry, "flare_dir": flare_requirements.site_directory(os.environ.get("PULSAR_FLARE_DIR"))}


def site_digest(selected, entry):
    _deployment(selected, {}, entry)
    return canonical_json_digest(_site_binding(selected, entry))


def profile_id(selected, effective, entry):
    # Detect changes between shell profile loads, including a new image source
    # or an overlay masked by a one-launch edit.
    return canonical_json_digest([selected["spec_id"], selected["source"], effective["spec_id"], entry])


def defaults(selected, entry, *, pairs=None):
    if "engine" in selected["recipe"]:
        pairs = {}
    if pairs is None:
        pairs = speculative_modes.reviews_for(selected)
    return {**launch.defaults(selected), "api_port": entry["port"], "served_name": entry["served_name"],
            **({"speculative_decoding": "on"} if pairs else {})}


def review(selected, document, entry, topology_id, ordered_ids, master_port=29500, *, api_auth=False):
    return review_profile(selected, document, entry, topology_id, ordered_ids, master_port, api_auth=api_auth)[2]


def review_profile(selected, document, entry, topology_id, ordered_ids, master_port=29500, *, api_auth=False):
    """Resolve once for the host probe and its review. Observations stay outside the digest."""
    effective, site, pairs, digest = _resolution(selected, document)
    is_flare = "engine" in selected["recipe"]
    if is_flare:
        if master_port != flare_requirements.RENDEZVOUS_PORT:
            raise ValueError("Flare requires the fixed rendezvous port")
        api_auth, pairs, digest = True, {}, None
    bound = _deployment(selected, site, entry)
    count = selected["recipe"]["geometry"]["nodes"]
    if (not topology_id or len(ordered_ids) != count or not all(ordered_ids)
            or len(set(ordered_ids)) != count):
        raise ValueError("launch settings require all serving machines in role order")
    if count > 1 and bound["port"] == master_port:
        raise ValueError("settings.api_port conflicts with the cluster rendezvous port")
    base = defaults(selected, entry, pairs=pairs)
    resolved = {**base, **document["settings"]}
    changes = sorted(key for key in document["settings"] if base.get(key) != resolved[key])
    info = {"schema_version": 1, "policy_version": POLICY_VERSION,
            "selected_spec_id": selected["spec_id"], "effective_spec_id": effective["spec_id"],
            "launch_defaults": base, "resolved": resolved, "changed_fields": changes,
            "launch_controls": launch.controls(selected, edits=document["settings"], pairs=pairs),
            "speculative_decoding": "reviewed_pair" if digest else "locked",
            "mode_review_sha256": digest,
            "capacity": "unverified", "api_auth": api_auth}
    return effective, bound, {**info, "settings_id": canonical_json_digest({
        "review": info, "settings": document, "source": selected["source"],
        "site": _site_binding(selected, entry), "topology_id": topology_id, "ordered_ids": ordered_ids,
        "master_port": master_port, "mode_review": digest})}


def reviewed_environment(selected, topology_id, ordered_ids, port, alias, master_port, *, initial=False):
    """Reconfirm the review before checks and again when freezing the launch plan."""
    document = json.loads(os.environ["_PULSAR_SETTINGS_JSON"])
    entry = site_entry(selected, Path(__file__).resolve().parents[1])
    auth = bool(os.environ.get("VLLM_API_KEY") or os.environ.get("API_KEY"))
    result = review(selected, document, entry, topology_id, ordered_ids, master_port, api_auth=auth)
    expected = os.environ.get("_PULSAR_SETTINGS_ID")
    if (not expected and not initial) or (expected and result["settings_id"] != expected):
        raise ValueError("settings_id no longer matches. Repeat the launch review.")
    if (result["effective_spec_id"] != os.environ["PULSAR_EFFECTIVE_SPEC_ID"]
            or port != result["resolved"]["api_port"] or alias != result["resolved"]["served_name"]
            or profile_id(selected, {"spec_id": result["effective_spec_id"]}, entry)
            != os.environ["_PULSAR_SETTINGS_PROFILE"]):
        raise ValueError("selected recipe or deployment changed. Repeat the launch review.")
    return result


def lines(result, *, brief=False):
    """Render the same units and edited choices on both review screens."""
    from scripts.settings_menu import LABELS, display, label
    modified = result["effective_spec_id"] != result["selected_spec_id"]
    flare = "shared_tokens" in result["launch_controls"].get("kv_cache", {}).get("modes", ())
    if flare:
        yield "The cache is shared across requests and includes draft storage. Per-request capacity is unverified."
    if brief:
        yield f"Effective spec {result['effective_spec_id'][:12]} · Review {result['settings_id'][:12]}"
        for key in result["changed_fields"]:
            yield f"{label(key, result['resolved'][key])}  {display(key, result['resolved'][key])}"
        if modified:
            yield "Modified recipe. Cache capacity unverified. Catalog results cover the default."
        return
    yield "Launch settings · " + ("modified recipe" if modified else "selected recipe")
    yield f"Selected spec  {result['selected_spec_id']}"
    yield "API key required" if result["api_auth"] else "No API key required"
    for name in LABELS:
        if name not in result["resolved"]:
            continue
        current = display(name, result["resolved"][name])
        if name in result["changed_fields"]:
            prior = display(name, result["launch_defaults"].get(name))
            current = f"{prior} → {current}"
        yield f"{label(name, result['resolved'][name])}  {current}"
    if flare:
        yield "The package fixes the model name and parser settings. Speculative decoding is locked."
    elif result.get("mode_review_sha256"):
        yield "Speculative decoding uses reviewed settings. The algorithm is fixed."
    else:
        yield "Speculative decoding is locked. No paired review matches these settings."
    if not flare:
        yield "Cache capacity is unverified. Start checks memory again."
    if modified:
        yield "Catalog measurements describe the selected recipe only."
    yield f"Effective spec  {result['effective_spec_id']}"
    yield f"Settings ID  {result['settings_id']}"


def replacement_owner(metadata, root, selected, topology, port, field, nodes):
    """Match a busy port to the active plan and its exact head container."""
    from model_library.state import Store, checked_id
    from scripts.container_runtime import rank_spec, service_identifier
    from scripts.service_state import locate

    service = service_identifier(selected, topology, nodes)
    plan = locate(Store(root), service_id=service)
    labels = metadata["labels"]
    name = plan["container_name"]
    if (field not in ("port", "master_port") or plan[field] != port
            or (field == "master_port" and len(nodes) < 2)
            or plan["service_id"] != service or metadata["name"] not in (name, "/" + name)
            or not isinstance(labels, dict)
            or any(labels.get(k) != v for k, v in rank_spec(plan, 0)["labels"].items())):
        raise ValueError("busy port does not match the recorded service")
    return checked_id(metadata["id"])


def load_settings(path):
    document = serving.load_json(path)
    if not isinstance(document, dict):
        raise ValueError("expected a launch settings object")
    if len(json.dumps(document, separators=(",", ":"), allow_nan=False)) > 65536:
        raise ValueError("launch settings exceed 64 KiB of compact JSON")
    return document


def main(args):
    if args[0] == "replacement-owner":
        print(replacement_owner(json.load(sys.stdin), args[1], args[2], args[3], int(args[4]), args[5], args[6:]))
        return
    if args[0] == "freeze":
        print(json.dumps(load_settings(args[1]), separators=(",", ":"), allow_nan=False))
        return
    if args[0] == "bind":
        selected = serving.load_spec(args[1])
        result = reviewed_environment(selected, args[2], args[6:], int(args[3]), args[4], int(args[5]), initial=True)
        if path := os.environ.get("_PULSAR_REVIEW_RESULT"):
            Path(path).write_text(json.dumps(result))
        else:
            from scripts.terminal_format import TerminalWriter
            out = TerminalWriter(stream=sys.stderr)
            for line in lines(result):
                out.emit(line)
        print(result["settings_id"])
        return
    raise ValueError("unknown launch review operation")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit(str(exc)) from exc
