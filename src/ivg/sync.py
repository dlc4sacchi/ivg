"""Daily check: did OpenPix or KovAPI change prices or lines in a big way?

Major = a route's price moved over 30%, a route disappeared or is no longer
reachable by the Auto key, or OpenPix added new lines for our models. The
baseline is the last accepted state (`ivg sync --accept`); the first run
accepts automatically.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import shutil
import subprocess
from pathlib import Path

from ivg import catalog, net, plan, pricing
from ivg.paths import IvgError, data_dir

MAJOR_MOVE = 0.30
# Lines seen and deliberately left out (2026-12-14). Anything else new is reported.
KNOWN_EXCLUDED = {
    "seedance-2.5-line-f",
    "seedance-2.5-line-l",
    "seedance-2.5-line-g",
    "seedance-2.5-line-g-fixed",
    "seedance-2.5-line-h",  # same line as 2.5flash-d
    "seedance-2.5-line-jm720",  # aliases of the JM-... names we use
    "seedance-2.5-line-jm720f",
    "seedance-2.5-line-jm480f",
    "seedance-2.5-line-jm1080",
    "seedance-2.5-flash-line-jm480f",
    "seedance-2.5-flash-line-jm720f",
}
LINE_PATTERN = re.compile(r"^(seedance-2\.5|2\.5flash|JM-seedance-2\.5|magi-)", re.IGNORECASE)


def _baseline_file() -> Path:
    return data_dir() / "sync-baseline.json"


def _samples(model: catalog.Model, route: catalog.Route, caps: dict) -> list[dict]:
    if model.kind == "image":
        return [{"kind": "image", "resolution": "1K", "quality": "low", "refs": []}]
    c = catalog.caps_for(route, caps) or {}
    out = []
    for res in c.get("resolutions") or []:
        for d in sorted({min(c.get("durations") or [5]), max(c.get("durations") or [5])}):
            out.append({"kind": "video", "duration": d, "resolution": res})
    return out


KOVAPI_LLMS_URL = "https://kovapi.com/llms.txt"


def kovapi_video_listing() -> dict[str, list[float] | None]:
    """USD amounts on each of our KovAPI video models' line in llms.txt (None: no longer listed)."""
    reply = net.call("GET", KOVAPI_LLMS_URL, timeout=60, max_bytes=8 * 1024 * 1024)
    if reply.status != 200:
        raise IvgError(f"KovAPI llms.txt HTTP {reply.status}", code="no_prices")
    lines = reply.body.decode("utf-8", "replace").splitlines()
    out = {}
    for call_id in pricing.KOVAPI_VIDEO_TABLE:
        line = next((x for x in lines if f"](https://kovapi.com/model/{call_id})" in x), None)
        if line is None:
            out[call_id] = None
            continue
        line = line.split(" official ")[0]  # our prices come before the vendor's list price
        out[call_id] = [float(x) for x in re.findall(r"\$(\d+(?:\.\d+)?)", line)]
    return out


def _kovapi_entry(model: catalog.Model, route: catalog.Route, listing: dict | None) -> dict:
    entry = {"model": model.id, "label": route.label, "prices": {}, "problems": [], "currency": "USD"}
    if model.kind == "image":
        try:
            entry["prices"]["1K"] = pricing.kovapi_image_usd(route.call_id, {"resolution": "1K", "quality": "low", "refs": 0},
                                                            pricing.kovapi_table(refresh=True)[0])
        except IvgError as error:
            entry["problems"].append(str(error))
        return entry
    if listing is None:
        return entry  # llms.txt unreachable: reported once below
    seen = listing.get(route.call_id)
    if seen is None:
        entry["problems"].append("KovAPI no longer lists it")
        return entry
    info = pricing.KOVAPI_VIDEO_TABLE[route.call_id]
    for res, usd in (info.get("per_clip") or info["rates"]).items():
        entry["prices"][res] = usd
        if not any(abs(usd - x) < 1e-6 for x in seen):
            entry["problems"].append(f"{res} ${usd:g} no longer on KovAPI's price list (now: {', '.join(f'${x:g}' for x in seen)})")
    return entry


