"""Check the verified Flare service directly, without forwarding credentials to proxies or redirects."""
from __future__ import annotations

import http.client
import json
import sys

from release_spec import serving
from release_spec.immutable_io import parse_strict_json
from scripts import container_runtime, flare_node, flare_preview, flare_runtime


def endpoint(plan):
    return f"http://{plan['ranks'][0]['control_ip']}:{plan['port']}"


def _response(connection, path, *, key=None, payload=None):
    headers = {}
    if key is not None:
        headers["Authorization"] = "Bearer " + key
    if payload is not None:
        headers["Content-Type"] = "application/json"
    connection.request("POST" if payload else "GET", path, body=payload, headers=headers)
    with connection.getresponse() as response:
        raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("oversize Flare response")
        return {"status_code": response.status,
                "body": parse_strict_json(raw, label="Flare response") if response.status == 200 else None}


def check(plan, *, complete=False):
    """Call only after confirming ownership on every rank. Status never requests a completion."""
    engine = plan["spec"]["recipe"]["engine"]
    connection = http.client.HTTPConnection(plan["ranks"][0]["control_ip"], plan["port"], timeout=3)
    try:
        health = _response(connection, "/health")
        if (health["status_code"] != 200 or not isinstance(health["body"], dict)
                or health["body"].get("status") != "ok"):
            return False
        # A public model list means the intended key policy did not take effect.
        if _response(connection, "/v1/models")["status_code"] != 401:
            return False
        key = flare_node.api_key(plan["flare_dir"])
        models = _response(connection, "/v1/models", key=key)
        if not flare_preview._api_sample(engine, {"health": health, "models": models})["matches"]:
            return False
        if not complete:
            return True
        connection.timeout = 120
        if connection.sock is not None:
            connection.sock.settimeout(120)
        body = json.dumps({"model": plan["served_name"], "prompt": "2+2=", "max_tokens": 4, "stream": False})
        response = _response(connection, "/v1/completions", key=key, payload=body)
        data = response["body"]
        if (response["status_code"] != 200 or not isinstance(data, dict)
                or data.get("object") != "text_completion" or data.get("model") != plan["served_name"]):
            return False
        choices = data.get("choices")
        return (isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict)
                and isinstance(choices[0].get("text"), str) and bool(choices[0]["text"].strip())
                and choices[0].get("finish_reason") in ("length", "stop"))
    except (OSError, http.client.HTTPException, ValueError, OverflowError, RuntimeError):
        return False
    finally:
        connection.close()


def confirm(plan, observation, container_ids=None):
    """Require a complete observation. Start also matches the IDs actually returned by this launch."""
    if (not flare_runtime.is_flare_plan(plan) or plan["lifecycle_action"] != "start"
            or observation.get("kind") != "pulsar-serving-observation"
            or observation.get("launch_plan_id") != plan["plan_id"]
            or observation.get("service_id") != plan["service_id"]
            or observation.get("selected_spec_id") != plan["selected_spec_id"]
            or observation.get("spec_id") != plan["spec_id"] or observation.get("served_name") != plan["served_name"]
            or observation.get("effective_spec") != plan["spec"] or observation.get("api_url") != endpoint(plan)
            or len(observation.get("ranks", [])) != 4):
        return False
    ids = [row.get("container_id") for row in observation["ranks"]]
    if not all(ids) or len(set(ids)) != 4 or (container_ids is not None and ids != container_ids):
        return False
    for index, row in enumerate(observation["ranks"]):
        if (row.get("rank") != index or row.get("running") is not True or row.get("owned") is not True
                or row.get("files_verified") is not True or row.get("spec_id") != plan["spec_id"]):
            return False
    return True


if __name__ == "__main__":
    try:
        plan = container_runtime.validate_plan(serving.load_json(sys.argv[1]))
        observation = serving.load_json(sys.argv[2])
        status = sys.argv[3:] == ["--status"]
        ok = confirm(plan, observation, None if status else sys.argv[3:])
        if ok and status:
            print(json.dumps({**observation, "healthy": check(plan), "api_auth": True}, sort_keys=True))
        elif ok:
            ok = check(plan, complete=True)
    except (ValueError, OSError, TypeError, KeyError, IndexError, AttributeError):
        ok = False
    if not ok:
        sys.exit("Flare did not pass the rank, authentication, model or completion check.")
