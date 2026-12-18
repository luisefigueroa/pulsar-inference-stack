"""Verify public assertions for exactly two effective recipes per reviewed configuration.

Only the installed Stack policy can enable a switch. A catalog search path or
an input settings document can never supply an approval. Historical plans
carry their own identities and never need to read this file.
"""
from __future__ import annotations

import copy
from datetime import date
from pathlib import Path
import stat

from . import serving
from .catalog_removals import LEDGER_PATH, parse_removals
from .decoding_lock import plain_arguments
from .normalize import canonical_json_digest
from .schema import require_sha256_hex

ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = "policy/speculative-modes.json"
KIND = "pulsar-speculative-modes"


def plain_spec(on):
    """Derive plain decoding from a verified on recipe. This grants no permission."""
    recipe = on["recipe"]
    if recipe["container"].get("guard"):
        serving.invalid("recipe.container", "guarded recipes cannot switch speculative decoding")
    if "engine" not in recipe:
        # A readable legacy recipe may still refer to an unbound checkpoint.
        serving.snapshot_engine_args(recipe)
        return serving.apply_overrides(on, {"engine_args": plain_arguments(recipe)})

    # Flare freeze verifies every declared graph on every rank. Keep the signed
    # core intact. Schema 7 launch plans still require the exact selected spec.
    off = copy.deepcopy(on)
    engine = off["recipe"]["engine"]
    if not engine["mtp_draft_tokens"] or 0 not in engine["core"]["supported_draft_tokens"]:
        serving.invalid("recipe.engine", "need speculative and plain decode graphs on all ranks")
    engine.update(mtp_draft_tokens=0, adaptive_verification_alpha=None)
    off.update(spec_id=serving.spec_id(off["recipe"]), state="candidate", review=None)
    return serving.verify_spec(off)


def _result(outcome, spec, path):
    serving.closed(outcome, {"spec_id", "accuracy", "stability", "evidence_sha256"}, path)
    if outcome["spec_id"] != spec["spec_id"]:
        serving.invalid(path, "result does not match the exact effective spec ID")
    if outcome["accuracy"] != "pass" or outcome["stability"] != "pass":
        serving.invalid(path, "accuracy and stability must both pass")
    require_sha256_hex(outcome["evidence_sha256"], path=path + ".evidence_sha256")


def validate_policy(document, load_selected):
    """Reconstruct both IDs from the same catalog view as the policy."""
    from .launch_settings import SITE, resolve_execution
    serving.closed(document, {"schema_version", "kind", "pairs"}, POLICY_PATH)
    if (type(document["schema_version"]) is not int or document["schema_version"] != 1
            or document["kind"] != KIND or not isinstance(document["pairs"], list)):
        serving.invalid(POLICY_PATH, "expected pulsar-speculative-modes schema 1 with a pairs array")
    result = {}
    for index, pair in enumerate(document["pairs"]):
        path = f"{POLICY_PATH}.pairs[{index}]"
        serving.closed(pair, {"selected_spec_id", "settings", "reviewed_on", "approved",
                              "protocol_sha256", "hardware_sha256", "on", "off"}, path)
        sid = require_sha256_hex(pair["selected_spec_id"], path=path + ".selected_spec_id")
        if pair["approved"] is not True:
            serving.invalid(path, "both modes require explicit approval")
        reviewed = pair["reviewed_on"]
        if not isinstance(reviewed, str) or date.fromisoformat(reviewed).isoformat() != reviewed:
            serving.invalid(path, "expected review date YYYY-MM-DD")
        for key in ("protocol_sha256", "hardware_sha256"):
            require_sha256_hex(pair[key], path=path + "." + key)
        settings = pair["settings"]
        if not isinstance(settings, dict) or (SITE | {"speculative_decoding"}).intersection(settings):
            serving.invalid(path, "expected execution settings without site or mode edits")
        selected = load_selected(sid)
        if selected["spec_id"] != sid or selected["schema_version"] not in serving.SUPPORTED_SPEC_SCHEMAS:
            serving.invalid(path, "selected spec does not match the catalog")
        on, _ = resolve_execution(selected, settings)
        off = plain_spec(on)
        _result(pair["on"], on, path + ".on")
        _result(pair["off"], off, path + ".off")
        pairs = result.setdefault(sid, {})
        if on["spec_id"] in pairs:
            serving.invalid(path, "duplicate speculative mode pair")
        pairs[on["spec_id"]] = (off["spec_id"], canonical_json_digest(pair))
    return result


def check_policy(root):
    """A missing file supplies no pairs. Reject malformed or redirected policy data."""
    root = Path(root)
    path = root / POLICY_PATH
    try:
        if not stat.S_ISDIR(path.parent.lstat().st_mode):
            serving.invalid(POLICY_PATH, "policy must be a directory")
        if not stat.S_ISREG(path.lstat().st_mode):
            serving.invalid(POLICY_PATH, "policy must be a regular file")
    except FileNotFoundError:
        return {}
    document = serving.load_json(path)
    ledger = root / LEDGER_PATH
    try:
        ledger.lstat()
    except FileNotFoundError:
        removed = {}
    else:
        removed = parse_removals(serving.load_bytes(ledger))

    def load_selected(sid):
        if sid in removed:
            serving.invalid(POLICY_PATH, "selection is recorded as removed")
        return serving.load_spec(root / "releases" / (sid + ".json"))

    return validate_policy(document, load_selected)


def reviews_for(selected):
    """Return on ID -> (off ID, review digest). A broken policy grants no edits."""
    try:
        return check_policy(ROOT).get(selected["spec_id"], {})
    except (OSError, ValueError, RecursionError):
        # Catalog verification reports the fault. Keep the unmodified service usable.
        return {}


def alternate_digest(selected, effective):
    """Only the exact derived plain recipe can change a catalog configuration."""
    for off_id, digest in reviews_for(selected).values():
        if effective["spec_id"] == off_id:
            return digest
    serving.invalid("recipe", "speculative decoding is locked. No paired review matches this effective recipe.")
