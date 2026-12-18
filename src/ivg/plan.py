"""Turn an agent's request into a checked job spec, pick a route, quote it."""

from __future__ import annotations

import re
from pathlib import Path

from ivg import catalog, pricing, rates
from ivg.catalog import Model, Param, Route
from ivg.paths import IvgError, has_kovapi_key
from ivg.refs import parse_ref

CONFIRM_ZL = 3.0

COMMON_KEYS = {"model", "prompt", "refs", "out", "params"}
VIDEO_KEYS = COMMON_KEYS | {
    "duration",
    "resolution",
    "aspect",
    "audio",
    "first_frame",
    "last_frame",
}


def _bool(value) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "y"):
        return True
    if text in ("0", "false", "no", "off", "n", ""):
        return False
    raise ValueError(f"not a yes/no value: {value!r}")


def coerce(param: Param, value):
    """Check and convert one parameter value. Raises IvgError."""
    name = param.name
    try:
        if param.kind == "bool":
            return _bool(value)
        if param.kind == "int":
            if isinstance(value, float) and not value.is_integer():
                raise ValueError
            number = int(str(value).strip())
            if param.min is not None and number < param.min or param.max is not None and number > param.max:
                raise IvgError(f"{name} must be between {param.min:g} and {param.max:g}.", code="bad_param")
            return number
        if param.kind == "float":
            number = float(value)
            if param.min is not None and number < param.min or param.max is not None and number > param.max:
                raise IvgError(f"{name} must be between {param.min:g} and {param.max:g}.", code="bad_param")
            return number
        if param.kind == "size":
            text = str(value).strip().lower()
            if text == "auto":
                return "auto"
            match = re.fullmatch(r"(\d{1,5})x(\d{1,5})", text)
            if not match:
                raise IvgError(f"{name} must be WIDTHxHEIGHT in pixels, e.g. 2048x1152.", code="bad_param")
            w, h = int(match.group(1)), int(match.group(2))
            if not (1 <= w <= 4096 and 1 <= h <= 4096):
                raise IvgError(f"{name}: each side must be 1-4096 pixels.", code="bad_param")
            if max(w, h) / min(w, h) > 3:
                raise IvgError(f"{name}: the ratio must be between 1:3 and 3:1.", code="bad_param")
            return f"{w}x{h}"
        if param.kind == "ref":
            return parse_ref(value, want="image", probe_media=False)
        if param.kind == "choice":
            text = str(value).strip()
            if param.choices:
                for choice in param.choices:
                    if text.lower() == str(choice).lower():
                        return choice
                raise IvgError(f"{name} must be one of: {', '.join(map(str, param.choices))}.", code="bad_param")
            return text
        text = str(value)
        if not text.strip():
            raise IvgError(f"{name} is empty.", code="bad_param")
        return text
    except ValueError as error:
        raise IvgError(f"{name}: invalid value {value!r}.", code="bad_param") from error


def _merge(raw: dict) -> dict:
    merged = {k: v for k, v in raw.items() if k != "params" and v is not None}
    for key, value in (raw.get("params") or {}).items():
        if value is not None:
            merged.setdefault(key, value)
    return merged


def _refs(raw: dict) -> list[dict]:
    refs = raw.get("refs") or []
    if isinstance(refs, (str, dict)):
        refs = [refs]
    return [parse_ref(r) for r in refs]


# --------------------------------------------------------------------------
# Image jobs
# --------------------------------------------------------------------------


def image_spec(raw: dict) -> dict:
    raw = _merge(raw)
    model = catalog.get_model(raw.get("model"), "image")
    allowed = COMMON_KEYS | {p.name for p in model.params}
    unknown = sorted(set(raw) - allowed)
    if unknown:
        names = ", ".join(p.name for p in model.params)
        raise IvgError(f"{model.id} has no setting {', '.join(unknown)}. Its settings: {names}.", code="bad_param")
    prompt = str(raw.get("prompt") or "").strip()
    if not prompt:
        raise IvgError("A prompt is required.", code="bad_param")
    spec: dict = {"kind": "image", "model": model.id, "prompt": prompt, "out": raw.get("out")}
    for param in model.params:
        if param.name in raw:
            spec[param.name] = coerce(param, raw[param.name])
        elif param.default is not None:
            spec[param.name] = param.default
    refs = _refs(raw)
    for ref in refs:
        if ref["type"] != "image":
            raise IvgError(f"{model.name} only takes reference images ({ref['src']} is {ref['type']}).", code="bad_ref")
    if len(refs) > model.refs["image"]:
        raise IvgError(f"{model.name} takes at most {model.refs['image']} reference images.", code="bad_ref")
    spec["refs"] = refs
    problem = catalog.check_tags(prompt, refs)
    if problem:
        raise IvgError(problem, code="bad_prompt")
    if model.check:
        problem = model.check(spec)
        if problem:
            raise IvgError(problem, code="bad_param")
    return spec


