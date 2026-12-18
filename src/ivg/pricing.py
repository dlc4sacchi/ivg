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


# KovAPI image prices in USD, from its model docs (2026-12-18). The live price list only gives the
# 1K low price (model_price); the other tiers keep the documented gap above it.
KOVAPI_IMAGE_TABLE = {
    "seedream-5.5": {"low": {"1K": 0.02, "2K": 0.03}, "per_ref": 0.008},
    "grok-imagine-image-2.0": {"low": {"1K": 0.015, "2K": 0.02}, "medium": {"1K": 0.025, "2K": 0.03}, "per_ref": 0.001},
}


def kovapi_image_usd(model: str, usage: dict, table: dict | None = None) -> float:
    prices = KOVAPI_IMAGE_TABLE.get(model)
    if prices is None:
        raise IvgError(f"No KovAPI price for {model}.", code="no_prices")
    refs = int(usage.get("refs", 0))
    quality = usage.get("quality", "auto")
    if quality not in ("low", "medium") or quality not in prices:
        quality = "medium" if (refs and "medium" in prices) else "low"
    tier = prices[quality].get(usage.get("resolution", "1K"))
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
            shift = float(entry["model_price"]) - prices["low"]["1K"]
    return round(tier + shift + refs * prices["per_ref"], 4)
