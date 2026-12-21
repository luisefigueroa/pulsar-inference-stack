"""Portable Flare preview, signed-package checks and explicit serving compiler."""
from __future__ import annotations

import copy
import hashlib
import math
import re

from . import serving, flare_requirements
from .identity import _canonical_geometry
from .immutable_io import parse_strict_json
from .normalize import canonical_json_digest
from .schema import (ENGINE_PREVIEW_DRAFT_KIND as DRAFT_KIND, ENGINE_PREVIEW_KIND as PREVIEW_KIND,
                     FLARE_CHECK_KIND as CHECK_KIND, FLARE_NODE_REPORT_KIND as NODE_REPORT_KIND,
                     FLARE_SPEC_CHECK_KIND as SPEC_CHECK_KIND,
                     require_public_string, require_sha256_hex)

VERSION = "0.7.4"  # Default for existing draft producers.
SUPPORTED_VERSIONS = (VERSION, "0.7.7")
# Published image and parent from docs/IMAGE_PROVENANCE_FLARE_0_7_4.md.
# Other operator-supplied pins still require an independent provenance check.
IMAGES_0_7_4 = (
    "sha256:6abe3c591dd89b3a56ce0fa95005e7e2a43ffff8c6cfd4515bdb5f6522cd17ce",
    "sha256:bd3bd9b6784e32013de241ade355f104a8b4fb10fa26ec50a91c47592bc9b2fb",
)
# Both upstream tags carry identical selene-manager/deploy/seccomp-io-uring.json bytes.
SECCOMP_SHA256 = "40bd80bd0c7a67076ea6e89a174518f338fe54e4bc05f640c371a911d2fcb652"
PROXY_ABIS = (9, 10, 11, 14, 15)
SCHEMA_VERSION = 1
PLAN_SCHEMA_VERSION = 1
NODE_REPORT_SCHEMA_VERSION = 1
CHECK_SCHEMA_VERSION = 1
SPEC_CHECK_SCHEMA_VERSION = 1
NAMESPACE = r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}"
GEOMETRY = {"platform_id": "dgx-spark-gb10", "nodes": 4, "tp": 4, "pp": 1, "fabric": "roce-v2"}
CORE_FIELDS = {"core_id", "deployment_id", "model_id", "publisher_namespace", "publisher_key_sha256",
               "max_concurrency", "supported_draft_tokens", "layer_count", "embedding_table_count"}
ENGINE_FIELDS = {"name", "version", "transport", "relay", "core", "max_concurrency", "mtp_draft_tokens",
                 "adaptive_verification_alpha", "embedding_table_cache_bytes"}


CACHE_SCHEMA_VERSION = 1
CACHE_MODES = ("memory", "context", "concurrency", "shared_tokens")
MAX_SHARED_TOKENS = 2**31 - 1


def validate_api_port(port):
    if serving.integer(port, "api_port", 1) > 65535:
        serving.invalid("api_port", "expected a TCP port from 1 through 65535")
    if port == flare_requirements.RENDEZVOUS_PORT:
        serving.invalid("api_port", "conflicts with the Flare rendezvous port")


def validate_cache(value, path):
    """The numeric limit applies to the complete shared token pool."""
    mode = serving.choice(value.get("mode") if isinstance(value, dict) else None, CACHE_MODES, path + ".mode")
    if mode == "shared_tokens":
        serving.closed(value, {"mode", "tokens"}, path)
        if serving.integer(value["tokens"], path + ".tokens", 1) > MAX_SHARED_TOKENS:
            serving.invalid(path + ".tokens", "shared token count exceeds the supported range")
    else:
        serving.closed(value, {"mode"}, path)


def cache_setting(engine):
    if "kv_cache_limit" not in engine:
        return {"mode": flare_requirements.KV_CACHE_LIMIT}
    return {k: v for k, v in engine["kv_cache_limit"].items() if k != "schema_version"}


