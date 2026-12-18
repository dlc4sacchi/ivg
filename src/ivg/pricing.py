"""Live prices: OpenPix public /api/pricing and KovAPI public /api/pricing.

OpenPix prices are in site credits. One credit costs ¥1 at top-up (checked at
checkout 2026-12-14), so credits are converted to zł with the NBP CNY rate.
"""

from __future__ import annotations

import json
import math
import time
from importlib import resources

from ivg import expr, net
from ivg.paths import IvgError, cache_dir

OPENPIX_PRICING_URL = "https://manxiaobai.top/api/pricing"
KOVAPI_PRICING_URL = "https://kovapi.com/api/pricing"
MAX_AGE = 3600

# Grok Imagine Image 2.0 bills by charge_milli, which is only known afterwards.
# OpenPix's published table (docs, 2026-12-14), in credits per image.
GROK_IMAGE_TABLE = {
    "low": {"1K": 0.070, "1.5K": 0.070, "2K": 0.083},
    "medium": {"1K": 0.083, "1.5K": 0.094, "2K": 0.105},
}
GROK_IMAGE_PER_REF = 0.0125


def _cached(name: str, url: str, refresh: bool, snapshot: str | None) -> tuple[dict, str]:
    path = cache_dir() / name
    stale = None
    if path.is_file():
        try:
            stale = json.loads(path.read_text())
        except ValueError:
            stale = None
    if stale and not refresh and time.time() - stale.get("_fetched", 0) < MAX_AGE:
        return stale, "cache"
    try:
        status, data = net.get_json(url, timeout=30, tries=2)
        if status == 200 and isinstance(data, dict) and data.get("data"):
            data["_fetched"] = time.time()
            path.write_text(json.dumps(data, ensure_ascii=False))
            return data, "live"
    except net.NetworkError:
        pass
    if stale:
        return stale, "cache-stale"
    if snapshot:
        text = resources.files("ivg.data").joinpath(snapshot).read_text(encoding="utf-8")
        return json.loads(text), "snapshot"
    raise IvgError(f"Could not read prices from {net.origin(url)} and nothing is cached.", code="no_prices")


def openpix_table(refresh: bool = False) -> tuple[dict, str]:
    return _cached("openpix-pricing.json", OPENPIX_PRICING_URL, refresh, "pricing-snapshot.json")


def kovapi_table(refresh: bool = False) -> tuple[dict, str]:
    return _cached("kovapi-pricing.json", KOVAPI_PRICING_URL, refresh, None)


def find_entry(table: dict, model_name: str) -> dict | None:
    for entry in table.get("data", []):
        if entry.get("model_name") == model_name:
            return entry
    return None


def auto_group(table: dict, entry: dict) -> str | None:
    """The group an Auto key uses: first of auto_groups the model is enabled in."""
    enabled = entry.get("enable_groups") or []
    for group in table.get("auto_groups") or []:
        if group in enabled:
            return group
    return None


def billing_expr(entry: dict) -> str | None:
    if entry.get("billing_expr"):
        return entry["billing_expr"]
    for variant in entry.get("billing_plugin_variants") or []:
        if variant.get("billing_expr"):
            return variant["billing_expr"]
    return None


def openpix_price(call_id: str, usage: dict, table: dict | None = None) -> dict:
    """Price in credits for one job on one OpenPix model ID."""
    if table is None:
        table, _ = openpix_table()
    entry = find_entry(table, call_id)
    if entry is None:
        raise IvgError(f"OpenPix no longer lists {call_id} in its prices.", code="route_unavailable")
    group = auto_group(table, entry)
    if group is None:
        raise IvgError(f"OpenPix's Auto key can no longer reach {call_id}.", code="route_unavailable")
    fixed = (entry.get("group_model_prices") or {}).get(group)
    if fixed is not None:
        return {"credits": float(fixed), "group": group, "method": "fixed group price", "tiers": []}
    if call_id.startswith("grok-imagine-image"):
        return {"credits": grok_image_credits(usage), "group": group, "method": "grok image table", "tiers": []}
    ratio = float((table.get("group_ratio") or {}).get(group, 1))
    formula = billing_expr(entry)
    if formula:
        value, tiers = expr.evaluate(formula, usage)
        return {"credits": round(value * ratio, 6), "group": group, "method": formula, "tiers": tiers}
    if entry.get("quota_type") == 1 and entry.get("model_price") is not None:
        return {
            "credits": round(float(entry["model_price"]) * ratio, 6),
            "group": group,
            "method": "per call",
            "tiers": [],
        }
    raise IvgError(f"Cannot work out the price of {call_id}.", code="no_prices")


def grok_image_credits(usage: dict) -> float:
    refs = int(usage.get("refs", 0))
    quality = usage.get("quality", "auto")
    if quality == "auto":
        quality = "medium" if refs else "low"
    resolution = usage.get("resolution", "1K")
    base = GROK_IMAGE_TABLE[quality][resolution]
    total = base + refs * GROK_IMAGE_PER_REF
    return math.ceil(round(total * 1000, 6)) / 1000