def snapshot() -> dict:
    table, source = pricing.openpix_table(refresh=True)
    caps, caps_source = catalog.video_caps(refresh=True)
    routes = {}
    problems = []
    try:
        listing = kovapi_video_listing()
    except (IvgError, net.NetworkError) as error:
        listing = None
        problems.append(f"could not read KovAPI's model list: {error}")
    for model in catalog.IMAGE_MODELS + catalog.VIDEO_MODELS:
        for route in model.routes:
            if route.provider == "kovapi":
                routes[route.id] = _kovapi_entry(model, route, listing)
                continue
            entry = {"model": model.id, "label": route.label, "prices": {}, "problems": []}
            if model.kind == "video" and not catalog.caps_for(route, caps):
                entry["problems"].append("missing from /v1/videos/models")
            for sample in _samples(model, route, caps):
                key = f"{sample.get('duration', '')}s-{sample['resolution']}" if model.kind == "video" else "1K"
                try:
                    entry["prices"][key] = pricing.openpix_price(route.call_id, plan.image_usage(sample) if model.kind == "image"
                                                                 else {"seconds": sample["duration"], "resolution": sample["resolution"]}, table)["credits"]
                except IvgError as error:
                    entry["problems"].append(str(error))
                    break
            routes[route.id] = entry
    ours = {r.call_id for m in catalog.VIDEO_MODELS for r in m.routes if r.provider == "openpix"}
    listed = {e["model_name"] for e in table.get("data", [])} | set(caps)
    candidates = sorted(n for n in listed if LINE_PATTERN.search(n) and n not in ours and n not in KNOWN_EXCLUDED)
    return {
        "taken": dt.datetime.now().isoformat(timespec="seconds"),
        "pricing_version": table.get("pricing_version"),
        "price_source": source,
        "caps_source": caps_source,
        "routes": routes,
        "other_lines": candidates,
        "problems": problems,
    }


def check(accept: bool = False) -> dict:
    now = snapshot()
    path = _baseline_file()
    base = json.loads(path.read_text()) if path.is_file() else None
    changes, major = [], list(now.get("problems", []))
    for rid, entry in now["routes"].items():
        for problem in entry["problems"]:
            major.append(f"{entry['model']} {entry['label']}: {problem}")
        old = (base or {}).get("routes", {}).get(rid)
        if not old:
            continue
        for key, price in entry["prices"].items():
            before = old["prices"].get(key)
            if before is None or before == price:
                continue
            move = (price - before) / before if before else 1.0
            unit = "$" if entry.get("currency") == "USD" else "¥"
            line = f"{entry['model']} {entry['label']} {key}: {unit}{before:g} -> {unit}{price:g} ({move:+.0%})"
            (major if abs(move) > MAJOR_MOVE else changes).append(line)
    if base is not None:
        new_lines = sorted(set(now["other_lines"]) - set(base.get("other_lines", [])))
        for name in new_lines:
            major.append(f"new line listed by OpenPix: {name} (add by hand if wanted)")
    report = {
        "checked": now["taken"],
        "baseline": (base or {}).get("taken"),
        "pricing_version": now["pricing_version"],
        "sources": {"prices": now["price_source"], "lines": now["caps_source"]},
        "major": major,
        "minor": changes,
        "ok": not major,
    }
    if base is None or accept:
        path.write_text(json.dumps(now, ensure_ascii=False, indent=1))
        report["accepted"] = True
    return report


def report_text(report: dict) -> str:
    lines = [f"ivg sync {report['checked']} (baseline {report['baseline'] or 'none, taken now'})"]
    if report.get("accepted"):
        lines.append("Current state saved as the baseline.")
    if report["ok"] and not report["minor"]:
        lines.append("No changes.")
    for item in report["major"]:
        lines.append(f"MAJOR: {item}")
    for item in report["minor"]:
        lines.append(f"minor: {item}")
    if report.get("todoist"):
        lines.append(f"Todoist: {report['todoist']}")
    return "\n".join(lines)


def _reported_path() -> Path:
    return data_dir() / "sync-reported.json"


def already_reported(report: dict) -> bool:
    """True if this exact set of major changes already became a task (so a daily run stays quiet)."""
    path = _reported_path()
    try:
        return sorted(json.loads(path.read_text()).get("major", [])) == sorted(report["major"])
    except (OSError, ValueError):
        return False


def mark_reported(report: dict) -> None:
    _reported_path().write_text(json.dumps({"major": sorted(report["major"]), "at": dt.datetime.now().isoformat(timespec="seconds")}))


def todoist_task(report: dict) -> str:
    td = shutil.which("td") or str(Path.home() / ".local" / "bin" / "td")
    title = "ivg: OpenPix or KovAPI prices or lines changed, review the routes"
    description = "\n".join(["Found by `ivg sync --check`:"] + [f"- {m}" for m in report["major"]] +
                            ["", "After updating ivg (or deciding nothing changes), run `ivg sync --accept`."])
    try:
        proc = subprocess.run([td, "task", "add", title, "--due", "today", "--description", description],
                              capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as error:
        return f"could not add task: {error}"
    if proc.returncode != 0:
        return f"could not add task: {(proc.stderr or proc.stdout).strip()[:200]}"
    mark_reported(report)
    return "task added, due today"
