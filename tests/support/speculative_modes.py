"""Synthetic review assertions for offline tests only."""
from pathlib import Path

from release_spec import serving


def on_spec():
    selected = serving.load_spec(Path(__file__).parents[1] / "fixtures/contracts/spec.json")
    args = [*selected["recipe"]["engine_args"], "--max-model-len", "2048",
            "--speculative-config", '{"method":"mtp","num_speculative_tokens":3}']
    return serving.apply_overrides(selected, {"engine_args": args})


def policy(selected, settings=None):
    from release_spec import launch_settings, speculative_modes
    settings = settings or {}
    on, _ = launch_settings.resolve_execution(selected, settings)
    off = speculative_modes.plain_spec(on)

    def result(spec, digest):
        return {"spec_id": spec["spec_id"], "accuracy": "pass", "stability": "pass",
                "evidence_sha256": digest * 64}

    pair = {"selected_spec_id": selected["spec_id"], "settings": settings,
            "reviewed_on": "2026-07-01", "approved": True,
            "protocol_sha256": "a" * 64, "hardware_sha256": "b" * 64,
            "on": result(on, "c"), "off": result(off, "d")}
    return {"schema_version": 1, "kind": "pulsar-speculative-modes", "pairs": [pair]}