# KovAPI prices in USD, from its model docs (2026-12-18). The live price list (/api/pricing) only has
# images, and only one number per model ("listed"); the other tiers keep their documented gap above it.
_GPT_26 = {
    "low": {"1K": 0.03, "2K": 0.045, "4K": 0.06},
    "medium": {"1K": 0.04, "2K": 0.065, "4K": 0.09},
    "high": {"1K": 0.045, "2K": 0.08, "4K": 0.105},
    "xhigh": {"1K": 0.065, "2K": 0.125, "4K": 0.17},
    "max": {"1K": 0.12, "2K": 0.27, "4K": 0.355},
}
KOVAPI_IMAGE_TABLE = {
    "seedream-5.5": {"prices": {"low": {"1K": 0.02, "2K": 0.03}}, "per_ref": 0.008, "listed": 0.02},
    "grok-imagine-image-2.0": {"prices": {"low": {"1K": 0.015, "2K": 0.02}, "medium": {"1K": 0.025, "2K": 0.03}},
                               "per_ref": 0.001, "listed": 0.015},
    "nano-banana-3": {"prices": {"low": {"1K": 0.02, "2K": 0.03, "4K": 0.045, "8K": 0.09}}, "listed": 0.02},
    "gpt-image-2.6-sunburst": {"prices": _GPT_26, "per_ref": 0.006, "free_refs": 5, "listed": 0.04},
    "gpt-image-2.6-flare": {"prices": _GPT_26, "per_ref": 0.006, "free_refs": 5, "listed": 0.04},
    # one job = four pictures; ivg asks for fast mode ($0.055), the list shows relax ($0.045)
    "midjourney": {"prices": {"low": {"1K": 0.055}}, "listed": 0.045},
}


def _kovapi_quality(model: str, prices: dict, usage: dict) -> str:
    quality = usage.get("quality", "auto")
    if quality in prices:
        return quality
    if model == "grok-imagine-image-2.0":
        return "medium" if int(usage.get("refs", 0)) else "low"
    return "medium" if "medium" in prices else "low"


def kovapi_image_usd(model: str, usage: dict, table: dict | None = None) -> float:
    info = KOVAPI_IMAGE_TABLE.get(model)
    if info is None:
        raise IvgError(f"No KovAPI price for {model}.", code="no_prices")
    refs = int(usage.get("refs", 0))
    prices = info["prices"]
    tier = prices[_kovapi_quality(model, prices, usage)].get(usage.get("resolution", "1K"))
    if model == "midjourney":
        tier = prices["low"]["1K"]
    if tier is None:
        raise IvgError(f"KovAPI {model} has no {usage.get('resolution')} tier.", code="no_prices")
    shift = 0.0
    if table is None:
        try:
            table, _ = kovapi_table()
        except IvgError:
            table = None  # KovAPI unreachable and nothing cached: use the documented prices
    if table is not None:
        entry = find_entry(table, model)
        if entry is None:
            raise IvgError(f"KovAPI no longer lists {model}.", code="route_unavailable")
        if entry.get("model_price"):
            shift = float(entry["model_price"]) - info["listed"]
    extra = max(0, refs - info.get("free_refs", 0)) * info.get("per_ref", 0.0)
    return round(tier + shift + extra, 4)


# Video: USD per second of output by resolution, or per clip. Jobs with reference videos follow each
# model's own rule ("ref"): "sum" bills (output + reference seconds) at the "ref_rates" (or normal)
# rate; ("max", f) bills rate x f x max(2 x output, output + reference seconds) (Kling).
KOVAPI_VIDEO_TABLE = {
    "veo-3.1": {"per_clip": {"720p": 0.20, "1080p": 0.22}},
    "minimax-h3": {"rates": {"480p": 0.015, "768p": 0.025, "1080p": 0.036}, "ref": "sum"},
    "gemini-omni-1.2-flash": {"rates": {"720p": 0.035, "1080p": 0.05, "4k": 0.10}},
    "kling-4.0": {"rates": {"720p": 0.09, "1080p": 0.125}, "ref": ("max", 0.6)},
    "kling-4.0-flash": {"rates": {"720p": 0.06}, "ref": ("max", 2 / 3)},
    "seedance-2.5": {"rates": {"480p": 0.085, "720p": 0.19, "1080p": 0.46, "4k": 0.76}, "ref": "sum",
                     "ref_rates": {"480p": 0.054, "720p": 0.115, "1080p": 0.28, "4k": 0.47}},
    "seedance-2.5-flash": {"rates": {"480p": 0.06, "720p": 0.135}, "ref": "sum",
                           "ref_rates": {"480p": 0.035, "720p": 0.08}},
    "grok-imagine-video-1.5": {"rates": {"480p": 0.025, "720p": 0.04, "1080p": 0.06}},
    "happywan": {"rates": {"480p": 0.0371, "720p": 0.0742, "1080p": 0.1485}, "ref": "sum"},
}


def kovapi_video_usd(model: str, spec: dict) -> float:
    info = KOVAPI_VIDEO_TABLE.get(model)
    if info is None:
        raise IvgError(f"No KovAPI price for {model}.", code="no_prices")
    resolution, seconds = spec["resolution"], spec["duration"]
    if "per_clip" in info:
        if resolution not in info["per_clip"]:
            raise IvgError(f"KovAPI {model} has no {resolution}.", code="no_prices")
        return info["per_clip"][resolution]
    if resolution not in info["rates"]:
        raise IvgError(f"KovAPI {model} has no {resolution}.", code="no_prices")
    rate = info["rates"][resolution]
    videos = [r for r in spec.get("refs") or [] if r["type"] == "video"]
    if not videos or not info.get("ref"):
        return round(rate * seconds, 4)
    if any(r.get("seconds") is None for r in videos):
        raise IvgError("can't measure the reference video length, which KovAPI bills", code="no_prices")
    ref_seconds = sum(math.ceil(r["seconds"]) for r in videos)
    rule = info["ref"]
    if rule == "sum":
        return round(info.get("ref_rates", info["rates"])[resolution] * (seconds + ref_seconds), 4)
    _, factor = rule
    return round(rate * factor * max(2 * seconds, seconds + ref_seconds), 4)
