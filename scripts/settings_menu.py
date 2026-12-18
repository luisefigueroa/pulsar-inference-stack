"""Serve's one-launch editor. Only a completed review produces a settings file."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import tempfile
import textwrap

from model_library.state import checked_id
from release_spec import flare, launch_settings
from release_spec.schema import require_public_string
from scripts.terminal_format import TerminalWriter


BASIC = {
    "context_tokens": "Context per request",
    "max_concurrency": "Maximum concurrent requests",
    "kv_cache": "Cache per GPU",
    "api_port": "API port",
    "served_name": "Served name",
}
DECODING = "speculative_decoding"
ADVANCED = {
    DECODING: "Speculative decoding",
    "batch_tokens": "Batch token budget",
    "prefix_caching": "Prefix caching",
    "tool_parser": "Tool parser",
    "reasoning_parser": "Reasoning parser",
    "automatic_tool_choice": "Automatic tool choice",
}
LABELS = {**BASIC, **ADVANCED}


def label(key, value):
    if key == "kv_cache" and value and value["mode"] in flare.CACHE_MODES:
        return "Shared cache"
    return LABELS[key]


def display(key, value):
    if value is None:
        return "engine default"
    if isinstance(value, bool):
        return "on" if value else "off"
    if key == "kv_cache":
        if value["mode"] == "shared_tokens":
            return f"{value['tokens']:,} tokens"
        if value["mode"] in flare.CACHE_MODES:
            return f"{value['mode']} mode"
        return "automatic" if value["mode"] == "auto" else f"{value['bytes']:,} bytes"
    if value == {"enabled": False}:
        return "off"
    if isinstance(value, int) and key != "api_port":
        return f"{value:,}" + (" tokens" if key in ("context_tokens", "batch_tokens") else "")
    return str(value)


def options(control):
    """Return explicit choices. None means inherit. Free text never selects a parser."""
    if control["type"] == "mode":
        if control["choices"] != ["on", "off"]:
            raise ValueError("Expected only On and Off for speculative decoding.")
        return [(mode.capitalize(), mode) for mode in control["choices"]]
    choices = [("Use default", None)]
    if control["type"] == "boolean":
        choices.extend([("On", True), ("Off", False)])
    elif control["type"] == "cache":
        if "auto" in control["modes"]:
            choices.append(("Size automatically", {"mode": "auto"}))
        for mode in control["modes"]:
            if mode in flare.CACHE_MODES and mode != "shared_tokens":
                choices.append((f"Use {mode} mode", {"mode": mode}))
    elif control["type"] == "parser":
        choices = [("Use " + name, name) for name in control["choices"]]
        if control["can_disable"]:
            choices.append(("Off", {"enabled": False}))
    return choices


def prompt(key, control, current):
    if control["type"] == "string":
        return "Enter one public model name.", current or ""
    limit = control["maximum"]
    unit = LABELS[key]
    if key == "kv_cache":
        shared = "shared_tokens" in control["modes"]
        current = (current or {}).get("tokens" if shared else "bytes")
        unit = ("Shared cache in tokens for all requests and draft storage" if shared else "Cache in bytes per GPU")
    if key == "context_tokens":
        unit += " in tokens, including input and output"
    increase = control.get("reviewed_increase")
    if increase:
        hint = (f"{unit}. Enter {control['minimum']} to {control['reductions_through']} or {increase['context_tokens']}. "
                f"The increase needs exactly {increase['kv_cache']['bytes']} cache bytes per GPU "
                "and the other reviewed settings.")
    else:
        hint = f"{unit}. Enter {control['minimum']} to {limit}."
    return hint, "" if current is None else str(current)


def draft_plan(repo, plan, draft):
    """A recipe edit can invalidate the reviewed pair. Keep the operator's draft intact."""
    if not plan.get("has_mode_reviews") and DECODING not in plan["launch_controls"]:
        return plan
    if DECODING not in plan["launch_controls"] and not draft.keys() - launch_settings.SITE:
        return plan
    from scripts.release_consumer import load_release
    selected = load_release(repo, checked_id(plan["spec_id"]))
    return {**plan, "launch_controls": launch_settings.controls(selected, edits=draft)}