def image_usage(spec: dict) -> dict:
    return {"resolution": spec.get("resolution", "1K"), "quality": spec.get("quality", "auto"), "refs": len(spec["refs"])}


# --------------------------------------------------------------------------
# Video jobs
# --------------------------------------------------------------------------


def video_spec(raw: dict) -> dict:
    raw = _merge(raw)
    model = catalog.get_model(raw.get("model"), "video")
    allowed = set(VIDEO_KEYS)
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise IvgError(
            f"{model.id} has no setting {', '.join(unknown)}. Video settings: duration, resolution, aspect, audio, "
            "refs, first_frame, last_frame.",
            code="bad_param",
        )
    prompt = str(raw.get("prompt") or "").strip()
    if not prompt:
        raise IvgError("A prompt is required.", code="bad_param")
    caps, _ = catalog.video_caps()
    limits = catalog.model_video_limits(model, caps)
    refs = _refs(raw)
    spec: dict = {
        "kind": "video",
        "model": model.id,
        "prompt": prompt,
        "out": raw.get("out"),
        "refs": refs,
        "first_frame": parse_ref(raw["first_frame"], want="image", probe_media=False) if raw.get("first_frame") else None,
        "last_frame": parse_ref(raw["last_frame"], want="image", probe_media=False) if raw.get("last_frame") else None,
    }
    # duration
    image_count = sum(1 for r in refs if r["type"] == "image")
    if "duration" in raw:
        spec["duration"] = coerce(Param("duration", "int", ""), raw["duration"])
    elif model.id == "kling-4.0":
        spec["duration"] = 6 if image_count else 5
    elif model.id == "kling-4.0-flash":
        spec["duration"] = 11 if image_count else 5
    else:
        spec["duration"] = model.param("duration").default
    if spec["duration"] not in limits["durations"]:
        raise IvgError(f"{model.name} can't make {spec['duration']} s clips. Lengths: {_ranges(limits['durations'])} s.", code="bad_param")
    # resolution
    resolution = raw.get("resolution")
    if model.id == "minimax-h3":
        if resolution not in (None, "auto"):
            raise IvgError("MiniMax H3 sets its own resolution (768p up to 15 s, 672p at 20/30 s): leave --resolution out.", code="bad_param")
        spec["resolution"] = "768p" if spec["duration"] <= 15 else "672p"
    else:
        if resolution is None:
            resolution = "720p" if "720p" in limits["resolutions"] else limits["resolutions"][0]
        resolution = str(resolution).strip().lower()
        if resolution not in limits["resolutions"]:
            raise IvgError(f"{model.name} resolutions: {', '.join(limits['resolutions'])}.", code="bad_param")
        spec["resolution"] = resolution
    # aspect
    aspect = str(raw.get("aspect") or "16:9").strip()
    if aspect not in limits["aspects"]:
        raise IvgError(f"{model.name} aspect ratios: {', '.join(limits['aspects'])}.", code="bad_param")
    spec["aspect"] = aspect
    # audio
    audio = raw.get("audio")
    if audio is not None:
        audio = coerce(Param("audio", "choice", "", choices=["on", "off"]), "on" if audio is True else "off" if audio is False else audio)
        if not limits["audio_switch"]:
            raise IvgError(f"{model.name} has no sound switch: leave --audio out.", code="bad_param")
    spec["audio"] = audio
    # references
    for kind in ("image", "video", "audio"):
        count = sum(1 for r in refs if r["type"] == kind)
        cap = model.refs[kind]
        if count > cap:
            raise IvgError(
                f"{model.name} takes at most {cap} reference {kind}{'s' if cap != 1 else ''}"
                + (f" (you gave {count})." if cap else "."),
                code="bad_ref",
            )
    if (spec["first_frame"] or spec["last_frame"]) and refs:
        raise IvgError("Start/end frames can't be mixed with reference files: use one or the other.", code="bad_ref")
    problem = catalog.check_tags(prompt, refs)
    if problem:
        raise IvgError(problem, code="bad_prompt")
    if model.check:
        problem = model.check(spec)
        if problem:
            raise IvgError(problem, code="bad_param")
    return spec


