"""Offline launch resolution. Published specs are read-only identity fixtures."""
import copy
from pathlib import Path
import unittest

from release_spec import flare, launch_settings as launch, serving
from tests.test_flare_plan import inputs

ROOT = Path(__file__).resolve().parents[1]


def spec(*args):
    base = serving.load_spec(ROOT / "tests/fixtures/contracts/spec.json")
    return serving.apply_overrides(base, {"engine_args": [*base["recipe"]["engine_args"], *args]})


def document(selected, **settings):
    return {"kind": "pulsar-launch-settings", "schema_version": 1,
            "selected_spec_id": selected["spec_id"], "settings": settings}


def resolve(selected, **settings):
    return launch.resolve(selected, document(selected, **settings))


def cache(size):
    return {"mode": "bytes_per_gpu", "bytes": size}


class LaunchSettings(unittest.TestCase):
    def test_repeat_values_preserves_aliases_order_spelling_and_metadata(self):
        selected = spec("--max_model_len=01024", "--max-num-seqs", "4",
                        "--no_enable_prefix_caching", "--tool_call_parser=example",
                        "--enable_auto_tool_choice", "--speculative_config.method", "mtp")
        selected.update(state="released", review={})
        before = copy.deepcopy(selected)
        self.assertEqual(resolve(selected), (before, {}))
        self.assertEqual(resolve(selected, context_tokens=1024, max_concurrency=4,
                                 prefix_caching=False, tool_parser="example", automatic_tool_choice=True,
                                 kv_cache={"mode": "auto"}), (before, {}))
        effective, site = resolve(selected, context_tokens=512)
        args = before["recipe"]["engine_args"]
        self.assertEqual(effective["recipe"]["engine_args"], args[:2] + ["--max-model-len", "512"] + args[3:])
        self.assertEqual((effective["state"], effective["review"]), ("candidate", None))
        self.assertNotEqual(effective["spec_id"], before["spec_id"])
        self.assertEqual(site, {})
        self.assertEqual(selected, before)

    def test_published_context_and_cache_pair_both_directions(self):
        paths = [ROOT / "releases" / (sid + ".json") for sid in (launch.SHORT_SPEC, launch.LONG_SPEC)]
        original = [path.read_bytes() for path in paths]
        short, long = map(serving.load_spec, paths)
        increase = {"context_tokens": 1048576, "kv_cache": cache(3544186880)}
        self.assertEqual(launch.controls(short)["context_tokens"]["reviewed_increase"], increase)
        for selected, target, settings in (
                (short, long, increase),
                (long, short, {"context_tokens": 500000, "kv_cache": cache(1879048192)})):
            effective, site = resolve(selected, **settings, max_concurrency=1, api_port=8100)
            self.assertEqual(site, {"api_port": 8100})
            self.assertEqual(effective["spec_id"], target["spec_id"])
            self.assertEqual(effective["recipe"], target["recipe"])
            self.assertEqual((effective["state"], effective["review"]), ("candidate", None))
            self.assertEqual(resolve(selected, **launch.defaults(selected)), (selected, {}))
        self.assertEqual([path.read_bytes() for path in paths], original)

        # Neither a partial edit nor a similar recipe authorizes an increase.
        for settings in ({"context_tokens": 500001}, {"context_tokens": 1048576},
                         {**increase, "max_concurrency": 2}, {**increase, "context_tokens": 1048577}):
            with self.subTest(settings=settings), self.assertRaisesRegex(serving.SpecValidationError, "context_tokens"):
                resolve(short, **settings)
        other = serving.apply_overrides(short, {"engine_args": [*short["recipe"]["engine_args"], "--other"]})
        with self.assertRaisesRegex(serving.SpecValidationError, "context_tokens"):
            resolve(other, **increase)

    def test_site_fields_never_change_identity(self):
        selected = spec()
        for edits in ({"served_name": "example/new-model.1"}, {"api_port": 1},
                      {"api_port": 65535, "served_name": "alias"}):
            self.assertEqual(resolve(selected, **edits), (selected, edits))
        for alias in (None, [], 1, "", " ", "--other", "two names", "a\nb", "name;", "/private", "../model"):
            with self.subTest(alias=alias), self.assertRaisesRegex(serving.SpecValidationError, "served_name"):
                resolve(selected, served_name=alias)

    def test_closed_document_and_locked_fields(self):
        selected = spec()
        valid = document(selected)
        for patch in ({"kind": "other"}, {"schema_version": True}, {"schema_version": 1.0},
                      {"settings": None}, {"settings": []}, {"selected_spec_id": "0" * 64},
                      {"extra": 1}, {"settings": {"engine_args": []}}, {"overrides": {}},
                      {"settings": {"speculative_decoding": "off"}}, {"settings": {"speculative_decoding": "on"}}):
            with self.subTest(patch=patch), self.assertRaises(serving.SpecValidationError):
                launch.resolve(selected, {**valid, **patch})
        for key in valid:
            with self.subTest(key=key), self.assertRaises(serving.SpecValidationError):
                launch.resolve(selected, {k: v for k, v in valid.items() if k != key})
        self.assertNotIn("speculative_decoding", launch.controls(selected))

    def test_numeric_types_and_units(self):
        selected = spec("--max-model-len", "512")
        for key in ("context_tokens", "batch_tokens", "max_concurrency", "kv_cache", "api_port"):
            for value in (0, -1, True, 1.0, "2", None, {}, [], 2**63):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(serving.SpecValidationError, key):
                    resolve(selected, **{key: cache(value) if key == "kv_cache" else value})
        for invalid in ({"api_port": 65536}, {"context_tokens": 513}, {"batch_tokens": 2**31},
                        {"max_concurrency": 2**31}, {"prefix_caching": 1}):
            with self.subTest(invalid=invalid), self.assertRaises(serving.SpecValidationError):
                resolve(selected, **invalid)
        for bad in (None, "auto", {}, {"mode": "bytes_per_gpu"}, {"mode": "shared_tokens", "tokens": 1},
                    {"mode": "auto", "bytes": 1}, {"mode": "bytes_per_gpu", "tokens": 1}):
            with self.subTest(bad=bad), self.assertRaisesRegex(serving.SpecValidationError, "kv_cache"):
                resolve(selected, kv_cache=bad)

    def test_scheduler_checks_effective_combination(self):
        selected = spec("--max-model-len", "512", "--max-num-seqs", "4", "--max-num-batched-tokens", "32")
        with self.assertRaisesRegex(serving.SpecValidationError, "max_concurrency"):
            resolve(selected, max_concurrency=64)
        with self.assertRaisesRegex(serving.SpecValidationError, "max_concurrency"):
            resolve(selected, batch_tokens=3)
        changed, _ = resolve(selected, max_concurrency=64, batch_tokens=128)
        self.assertEqual(changed["recipe"]["engine_args"][-6:],
                         ["--max-model-len", "512", "--max-num-seqs", "64", "--max-num-batched-tokens", "128"])
        fixed = spec("--no-enable-chunked-prefill", "--max-model-len", "512", "--long-prefill-token-threshold", "32")
        self.assertEqual(launch.controls(fixed)["context_tokens"]["minimum"], 32)
        with self.assertRaisesRegex(serving.SpecValidationError, "chunked prefill"):
            resolve(fixed, batch_tokens=128)
        with self.assertRaisesRegex(serving.SpecValidationError, "long-prefill"):
            resolve(fixed, context_tokens=16)
        resolve(fixed, context_tokens=128, batch_tokens=128)
        self.assertNotIn("context_tokens", launch.controls(spec()))
        with self.assertRaisesRegex(serving.SpecValidationError, "no verified context"):
            resolve(spec(), context_tokens=32)

    def test_cache_and_insertion_order(self):
        selected = spec("--unrelated", "keep")
        edits = {"kv_cache": cache(2**32), "batch_tokens": 64, "max_concurrency": 2, "prefix_caching": False}
        first, _ = resolve(selected, **edits)
        self.assertEqual(first, resolve(selected, **dict(reversed(edits.items())))[0])
        self.assertEqual(first["recipe"]["engine_args"], [
            *selected["recipe"]["engine_args"], "--max-num-seqs", "2", "--max-num-batched-tokens", "64",
            "--kv-cache-memory-bytes", str(2**32), "--no-enable-prefix-caching"])
        auto, _ = resolve(first, kv_cache={"mode": "auto"})
        self.assertEqual(auto["recipe"]["engine_args"], first["recipe"]["engine_args"][:-3] + ["--no-enable-prefix-caching"])
        self.assertEqual(launch.defaults(auto)["kv_cache"], {"mode": "auto"})
        locked = spec("--mamba-cache-mode", "align", "--enable-prefix-caching")
        self.assertNotIn("prefix_caching", launch.controls(locked))
        self.assertEqual(resolve(locked, prefix_caching=True), (locked, {}))
        with self.assertRaisesRegex(serving.SpecValidationError, "prefix_caching"):
            resolve(locked, prefix_caching=False)
        fixed = spec("--num_gpu_blocks_override=5")
        self.assertNotIn("kv_cache", launch.controls(fixed))
        self.assertNotIn("kv_cache", launch.defaults(fixed))
        with self.assertRaisesRegex(serving.SpecValidationError, "num-gpu-blocks"):
            resolve(fixed, kv_cache=cache(8192))

    def test_underscore_aliases_apply_only_to_option_tokens(self):
        selected = spec("--name", "__max_model_len", "--other", "__enable_prefix_caching")
        self.assertNotIn("context_tokens", launch.controls(selected))
        effective, _ = resolve(selected, prefix_caching=False)
        self.assertEqual(effective["recipe"]["engine_args"],
                         [*selected["recipe"]["engine_args"], "--no-enable-prefix-caching"])

    def test_parsers_and_switches_checked_together(self):
        selected = spec("--tool_call_parser=example", "--enable_auto_tool_choice", "--no-enable-prefix-caching",
                        "--reasoning-parser", "other")
        self.assertEqual(launch.controls(selected)["tool_parser"]["choices"], ["example"])
        self.assertIs(launch.defaults(selected)["automatic_tool_choice"], True)
        removed, _ = resolve(selected, automatic_tool_choice=False)
        self.assertNotIn("--enable_auto_tool_choice", removed["recipe"]["engine_args"])
        self.assertEqual(launch.defaults(removed)["tool_parser"], "example")
        enabled, _ = resolve(removed, automatic_tool_choice=True)
        self.assertEqual(enabled["recipe"]["engine_args"][-1], "--enable-auto-tool-choice")
        disabled = {"enabled": False}
        for bad in ({"tool_parser": disabled}, {"tool_parser": "other"}, {"reasoning_parser": "example"},
                    {"tool_parser": None}, {"tool_parser": {"enabled": 0}}, {"automatic_tool_choice": 0},
                    {"reasoning_parser": {"enabled": False, "extra": "bad"}}):
            with self.subTest(bad=bad), self.assertRaises(serving.SpecValidationError):
                resolve(selected, **bad)
        effective, _ = resolve(selected, prefix_caching=True, tool_parser=disabled,
                               automatic_tool_choice=False, reasoning_parser=disabled)
        self.assertEqual(effective["recipe"]["engine_args"], ["--gpu-memory-utilization", "0.8", "--enable-prefix-caching"])
        self.assertNotIn("tool_parser", launch.controls(effective))
        with self.assertRaises(serving.SpecValidationError):
            resolve(effective, tool_parser="example")

    def test_ambiguous_or_malformed_sources_are_locked(self):
        for args in (["--max-num-seqs", "2", "--max_num_seqs=3"],
                     ["--enable-prefix-caching", "--no_enable_prefix_caching"],
                     ["--enable-auto-tool-choice", "--disable-auto-tool-choice"],
                     ["--enable_prefix_caching=false"], ["--tool_call_parser="],
                     ["--kv-cache-memory-bytes"], ["--max-model-len", "auto"], ["--"]):
            with self.subTest(args=args):
                selected = spec(*args)
                self.assertEqual(launch.controls(selected), {})
                with self.assertRaises(serving.SpecValidationError):
                    resolve(selected, batch_tokens=32)

    def test_deployment_aliases_cannot_compete_with_the_review(self):
        for option in ("--served_model_name=wrong", "--master_port=2222", "--node_rank=1"):
            selected = spec(option)
            self.assertFalse(launch.controls(selected))
            with self.assertRaisesRegex(serving.SpecValidationError, "deployment"):
                resolve(selected, served_name="edited")

    def test_flare_edits_preserve_site_and_recipe_identity_boundaries(self):
        selected = flare.freeze(*inputs())
        selected["state"] = "released"
        original = copy.deepcopy(selected)
        defaults = {"max_concurrency": 32, "kv_cache": {"mode": "memory"}}
        self.assertEqual(launch.defaults(selected), defaults)
        self.assertEqual(set(launch.controls(selected)), {"api_port", *defaults})
        self.assertEqual(resolve(selected), (selected, {}))
        self.assertEqual(resolve(selected, **defaults), (selected, {}))
        self.assertEqual(resolve(selected, api_port=8100), (selected, {"api_port": 8100}))
        ids = set()
        for cache_mode in ({"mode": "memory"}, {"mode": "context"}, {"mode": "concurrency"},
                           {"mode": "shared_tokens", "tokens": 131072}):
            edited, deployment = resolve(selected, api_port=8100, max_concurrency=3, kv_cache=cache_mode)
            self.assertEqual(deployment, {"api_port": 8100})
            self.assertEqual((edited["state"], edited["review"]), ("candidate", None))
            self.assertEqual(launch.defaults(edited), {"kv_cache": cache_mode, "max_concurrency": 3})
            self.assertEqual(edited["recipe"]["package"], original["recipe"]["package"])
            self.assertEqual(edited["recipe"]["engine"]["core"], original["recipe"]["engine"]["core"])
            ids.add(edited["spec_id"])
            frozen = inputs()
            engine = frozen[0]["recipe"]["engine"]
            engine["max_concurrency"] = 3
            if cache_mode["mode"] != "memory":
                engine["kv_cache_limit"] = {"schema_version": 1, **cache_mode}
            self.assertEqual(flare.freeze(*frozen), edited)
            reset, _ = resolve(edited, **defaults)
            self.assertEqual(reset["spec_id"], selected["spec_id"])
            self.assertNotIn("kv_cache_limit", reset["recipe"]["engine"])
        self.assertEqual(len(ids), 4)
        self.assertNotIn(selected["spec_id"], ids)
        self.assertEqual(original, selected)

    def test_flare_rejects_unsupported_controls_and_invalid_units(self):
        from scripts import launch_review
        selected = flare.freeze(*inputs())
        for edits in ({"context_tokens": 1024}, {"served_name": "other"}, {"batch_tokens": 100},
                      {"tool_parser": "x"}, {"automatic_tool_choice": True}, {"reasoning_parser": "x"},
                      {"mtp_draft_tokens": 2}, {"relay": "gpu"}, {"api_key": "x"}, {"prefix_caching": True},
                      {"api_port": 29800}, {"api_port": 65536}, {"max_concurrency": 33}):
            with self.subTest(edits=edits), self.assertRaises(serving.SpecValidationError):
                resolve(selected, **edits)
        for value in (True, 0, 1.5, -1, 2**31, None, "32", {}):
            for edits in ({"api_port": value}, {"max_concurrency": value},
                          {"kv_cache": {"mode": "shared_tokens", "tokens": value}}):
                with self.subTest(edits=edits), self.assertRaises(serving.SpecValidationError):
                    resolve(selected, **edits)
            if not isinstance(value, dict):
                with self.subTest(value=value), self.assertRaises(serving.SpecValidationError):
                    launch_review.resolved_profile(selected, dict(document(selected), settings=value), {})
        for limit in ({"mode": "auto"}, cache(8192), {"mode": "context", "tokens": 8},
                      {"mode": "shared_tokens"}, {"mode": "shared_tokens", "bytes": 1},
                      {"mode": "concurrency", "schema_version": 1}, "memory", None):
            with self.subTest(limit=limit), self.assertRaises(serving.SpecValidationError):
                resolve(selected, kv_cache=limit)

    def test_flare_cache_extension_has_one_canonical_spelling(self):
        for limit in ({"mode": "memory", "schema_version": 1}, {"mode": "context"},
                      {"mode": "context", "schema_version": True}, {"mode": "context", "schema_version": 2},
                      {"mode": "context", "schema_version": 1, "tokens": 123}, {"schema_version": 1}, None):
            source = inputs()
            source[0]["recipe"]["engine"]["kv_cache_limit"] = limit
            with self.subTest(limit=limit), self.assertRaises(serving.SpecValidationError):
                flare.freeze(*source)


if __name__ == "__main__":
    unittest.main()