def rows(plan, draft, page):
    """Action, label, value, and optional input header and initial text."""
    controls = plan["launch_controls"]
    defaults = plan["launch_defaults"]
    conflict = DECODING in draft and DECODING not in controls
    if page not in ("main", "advanced"):
        if page not in controls:
            raise ValueError("This setting is locked for this launch.")
        yield "back", "Back", ""
        for i, (choice, _) in enumerate(options(controls[page])):
            yield f"{page}:{i}", choice, ""
        if page == "kv_cache":
            shared = "shared_tokens" in controls[page]["modes"]
            if shared or "bytes_per_gpu" in controls[page]["modes"]:
                choice = "Set shared tokens…" if shared else "Set bytes per GPU…"
                hint = "all requests and draft storage" if shared else ""
                yield page, choice, hint, *prompt(page, controls[page], draft.get(page, defaults.get(page)))
        return
    yield ("cancel", "Cancel", "") if page == "main" else ("back", "Back", "")
    for key in (BASIC if page == "main" else ADVANCED):
        if key == DECODING and conflict:
            yield DECODING + ":default", "Turn speculative decoding back on", "off lacks review for these settings"
            continue
        if key not in controls:
            continue
        current = draft.get(key, defaults.get(key))
        choice = label(key, current) + "…"
        hint = "default " + display(key, defaults[key]) if key in defaults else "engine default"
        if key in draft:
            hint = "this launch " + display(key, current) + " · " + hint
        if controls[key]["type"] in ("integer", "string"):
            yield key, choice, hint, *prompt(key, controls[key], current)
        else:
            yield "open:" + key, choice, hint
    if page == "main":
        review_hint = "check all settings together"
        locked = "speculative decoding needs paired review"
        if conflict or ADVANCED.keys() & controls.keys():
            changed = len(ADVANCED.keys() & draft.keys())
            hint = f"{changed} changed" if changed else "use recipe defaults"
            if conflict:
                hint = "speculative decoding off needs review"
            elif DECODING not in controls:
                hint = f"{changed} changed · {locked}" if changed else locked
            yield "open:advanced", "Advanced settings…", hint
        elif plan.get("engine") == "flare":
            review_hint = "preview only · no steps will run" if draft else "only recipe defaults can start"
        else:
            review_hint = locked
        yield "reset", "Reset changes", ""
        yield "review", "Review launch", review_hint


def card(writer, label, hint):
    lines = textwrap.wrap(label, width=writer.width - 2, break_on_hyphens=False)
    styled = [writer.paint(line, ["choice"] * len(line)) for line in lines]
    result = "\x1f  ".join(styled)
    for line in textwrap.wrap(hint, width=writer.width - 4, break_on_hyphens=False):
        result += "\x1f    " + line
    return result


def edit(plan, draft, action, text):
    key, _, index = action.partition(":")
    control = plan["launch_controls"].get(key)
    if action == DECODING + ":default" and not text and DECODING in draft:
        draft.pop(DECODING)
        return draft
    if control is None:
        raise ValueError("This setting is locked for this launch.")
    if key == DECODING and (text or index not in ("0", "1")):
        raise ValueError("Choose a speculative decoding mode from the menu.")
    if index:
        choices = options(control)
        if text or index not in {str(i) for i in range(len(choices))}:
            raise ValueError("Choose a value from the menu.")
        value = choices[int(index)][1]
    elif control["type"] == "string":
        if not text or not text.isascii() or not text.isprintable() or text.strip() != text:
            raise ValueError("Enter one public model name.")
        value = require_public_string(text, path="settings.served_name")
    else:
        if not re.fullmatch(r"[0-9]{1,19}", text) or not control["minimum"] <= int(text) <= control["maximum"]:
            raise ValueError(prompt(key, control, None)[0])
        value = int(text)
        if key == "api_port" and plan.get("engine") == "flare":
            flare.validate_api_port(value)
        increase = control.get("reviewed_increase")
        if increase and value > control["reductions_through"] and value != increase["context_tokens"]:
            raise ValueError(prompt(key, control, None)[0])
        if key == "kv_cache":
            if "shared_tokens" in control["modes"]:
                value = {"mode": "shared_tokens", "tokens": value}
            elif "bytes_per_gpu" in control["modes"]:
                value = {"mode": "bytes_per_gpu", "bytes": value}
            else:
                raise ValueError("This cache setting is locked for this launch.")
    if value is None or value == plan["launch_defaults"].get(key):
        draft.pop(key, None)
    else:
        draft[key] = value
    return draft


def review(repo, plan, draft, work):
    if not draft:
        return ""
    spec = checked_id(plan["spec_id"])
    from scripts.release_consumer import load_release
    selected = load_release(repo, spec)
    document = {"kind": launch_settings.KIND, "schema_version": launch_settings.SCHEMA_VERSION,
                "selected_spec_id": spec, "settings": draft}
    launch_settings.resolve(selected, document)
    # A different file per review keeps Cancel from changing any earlier review.
    with tempfile.NamedTemporaryFile("w", dir=work, prefix="settings-", suffix=".json", delete=False) as output:
        json.dump(document, output)
    return output.name


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--width", type=int)
    parser.add_argument("--page", default="main")
    parser.add_argument("--edit")
    parser.add_argument("--text", default="")
    parser.add_argument("--review", action="store_true")
    args = parser.parse_args()
    try:
        plan = json.loads(args.plan.read_text(encoding="utf-8"))
        draft = json.load(sys.stdin)
        if args.review:
            print(review(args.repo_root, plan, draft, args.plan.parent))
            return 0
        plan = draft_plan(args.repo_root, plan, draft)
        if args.edit:
            print(json.dumps(edit(plan, draft, args.edit, args.text)))
        else:
            writer = TerminalWriter(args.width)
            title = {"main": "Launch settings", "advanced": "Advanced settings"}.get(args.page)
            print(title or label(args.page, plan["launch_defaults"].get(args.page)))
            for action, choice, hint, *field in rows(plan, draft, args.page):
                # Neither catalog values nor site defaults can add rows or fields to Gum's input.
                if any(item and not item.isprintable() for item in (choice, hint, *field)):
                    raise ValueError("A setting contains a control character.")
                print(action, card(writer, choice, hint), *field, sep="\t")
    except (OSError, ValueError) as exc:
        TerminalWriter(args.width, stream=sys.stderr).emit(f"Check launch settings. {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