def _ranges(values: list[int]) -> str:
    values = sorted(values)
    parts, start = [], None
    for i, v in enumerate(values):
        if start is None:
            start = v
        if i + 1 == len(values) or values[i + 1] != v + 1:
            parts.append(f"{start}-{v}" if v != start else str(v))
            start = None
    return ", ".join(parts)


def route_problems(spec: dict, route: Route, caps: dict) -> list[str]:
    c = catalog.caps_for(route, caps)
    if not c:
        return ["OpenPix doesn't list this line right now"]
    why = []
    refs = spec["refs"]
    counts = {k: sum(1 for r in refs if r["type"] == k) for k in ("image", "video", "audio")}
    if spec["duration"] not in (c.get("durations") or []):
        why.append(f"lengths {_ranges(c.get('durations') or [])} s only")
    if spec["resolution"] not in (c.get("resolutions") or []):
        why.append(f"{'/'.join(c.get('resolutions') or [])} only")
    if spec["aspect"] not in (c.get("aspect_ratios") or []):
        why.append("no " + spec["aspect"])
    if (c.get("needs") == "reference_image" or c.get("text_to_video") is False) and not counts["image"]:
        why.append("needs a reference image")
    media = c.get("media") or {}
    if spec.get("first_frame") and not media.get("first_frame"):
        why.append("no start frame")
    if spec.get("last_frame"):
        if not media.get("last_frame"):
            why.append("no end frame")
        elif not spec.get("first_frame") and not media.get("last_frame_alone"):
            why.append("an end frame needs a start frame")
    for kind in ("image", "video", "audio"):
        if counts[kind]:
            rule = media.get(f"reference_{kind}")
            if not rule:
                why.append(f"no reference {kind}s")
            elif counts[kind] > rule.get("max", 0):
                why.append(f"at most {rule['max']} reference {kind}s")
            if kind in ("video", "audio") and media.get(f"reference_{kind}_needs_image") and not counts["image"]:
                why.append(f"reference {kind} needs a reference image")
    if spec.get("audio") is not None:
        switch = c.get("generate_audio") or []
        if c.get("audio_always"):
            if spec["audio"] == "off":
                why.append("sound is always on")
        elif not switch:
            why.append("no sound switch")
        elif (spec["audio"] == "on") not in switch:
            why.append(f"sound can't be {spec['audio']}")
    if route.max_refs_total is not None and len(refs) > route.max_refs_total:
        why.append(f"at most {route.max_refs_total} reference files")
    if route.min_ref_video_pixels:
        for ref in refs:
            if ref["type"] == "video" and ref.get("pixels") and ref["pixels"] < route.min_ref_video_pixels:
                why.append("reference videos must be at least ~640x640 pixels")
                break
    if route.provider == "kovapi":
        why += kovapi_video_problems(spec, route, c)
    return why


# Reference video length per clip on KovAPI (seconds), from its docs.
KOVAPI_REF_VIDEO_SECONDS = {"minimax-h3": (2, 15), "kling-4.0": (3, 30), "kling-4.0-flash": (3, 30),
                            "seedance-2.5": (2, 30), "seedance-2.5-flash": (2, 30), "happywan": (2, 45)}


