"""Synthetic catalog selections, legacy overrides and final effective recipes."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from release_spec import flare, serving
from release_spec.decoding_lock import check_decoding
from tests.test_flare_plan import inputs

FIXTURES = Path(__file__).parent / "fixtures/contracts"
CONFIG = "--speculative-config"
MTP = [CONFIG, '{"method":"mtp","num_speculative_tokens":3}']


def vllm(*args):
    spec = serving.load_spec(FIXTURES / "spec.json")
    return serving.apply_overrides(spec, {"engine_args": [*spec["recipe"]["engine_args"], *args]})


class DecodingLock(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.catalog = Path(temp.name)

    def publish(self, spec):
        path = self.catalog / (spec["spec_id"] + ".json")
        path.write_text(json.dumps(spec))
        return spec

    def locked(self, selected, effective):
        with self.assertRaisesRegex(serving.SpecValidationError, "speculative decoding"):
            check_decoding(selected, effective, self.catalog)

    def test_membership_uses_selected_id_even_from_another_path(self):
        selected, changed = vllm(*MTP), self.publish(vllm())
        check_decoding(selected, changed, self.catalog)
        self.publish(selected)
        private = self.catalog / "copy.json"
        private.write_text(json.dumps(dict(selected, state="candidate")))
        self.locked(serving.load_spec(private), changed)
        self.locked(changed, selected)

    def test_membership_uncertainty_cannot_unlock_decoding(self):
        selected, effective = vllm(), vllm(*MTP)
        with patch.object(Path, "lstat", side_effect=PermissionError):
            self.locked(selected, effective)
        (self.catalog / (selected["spec_id"] + ".json")).symlink_to("missing")
        self.locked(selected, effective)

    def test_legacy_overrides_can_keep_the_configuration(self):
        selected = self.publish(vllm(*MTP))
        original = copy.deepcopy(selected)
        check_decoding(selected, selected, self.catalog)
        for args in (
            MTP,
            ["--speculative_config", '{ "num_speculative_tokens": 3, "method": "mtp" }'],
            ["--speculative_config.method", "mtp", "--speculative-config.num_speculative_tokens", "3"],
            ["--speculative_config.num_speculative_tokens=3", "--speculative-config.method", "mtp"],
        ):
            with self.subTest(args=args):
                effective = serving.apply_overrides(selected, {
                    "engine_args": ["--gpu-memory-utilization", "0.7", *args, "--max-num-seqs", "4"],
                    "container_env": ["VLLM_LOGGING_LEVEL=DEBUG"], "container": {"cpu_limit_nanos": 1000000000},
                })
                check_decoding(selected, effective, self.catalog)
        self.assertEqual(selected, original)

    def test_type_and_nested_fields_matter(self):
        config = {"method": "mtp", "num_speculative_tokens": 1, "verify": {"enabled": False}}
        selected = self.publish(vllm(CONFIG, json.dumps(config)))
        dotted = ["--speculative_config.method", "mtp", "--speculative_config.num_speculative_tokens", "1",
                  "--speculative_config.verify.enabled", "false"]
        check_decoding(selected, vllm(*dotted), self.catalog)
        for key, value in (("method", "ngram"), ("verify", {"enabled": 0}), ("verify", {}),
                           ("num_speculative_tokens", True), ("num_speculative_tokens", "1"),
                           ("num_speculative_tokens", 1.0), ("draft_sample_method", "probabilistic")):
            with self.subTest(key=key, value=value):
                self.locked(selected, vllm(CONFIG, json.dumps({**config, key: value})))
        self.locked(selected, vllm(*dotted[:-1], "true"))

    def test_absence_is_distinct_from_an_empty_or_implicit_configuration(self):
        selected = self.publish(vllm())
        for args in ([CONFIG, "{}"], ["--speculative_config", "null"], ["--speculative_config.method=mtp"],
                     ['--speculative_config={"method":"mtp"}'], ["--speculative_config.method", "mtp"]):
            with self.subTest(args=args):
                self.locked(selected, vllm(*args))

    def test_rejects_ambiguous_aliases_merges_and_truncation(self):
        selected = self.publish(vllm(*MTP))
        for args in (
            [*MTP, "--speculative_config", MTP[1]],
            [*MTP, "--speculative_config.method", "mtp"],
            [CONFIG, '{"method":"other","method":"mtp","num_speculative_tokens":3}'],
            ["--speculative_config.method", "other", "--speculative-config.method", "mtp",
             "--speculative_config.num_speculative_tokens", "3"],
            ["--speculative_config.method", "mtp", "--speculative-config.num-speculative-tokens", "4",
             "--speculative_config.num_speculative_tokens", "3"],
            ["--speculative-config.method+", "mtp"], [CONFIG], [CONFIG, "not-json"],
            ["--speculative_config.method", "-q"], ["--", *MTP],
        ):
            with self.subTest(args=args):
                self.locked(selected, vllm(*args))

    def test_legacy_parameters_and_indirect_configuration_cannot_override_the_selection(self):
        selected = self.publish(vllm())
        for flag in ("--speculative-model", "--num_speculative_tokens", "--speculative-draft-tensor-parallel-size",
                     "--spec-decoding-acceptance-method", "--typical_acceptance_sampler_posterior_threshold",
                     "--ngram-prompt-lookup-max", "--num-lookahead-slots", "--draft-model", "--enable-speculative",
                     "--speculative-conf", "--spec", "-sc", "--config", "--conf", "-c", "-cparams.yaml"):
            with self.subTest(flag=flag):
                self.locked(selected, vllm(flag, "value"))
        for args in (["--hf-overrides", '{"num_nextn_predict_layers":2}'],
                     ['--additional_config={"nested":[{"speculative_config":{"num_speculative_tokens":3}}]}']):
            with self.subTest(args=args):
                self.locked(selected, vllm(*args))
        for key in ("VLLM_SPECULATIVE_CONFIG", "VLLM_USE_SPEC_DECODE", "VLLM_MTP_DRAFT_TOKENS"):
            with self.subTest(key=key):
                self.locked(selected, serving.apply_overrides(selected, {"container_env": [key + "=1"]}))

    def test_draft_model_and_named_snapshot_stay_bound(self):
        draft = serving.load_json(FIXTURES / "draft.json")
        manifest = serving.load_json(FIXTURES / "manifest.json")
        draft["schema_version"] = 2
        draft["recipe"]["required_snapshots"] = {"draft": copy.deepcopy(draft["recipe"]["model"])}
        draft["recipe"]["engine_args"].extend(["--speculative_config.model", "pulsar-snapshot:draft"])
        selected = self.publish(serving.freeze(draft, {"target": manifest, "draft": manifest}))
        self.locked(selected, vllm())
        self.locked(selected, vllm(CONFIG, '{"model":"pulsar-snapshot:target"}'))
        self.locked(selected, serving.apply_overrides(selected, {
            "engine_args": [*selected["recipe"]["engine_args"], "--speculative-config.num_speculative_tokens", "4"]
        }))

    def test_flare_depth_alpha_and_core_are_fixed(self):
        selected = self.publish(flare.freeze(*inputs()))

        def update(**kwargs):
            spec = copy.deepcopy(selected)
            spec["recipe"]["engine"].update(kwargs)
            spec["spec_id"] = serving.spec_id(spec["recipe"])
            return serving.verify_spec(spec)

        check_decoding(selected, update(max_concurrency=1), self.catalog)
        self.locked(selected, update(adaptive_verification_alpha="1"))
        self.locked(selected, update(mtp_draft_tokens=0, adaptive_verification_alpha=None))
        self.locked(selected, update(core={**selected["recipe"]["engine"]["core"], "core_id": "1" * 64}))