def example(nodes: int, schema_version: int) -> dict:
    if (type(nodes) is not int or nodes != GEOMETRY["nodes"]
            or type(schema_version) is not int or schema_version != SCHEMA_VERSION):
        serving.invalid("geometry", "Flare preview requires --nodes 4 and --schema-version 1")
    # Keep portable Docker settings identical to the shared multi-node template.
    container = serving.example(nodes)["recipe"]["container"]
    return {
        "schema_version": SCHEMA_VERSION, "kind": DRAFT_KIND, "source": {"image_repository": None},
        "recipe": {
            "model": {"model_id": None, "model_commit": None},
            "image_digest": None, "geometry": dict(GEOMETRY), "container": container,
            "engine": {
                "name": "flare", "version": VERSION, "transport": "ring", "relay": "proxy",
                "core": dict.fromkeys(sorted(CORE_FIELDS)),
                "max_concurrency": 32, "mtp_draft_tokens": 5, "adaptive_verification_alpha": "0.75",
                "embedding_table_cache_bytes": 1024**3,
            },
        },
    }


def _validate_engine(engine: dict) -> None:
    """Check declared capabilities. Authenticating a signed core is a separate step."""
    path = "recipe.engine"
    extended = isinstance(engine, dict) and "kv_cache_limit" in engine
    serving.closed(engine, ENGINE_FIELDS | {"kv_cache_limit"} if extended else ENGINE_FIELDS, path)
    if extended:
        limit = engine["kv_cache_limit"]
        version = limit.get("schema_version") if isinstance(limit, dict) else None
        if type(version) is not int or version != CACHE_SCHEMA_VERSION:
            serving.invalid(path + ".kv_cache_limit", "expected Flare cache schema 1")
        validate_cache(cache_setting(engine), path + ".kv_cache_limit")
        if limit["mode"] == flare_requirements.KV_CACHE_LIMIT:
            serving.invalid(path + ".kv_cache_limit", "omit the default memory mode")
    serving.choice(engine["version"], SUPPORTED_VERSIONS, path + ".version")
    for field, expected in (("name", "flare"), ("transport", "ring"), ("relay", "proxy")):
        serving.choice(engine[field], (expected,), f"{path}.{field}")
    core = serving.closed(engine["core"], CORE_FIELDS, path + ".core")
    for field in ("core_id", "publisher_key_sha256"):
        require_sha256_hex(core[field], path=f"{path}.core.{field}")
    for field, pattern in (
        ("publisher_namespace", NAMESPACE),
        ("deployment_id", r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"),
    ):
        key = f"{path}.core.{field}"
        if not re.fullmatch(pattern, require_public_string(core[field], path=key)):
            serving.invalid(key, "expected a portable identifier")
    # The signed serving name can include an owner. Keep the whole name as one API and CLI value.
    key = f"{path}.core.model_id"
    name = require_public_string(core["model_id"], path=key)
    if (len(name) > 256 or name.count("/") > 1
            or not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", part) for part in name.split("/"))):
        serving.invalid(key, "expected a portable name or owner/name of at most 256 characters")
    limit = serving.integer(core["max_concurrency"], path + ".core.max_concurrency", 1)
    if limit >= 2**64:
        serving.invalid(path + ".core.max_concurrency", "out of range for Flare")
    if serving.integer(engine["max_concurrency"], path + ".max_concurrency", 1) > limit:
        serving.invalid(path + ".max_concurrency", "exceeds the declared core limit")
    depths = core["supported_draft_tokens"]
    if (not isinstance(depths, list) or not depths or
            any(type(depth) is not int or not 0 <= depth < 2**32 for depth in depths)
            or depths != sorted(set(depths))):
        serving.invalid(path + ".core.supported_draft_tokens", "expected sorted unique nonnegative integers")
    depth = serving.integer(engine["mtp_draft_tokens"], path + ".mtp_draft_tokens")
    if depth not in depths:
        serving.invalid(path + ".mtp_draft_tokens", "the core does not declare this exact draft depth")
    alpha = engine["adaptive_verification_alpha"]
    if engine["version"] == "0.7.7":
        if alpha is not None:
            serving.invalid(path + ".adaptive_verification_alpha", "Flare 0.7.7 removed this option. Use null.")
    elif not depth:
        if alpha is not None:
            serving.invalid(path + ".adaptive_verification_alpha", "must be null when speculation is disabled")
    elif (not isinstance(alpha, str) or not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?", alpha)
          or not 0 < float(alpha) < math.inf):
        serving.invalid(path + ".adaptive_verification_alpha", "expected a positive decimal string without trailing zeros")
    cache = serving.integer(engine["embedding_table_cache_bytes"], path + ".embedding_table_cache_bytes")
    # Flare's size parser converts through a double before casting to u64.
    if cache >= 2**64 or int(float(cache)) != cache:
        serving.invalid(path + ".embedding_table_cache_bytes", "Flare cannot represent this byte count exactly")


def _validate_layout(files: set[str], core: dict, path: str) -> None:
    """Check the declared TP4 directory layout, without interpreting signed tensors."""
    layers = serving.integer(core["layer_count"], "recipe.engine.core.layer_count", 1)
    tables = serving.integer(core["embedding_table_count"], "recipe.engine.core.embedding_table_count", 1)
    if layers * GEOMETRY["nodes"] + 2 * tables > len(files):
        serving.invalid(path, "too few files for the declared layers and embedding tables")
    deployment = "deployments/" + core["deployment_id"]
    required = {"model.safetensors", f"{deployment}/rank-0/initial-state-globals.safetensors"}
    globals_files = {f"{deployment}/rank-{rank}/initial-state-globals.safetensors"
                     for rank in range(GEOMETRY["nodes"])}
    # The supported packages have either a single shared initializer or one per rank.
    if (globals_files & files) - required:
        required.update(globals_files)
    for rank in range(GEOMETRY["nodes"]):
        required.update(f"{deployment}/rank-{rank}/{role}.safetensors"
                        for role in ("graphs", "kernels", "initial-state"))
        required.add(f"weights/tp4/rank-{rank}/misc.safetensors")
        required.update(f"weights/tp4/rank-{rank}/layer-{layer:03}.safetensors" for layer in range(layers))
    if any(name not in required and re.fullmatch(r"weights/tp4/rank-[0-3]/layer-\d+\.safetensors", name)
           for name in files):
        serving.invalid(path, "the package contains more layers than declared")
    for table in range(tables):
        roles = ("weights", "scales")
        whole = {f"weights/engram-{table}-{role}.safetensors" for role in roles}
        if whole <= files:
            required.update(whole)
        else:
            required.update(f"{deployment}/engram-{table}-shard-{rank}-{role}.safetensors"
                            for rank in range(GEOMETRY["nodes"]) for role in roles)
    for name in files:
        if name.startswith(("weights/engram-", deployment + "/engram-")) and name.endswith(".safetensors"):
            if name not in required:
                serving.invalid(path, "unexpected embedding table or mixed whole and sharded files")
    missing = sorted(required - files)
    if missing:
        serving.invalid(path, "missing or empty Flare payload: " + missing[0])


def _check_profile(raw: bytes, manifest: dict, core: dict) -> tuple[str, str]:
    """A matching public key is no grant of execution trust."""
    development = core["publisher_namespace"] == "local-development"
    name = "development-publisher.json" if development else "publisher.json"
    entry = next((item for item in manifest["files"] if item["path"] == name), None)
    if not entry or entry["size"] != len(raw) or entry["sha256"] != hashlib.sha256(raw).hexdigest():
        serving.invalid("publisher", f"public profile bytes do not match {name} in the manifest")
    profiles = parse_strict_json(raw, label="publisher")
    if not isinstance(profiles, list) or not profiles:
        serving.invalid("publisher", "expected a list of verification profiles")
    matches = []
    for profile in profiles:
        serving.closed(profile, {"name", "namespace", "public_key", "development"}, "publisher")
        label = require_public_string(profile["name"], path="publisher.name")
        namespace = require_public_string(profile["namespace"], path="publisher.namespace")
        if (len(label.encode()) > 256 or re.search(r"[\x00-\x1f\x7f-\x9f]", label)
                or not re.fullmatch(NAMESPACE, namespace) or type(profile["development"]) is not bool
                or (profile["development"] and namespace != "local-development")):
            serving.invalid("publisher", "invalid Flare publisher profile")
        key = profile["public_key"]
        if (not isinstance(key, list) or len(key) != 32 or not any(key) or
                any(type(octet) is not int or not 0 <= octet < 256 for octet in key)):
            serving.invalid("publisher.public_key", "expected a 32-byte Ed25519 public key")
        if (profile["namespace"] == core["publisher_namespace"] and profile["development"] is development
                and hashlib.sha256(bytes(key)).hexdigest() == core["publisher_key_sha256"]):
            matches.append(label)
    if len(matches) != 1:
        serving.invalid("publisher", "expected exactly one matching namespace, key fingerprint and development flag")
    return name, matches[0]


def _portable(raw, model):
    engine = copy.deepcopy(raw["engine"])
    _validate_engine(engine)
    if engine["version"] == "0.7.7" and raw["image_digest"] in IMAGES_0_7_4:
        serving.invalid("recipe.image_digest", "this image contains Flare 0.7.4")
    files = {item["path"] for item in model["snapshot_manifest"]["files"] if item["size"] > 0}
    _validate_layout(files, engine["core"], "manifest.files")
    geometry = _canonical_geometry(raw["geometry"], path="recipe.geometry")
    if geometry != GEOMETRY:
        serving.invalid("recipe.geometry", "requires four GB10 nodes with TP4, PP1 and RoCE v2")
    container = serving.canonical_container(raw["container"])
    if (container["network_mode"] != "host" or container["devices"] != ["infiniband"]
            or container["ulimits"]["memlock"] != {"soft": -1, "hard": -1}):
        serving.invalid("recipe.container", "requires host networking, infiniband and unlimited memlock")
    if "guard" in container or container["restart_policy"] != "no" or container["healthcheck"] is not None:
        serving.invalid("recipe.container", "Flare does not support guards, restarts or a Docker healthcheck")
    return {"model": model, "geometry": geometry, "container": container, "engine": engine}


def compile_recipe(draft: dict, manifest: dict, publisher: bytes) -> dict:
    """Hash portable settings separately from the image locator and deployment site."""
    return compile_with_publisher(draft, manifest, publisher)[0]


def compile_with_publisher(draft: dict, manifest: dict, publisher: bytes) -> tuple[dict, str]:
    """Keep the verified profile label available for planning without changing the preview document."""
    serving.closed(draft, {"schema_version", "kind", "source", "recipe"}, "draft")
    if (type(draft["schema_version"]) is not int or draft["schema_version"] != SCHEMA_VERSION
            or draft["kind"] != DRAFT_KIND):
        serving.invalid("draft", "expected a Flare preview draft from spec example --engine flare --nodes 4")
    raw = serving.closed(draft["recipe"], {"model", "image_digest", "geometry", "container", "engine"}, "recipe")
    model = serving.closed(raw["model"], {"model_id", "model_commit"}, "recipe.model")
    model = serving.canonical_model({**model, "snapshot_manifest": manifest})
    recipe = _portable(raw, model)
    profile, label = _check_profile(publisher, model["snapshot_manifest"], recipe["engine"]["core"])
    source = serving.closed(draft["source"], {"image_repository"}, "source")
    digest = raw["image_digest"]
    if (source["image_repository"] is None) != (digest is None):
        serving.invalid("source.image_repository", "supply both image repository and digest, or leave both null")
    if digest is not None:
        source = serving.source_location(source)
        digest = serving.canonical_image_digest(digest)
    recipe["image_digest"] = digest
    return _preview(recipe, source, profile), label


def frozen_preview(spec):
    """Project the verified recipe's portable ID without claiming a new inspection."""
    recipe = {k: v for k, v in spec["recipe"].items() if k != "package"}
    return _preview(recipe, spec["source"], profile_name(recipe["engine"]["core"]))


def _preview(recipe, source, profile):
    body = {"kind": PREVIEW_KIND, "schema_version": SCHEMA_VERSION, "recipe": recipe}
    recipe_id = None if recipe["image_digest"] is None else canonical_json_digest(body)
    return {**body, "recipe_id": recipe_id, "source": dict(source), "publisher_profile": profile}


def _expect(row: dict, path: str, **expected) -> None:
    """Compare selected fields from the Flare report. JSON booleans cannot stand in for integers."""
    if not isinstance(row, dict):
        serving.invalid(path, "expected an object")
    for key, value in expected.items():
        actual = row.get(key)
        if (type(actual) is not type(value) or actual != value
                or (isinstance(value, list) and any(type(item) is not int for item in actual))):
            serving.invalid(f"{path}.{key}", "missing or inconsistent Flare inspection field")


def _rows(row: dict, key: str, path: str) -> list[dict]:
    items = row.get(key)
    if not isinstance(items, list) or not items or not all(isinstance(item, dict) for item in items):
        serving.invalid(f"{path}.{key}", "expected a nonempty array from flare inspect --graphs --json")
    return items


def _depths(rank: dict, path: str) -> set[int]:
    depths = set()
    for graph in _rows(rank, "execution_graphs", path):
        enabled = graph.get("speculation_enabled")
        if enabled is not None and type(enabled) is not bool:
            serving.invalid(path + ".execution_graphs", "invalid speculation flag")
        if graph.get("kind") == "decode" and enabled is not True:
            depths.add(0)
        # A speculative graph with zero draft tokens does not provide plain decode.
        tokens = graph.get("draft_tokens")
        if (graph.get("kind") == "speculative" and enabled is not False and graph.get("draft_source") == "MTP"
                and type(tokens) is int and tokens > 0):
            depths.add(tokens)
    return depths


def check_inspection(recipe: dict, report: dict) -> dict:
    """Check a saved Flare inspection for consistency. No signature or file is read here."""
    core = recipe["engine"]["core"]
    count = recipe["geometry"]["nodes"]
    files = {f["path"]: f["size"] for f in recipe["model"]["snapshot_manifest"]["files"]}
    _expect(report, "inspection", engram_tables=core["embedding_table_count"])
    data = report.get("core")
    _expect(data, "inspection.core", signatures_verified=True, format="payload", format_version=2,
            core_id=core["core_id"], bytes=files["model.safetensors"], external_repositories=[],
            ranks=count, tensor_parallel=count)
    _expect(data.get("cluster"), "inspection.core.cluster", world=count)
    _expect(data.get("publisher"), "inspection.core.publisher", namespace=core["publisher_namespace"],
            fingerprint=core["publisher_key_sha256"], development=core["publisher_namespace"] == "local-development")
    companions = {"model.safetensors"}
    for item in _rows(data, "companions", "inspection.core"):
        name = item.get("name")
        if not isinstance(name, str) or name in companions or not files.get(name):
            serving.invalid("inspection.core.companions", "duplicate, missing or empty companion")
        _expect(item, "inspection.core.companions", bytes=files[name])
        companions.add(name)
    # Flare lists only the selected deployment, even when an inventory includes others.
    selected_paths = ("deployments/" + core["deployment_id"] + "/", "weights/tp4/", "weights/engram-")
    required = {name for name in files if name.startswith(selected_paths) and name.endswith(".safetensors")}
    if companions != required | {"model.safetensors"}:
        serving.invalid("inspection.core.companions", "companion list differs from the selected deployment")
    _expect(report.get("model"), "inspection.model", model_id=core["model_id"], max_active=core["max_concurrency"])
    deployments = _rows(report, "deployments", "inspection")
    selected = [entry for entry in deployments if entry.get("selected") is True]
    if len(selected) != 1:
        serving.invalid("inspection.deployments", "expected one selected deployment")
    _expect(selected[0], "inspection.deployments", id=core["deployment_id"], tensor_parallel=count,
            architecture=[12, 1], ranks=list(range(count)))
    ranks = _rows(report, "ranks", "inspection")
    if len(ranks) != count:
        serving.invalid("inspection.ranks", "expected all four ranks")
    proxy_abi = None
    for index, rank in enumerate(ranks):
        path = f"inspection.ranks[{index}]"
        _expect(rank, path, rank=index, architecture=[12, 1], max_active=core["max_concurrency"])
        roce = rank.get("roce")
        _expect(roce, path + ".roce", rank=index, world=count)
        abi = serving.integer(roce.get("proxy_abi"), path + ".roce.proxy_abi")
        if abi not in PROXY_ABIS or (proxy_abi is not None and abi != proxy_abi):
            serving.invalid(path + ".roce.proxy_abi", "unsupported or inconsistent RoCE proxy ABI")
        proxy_abi = abi
        if not _depths(rank, path).issuperset(core["supported_draft_tokens"]):
            serving.invalid(path + ".execution_graphs", "missing graph for a declared draft depth")
    return {"matches": True, "proxy_abi": proxy_abi}


def _rank_memory(recipe: dict, inspection: dict) -> list[dict]:
    """Whole table scales are shared. An all-rank report sums shard bytes across ranks."""
    engine = recipe["engine"]
    engram = inspection.get("engram")
    tables = engram.get("tables") if isinstance(engram, dict) else None
    if not isinstance(tables, list) or len(tables) != engine["core"]["embedding_table_count"]:
        serving.invalid("inspection.engram.tables", "include --frontend in the Flare inspection")
    shared = 0
    sharded = False
    sizes = {item["path"]: item["size"] for item in recipe["model"]["snapshot_manifest"]["files"]}
    for index, table in enumerate(tables):
        path = f"inspection.engram.tables[{index}]"
        if not isinstance(table, dict):
            serving.invalid(path, "expected table sizes")
        scales = serving.integer(table.get("scale_bytes"), path + ".scale_bytes", 1)
        shards = serving.integer(table.get("shards"), path + ".shards")
        whole = f"weights/engram-{index}-scales.safetensors"
        if shards != (0 if whole in sizes else recipe["geometry"]["nodes"]):
            serving.invalid(path, "table layout differs from the snapshot")
        if whole in sizes:
            if scales > sizes[whole]:
                serving.invalid(path, "scale allocation exceeds its file")
            shared += scales
        else:
            prefix = f"deployments/{engine['core']['deployment_id']}/engram-{index}-shard-"
            if scales > sum(sizes[f"{prefix}{rank}-scales.safetensors"] for rank in range(shards)):
                serving.invalid(path, "scale allocation exceeds its shards")
            sharded = True
    rows = []
    for rank in inspection["ranks"]:
        path = f"inspection.ranks[{rank['rank']}]"
        components = {
            "device_bytes": serving.integer(rank.get("device_bytes"), path + ".device_bytes", 1),
            "mapped_host_bytes": serving.integer(rank.get("mapped_host_bytes"), path + ".mapped_host_bytes"),
            "shared_scale_bytes": shared,
            "row_cache_bytes": engine["embedding_table_cache_bytes"],
        }
        if sum(components.values()) >= 2**64:
            serving.invalid(path, "memory subtotal exceeds the Flare byte range")
        rows.append({**components, "subtotal_bytes": sum(components.values()), "excludes_sharded_scales": sharded})
    return rows


def inspection_binding(recipe, inspection, label):
    """Recheck these values on every node with the pinned verifier before a real start."""
    checked = check_inspection(recipe, inspection)
    if inspection["core"]["publisher"].get("name") != label:
        serving.invalid("inspection.core.publisher.name", "publisher name differs from the supplied profile")
    envelope = require_sha256_hex(inspection["core"].get("envelope_sha256"), path="inspection.core.envelope_sha256")
    memory = _rank_memory(recipe, inspection)
    return {"envelope_sha256": envelope, "publisher_name": label, "proxy_abi": checked["proxy_abi"],
            "memory_subtotals": [row["subtotal_bytes"] for row in memory]}, memory


def package_inputs(draft, manifest, publisher, inspection):
    """Validate the named inputs shared by the offline planner and serving compiler."""
    if len(publisher) > 65536:
        serving.invalid("publisher", "Flare accepts a publisher file of at most 64 KiB")
    preview, label = compile_with_publisher(draft, manifest, publisher)
    if not preview["recipe_id"]:
        serving.invalid("recipe.image_digest", "pin the image repository and digest before planning")
    recipe = preview["recipe"]
    if recipe["model"]["snapshot_manifest"]["total_bytes"] >= 2**64:
        serving.invalid("manifest.total_bytes", "snapshot exceeds the Flare byte range")
    binding, memory = inspection_binding(recipe, inspection, label)
    return preview, binding, memory


def profile_name(core):
    return "development-publisher.json" if core["publisher_namespace"] == "local-development" else "publisher.json"


def canonical_recipe(value):
    """Closed schema-2 alternative. Exclude site paths, key bytes and executable text."""
    raw = serving.closed(value, {"model", "image_digest", "geometry", "container", "engine", "package"},
                         "recipe.engine")
    recipe = _portable(raw, serving.canonical_model(raw["model"]))
    recipe["image_digest"] = serving.canonical_image_digest(raw["image_digest"])
    manifest = recipe["model"]["snapshot_manifest"]
    profile = profile_name(recipe["engine"]["core"])
    if (manifest["total_bytes"] >= 2**64 or
            not any(item["path"] == profile and 0 < item["size"] <= 65536 for item in manifest["files"])):
        serving.invalid("recipe.model", "invalid package size or missing publisher profile")
    package = serving.closed(raw["package"], {"envelope_sha256", "publisher_name", "proxy_abi", "memory_subtotals"},
                             "recipe.package")
    require_sha256_hex(package["envelope_sha256"], path="recipe.package.envelope_sha256")
    label = require_public_string(package["publisher_name"], path="recipe.package.publisher_name")
    if len(label.encode()) > 256 or re.search(r"[\x00-\x1f\x7f-\x9f]", label):
        serving.invalid("recipe.package.publisher_name", "invalid Flare publisher name")
    if serving.integer(package["proxy_abi"], "recipe.package.proxy_abi") not in PROXY_ABIS:
        serving.invalid("recipe.package.proxy_abi", "unsupported RoCE proxy ABI")
    totals = package["memory_subtotals"]
    if not isinstance(totals, list) or len(totals) != GEOMETRY["nodes"]:
        serving.invalid("recipe.package.memory_subtotals", "expected one memory subtotal per rank")
    limit = recipe["container"]["memory_limit_bytes"] or 2**64
    for total in totals:
        if not recipe["engine"]["embedding_table_cache_bytes"] < serving.integer(
                total, "recipe.package.memory_subtotals") < min(limit, 2**64):
            serving.invalid("recipe.package.memory_subtotals", "memory subtotal outside the supported container limits")
    return {**recipe, "package": copy.deepcopy(package)}


def freeze(draft, manifest, publisher, inspection):
    """Only this explicit compiler converts a Flare draft to a serving spec."""
    preview, binding, _ = package_inputs(draft, manifest, publisher, inspection)
    recipe = canonical_recipe({**preview["recipe"], "package": binding})
    return serving.verify_spec({"schema_version": 2, "kind": serving.SPEC_KIND, "recipe": recipe,
                                "spec_id": serving.spec_id(recipe), "source": preview["source"],
                                "state": "candidate", "review": None})