def kovapi_video_problems(spec: dict, route: Route, c: dict) -> list[str]:
    why = []
    refs = spec["refs"]
    images = sum(1 for r in refs if r["type"] == "image")
    videos = [r for r in refs if r["type"] == "video"]
    frames = spec.get("first_frame") or spec.get("last_frame")
    if frames and c.get("frames_max_duration") and spec["duration"] > c["frames_max_duration"]:
        why.append(f"start/end frames only up to {c['frames_max_duration']} s")
    if spec.get("last_frame") and c.get("last_frame_resolution") and spec["resolution"] != c["last_frame_resolution"]:
        why.append(f"an end frame only at {c['last_frame_resolution']}")
    if route.call_id == "grok-imagine-video-1.5":
        if images >= 2 and spec["duration"] > 10:
            why.append("with 2 or more reference images at most 10 s")
        if images and spec["resolution"] == "1080p":
            why.append("1080p is text-to-video only")
    if videos:
        low, high = KOVAPI_REF_VIDEO_SECONDS.get(route.call_id, (0, 1e9))
        known = [r["seconds"] for r in videos if r.get("seconds") is not None]
        if any(not low <= x <= high for x in known):
            why.append(f"reference videos must each be {low}-{high} s")
        if c.get("ref_video_seconds") and sum(known) > c["ref_video_seconds"] + 0.5:
            why.append(f"reference videos at most {c['ref_video_seconds']} s in total")
        if any(r.get("bytes", 0) > 50 * 1024 * 1024 for r in videos):
            why.append("reference videos up to 50 MB each")
        if any(r.get("mime") not in (None, "video/mp4", "video/quicktime") for r in videos):
            why.append("reference videos must be MP4 or MOV")
    if any(r["type"] == "audio" and r.get("local") for r in refs):
        why.append("reference audio must be an https link")
    return why


_GPT_KOV_ASPECTS = {"1:1", "3:4", "4:3", "2:3", "3:2", "9:16", "16:9", "4:5", "5:4", "1:2", "2:1", "9:21", "21:9", "1:3", "3:1"}
KOVAPI_IMAGE_RULES = {
    "seedream-5.5": {"resolutions": {"1K", "2K"}, "refs": 10,
                     "aspects": {"1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9", "9:21"}},
    "grok-imagine-image-2.0": {"resolutions": {"1K", "2K"}, "refs": 3,
                               "aspects": {"1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9", "2:1", "1:2"}},
    "nano-banana-3": {"resolutions": {"1K", "2K", "4K", "8K"}, "refs": 14,
                      "aspects": {"1:1", "3:4", "2:3", "9:16", "4:3", "3:2", "16:9", "4:5", "5:4", "21:9",
                                  "1:4", "4:1", "1:8", "8:1"}},
    "gpt-image-2.6-sunburst": {"resolutions": {"1K", "2K", "4K"}, "refs": 16, "aspects": _GPT_KOV_ASPECTS},
    "gpt-image-2.6-flare": {"resolutions": {"1K", "2K", "4K"}, "refs": 16, "aspects": _GPT_KOV_ASPECTS},
    "mj-v8.2": {"refs": 5},
}
MJ_KOVAPI_PROMPT_LIMIT = 1024


def image_route_problems(spec: dict, route: Route) -> list[str]:
    """Why a KovAPI image route can't take this job."""
    if route.provider != "kovapi":
        return []
    rules = KOVAPI_IMAGE_RULES.get(spec["model"], {})
    why = []
    if "resolutions" in rules and spec.get("resolution") not in rules["resolutions"]:
        why.append(f"only {'/'.join(sorted(rules['resolutions']))}")
    if spec.get("size") and spec["size"] != "auto":
        why.append("no exact pixel size")
    if "aspects" in rules and not spec.get("size") and spec.get("aspect") not in rules["aspects"]:
        why.append(f"no aspect {spec.get('aspect')}")
    if len(spec.get("refs") or []) > rules.get("refs", 0):
        why.append(f"at most {rules.get('refs', 0)} reference images")
    if spec.get("format") == "gif":
        why.append("no GIF")
    if spec["model"] == "mj-v8.2":
        from ivg.engine import mj_prompt  # the prompt KovAPI would get, settings included

        sref = str(spec.get("sref") or "")
        if any(isinstance(spec.get(k), dict) and spec[k].get("local") for k in ("oref", "dref")) or \
                (sref and Path(sref).expanduser().is_file()):
            why.append("oref/dref/sref images must be https links")
        if len(mj_prompt(spec)) >= MJ_KOVAPI_PROMPT_LIMIT:
            why.append(f"prompt with settings must be under {MJ_KOVAPI_PROMPT_LIMIT} characters")
    return why


def route_price(spec: dict, route: Route, table: dict | None = None) -> dict:
    if route.provider == "kovapi":
        usd = (pricing.kovapi_video_usd(route.call_id, spec) if spec["kind"] == "video"
               else pricing.kovapi_image_usd(route.call_id, image_usage(spec)))
        zl, rate = rates.to_pln(usd, "USD")
        return {"amount": usd, "currency": "USD", "zl": round(zl, 4), "rate": rate}
    usage = {"seconds": spec["duration"], "resolution": spec["resolution"]} if spec["kind"] == "video" else image_usage(spec)
    info = pricing.openpix_price(route.call_id, usage, table)
    zl, rate = rates.to_pln(info["credits"], "CNY")
    return {"amount": info["credits"], "currency": "credits", "zl": round(zl, 4), "rate": rate, "group": info["group"]}


def candidate_routes(spec: dict, model: Model) -> tuple[list[dict], list[dict]]:
    """(viable routes cheapest first, skipped routes with reasons)."""
    caps, _ = catalog.video_caps() if spec["kind"] == "video" else ({}, None)
    table, _ = pricing.openpix_table()
    viable, skipped = [], []
    for index, route in enumerate(model.routes):
        why = route_problems(spec, route, caps) if spec["kind"] == "video" else image_route_problems(spec, route)
        if route.provider == "kovapi" and not has_kovapi_key():
            why = ["no KovAPI key set up (~/.config/ivg/kovapi-key)"] + why
        if why:
            skipped.append({"route": route.id, "label": route.label, "why": why})
            continue
        try:
            price = route_price(spec, route, table)
        except IvgError as error:
            skipped.append({"route": route.id, "label": route.label, "why": [str(error)]})
            continue
        viable.append({"route": route.id, "label": route.label, "provider": route.provider, "call_id": route.call_id,
                       "risky": route.risky, "backup": route.backup, "note": route.note, "price": price, "_order": index})
    # backup routes always come last: they are only offered after the main route failed
    viable.sort(key=lambda r: (r["backup"], round(r["price"]["zl"], 4), r["risky"], r["_order"]))
    for r in viable:
        r.pop("_order", None)
    return viable, skipped


def find_route(model: Model, route_id: str) -> Route:
    for route in model.routes:
        if route.id == route_id:
            return route
    raise IvgError(f"Route {route_id} is no longer in ivg.", code="route_unavailable")


def quote(spec: dict, exclude: set[str] | None = None) -> dict:
    model = catalog.MODELS[spec["model"]]
    viable, skipped = candidate_routes(spec, model)
    if exclude:
        tried = [r for r in viable if r["route"] in exclude]
        viable = [r for r in viable if r["route"] not in exclude]
        skipped += [{"route": r["route"], "label": r["label"], "why": ["already tried"]} for r in tried]
    else:
        # a first attempt goes to a backup route only when no main route can take the job,
        # and then only after `ivg confirm` (see backup_only below)
        backups = [r for r in viable if r["backup"]]
        main = [r for r in viable if not r["backup"]]
        viable = main + backups
    if not viable:
        lines = "; ".join(f"{s['label']}: {', '.join(s['why'])}" for s in skipped)
        if len(model.routes) == 1 and len(skipped) == 1:
            raise IvgError(f"{model.name} can't do this: {', '.join(skipped[0]['why'])}.", code="no_route", skipped=skipped)
        raise IvgError(f"No route of {model.name} can do this job. {lines}", code="no_route", skipped=skipped)
    best = viable[0]
    needs = spec["kind"] == "video" and best["price"]["zl"] > CONFIRM_ZL
    return {
        "backup_only": not exclude and best["backup"],
        "model": model.id,
        "route": {k: best[k] for k in ("route", "label", "provider", "call_id", "risky", "note")},
        "price": best["price"],
        "zl": best["price"]["zl"],
        "over_limit": needs,
        "alternatives": [{"label": r["label"], "zl": r["price"]["zl"], "risky": r["risky"], "backup": r["backup"]}
                         for r in [x for x in viable[1:] if not x["backup"]][:3] + [x for x in viable[1:] if x["backup"]]],
        "skipped": skipped,
    }


def zl(value: float) -> str:
    return f"{value:.3f} zł" if value < 0.1 else f"{value:.2f} zł"


def money(price: dict) -> str:
    if price["currency"] == "USD":
        amount = price["amount"]
        return f"${amount:.3f} = {zl(price['zl'])}" if amount < 0.1 else f"${amount:.2f} = {zl(price['zl'])}"
    amount = price["amount"]
    text = f"¥{amount:.3f}" if amount < 0.1 else f"¥{amount:.2f}"
    return f"{text} = {zl(price['zl'])}"
