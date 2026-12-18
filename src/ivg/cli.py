"""ivg command line."""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from pathlib import Path

from ivg import __version__, catalog, engine, plan, pricing, store
from ivg.paths import IvgError

WAIT_LIMIT = 25 * 60
IMAGE_WAIT_LIMIT = 15 * 60


# --------------------------------------------------------------------------
# output helpers
# --------------------------------------------------------------------------


class Out:
    def __init__(self, as_json: bool):
        self.as_json = as_json

    def emit(self, data, text: str | None = None):
        if self.as_json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        elif text is not None:
            print(text)


def _job_text(v: dict) -> str:
    lines = [f"{v['id']}  {v['state']}  {v['model']} via {v['route']}  {v['price']}"]
    if v.get("provider_status"):
        extra = f", queue {v['queue_position']}" if v.get("queue_position") is not None else ""
        lines.append(f"  provider: {v['provider_status']}{extra}, {v['running_for_s']} s since sent")
    if v.get("message"):
        lines.append(f"  {v['message']}")
    for f in v.get("files") or []:
        lines.append(f"  file: {f}")
    if v.get("grid"):
        lines.append(f"  frames: {v['grid']}")
    if v.get("receipt"):
        lines.append(f"  receipt: {v['receipt']}")
    for m in v.get("mismatches") or []:
        lines.append(f"  check: {m}")
    return "\n".join(lines)


def _params(pairs: list[str] | None) -> dict:
    out = {}
    for pair in pairs or []:
        key, sep, value = pair.partition("=")
        if not sep or not key.strip():
            raise IvgError(f"--param needs key=value, got {pair!r}.", code="bad_param")
        out[key.strip().replace("-", "_")] = value
    return out


def _raw_image(args) -> dict:
    raw = {
        "model": args.model,
        "prompt": args.prompt,
        "refs": args.ref or [],
        "out": args.out,
        "aspect": args.aspect,
        "resolution": args.resolution,
        "size": args.size,
        "quality": args.quality,
        "format": args.format,
        "background": args.background,
        "complexity": args.complexity,
    }
    raw = {k: v for k, v in raw.items() if v is not None}
    raw["params"] = _params(args.param)
    return raw


def _raw_video(args) -> dict:
    raw = {
        "model": args.model,
        "prompt": args.prompt,
        "refs": args.ref or [],
        "out": args.out,
        "duration": args.duration,
        "resolution": args.resolution,
        "aspect": args.aspect,
        "audio": args.audio,
        "first_frame": args.first_frame,
        "last_frame": args.last_frame,
    }
    return {k: v for k, v in raw.items() if v is not None}


def _spec(kind: str, raw: dict) -> dict:
    return plan.image_spec(raw) if kind == "image" else plan.video_spec(raw)


def _quote_view(spec: dict, quote: dict) -> dict:
    return {
        "model": quote["model"],
        "kind": spec["kind"],
        "route": quote["route"]["label"],
        "price": plan.money(quote["price"]),
        "zl": round(quote["zl"], 4),
        "needs_confirmation": quote["over_limit"] or quote.get("backup_only", False),
        "backup_only": quote.get("backup_only", False),
        "alternatives": quote["alternatives"],
        "skipped": [{"route": s["label"], "why": s["why"]} for s in quote["skipped"]],
        "settings": {k: v for k, v in spec.items() if k not in ("kind", "model", "prompt", "refs", "out") and v not in (None, False)},
        "refs": [r["src"] for r in spec.get("refs") or []],
    }


def _quote_text(q: dict) -> str:
    if q.get("backup_only"):
        note = "  (OpenPix can't take it, so this is the backup: needs `ivg confirm`)"
    else:
        note = "  (over 3 zł: needs `ivg confirm`)" if q["needs_confirmation"] else ""
    lines = [f"{q['model']}: {q['price']} via {q['route']}" + note]
    if q["alternatives"]:
        main = [a for a in q["alternatives"] if not a.get("backup")]
        backup = [a for a in q["alternatives"] if a.get("backup")]
        if main:
            lines.append("  next cheapest: " + ", ".join(f"{a['label']} {plan.zl(a['zl'])}" for a in main))
        if backup:
            how = ("automatic with key up to 3 zł per job or batch" if q["kind"] == "image" else "needs `ivg confirm`")
            lines.append("  after an uncharged failure: " + ", ".join(f"{a['label']} {plan.zl(a['zl'])}" for a in backup)
                         + f" ({how})")
    for s in q["skipped"]:
        lines.append(f"  not {s['route']}: {', '.join(s['why'])}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------


def cmd_models(args, out: Out) -> int:
    if args.model:
        model = catalog.MODELS.get(args.model)
        if not model:
            raise IvgError(f"Unknown model {args.model!r}. Run `ivg models` for the list.", code="bad_model")
        data = _model_detail(model)
        out.emit(data, _model_detail_text(data))
        return 0
    rows = []
    for model in catalog.IMAGE_MODELS + catalog.VIDEO_MODELS:
        if args.kind and model.kind != args.kind:
            continue
        rows.append({"id": model.id, "kind": model.kind, "name": model.name, "maker": model.maker,
                     "default": model.default, "summary": model.summary, "from": _from_price(model)})
    text = []
    for kind in ("image", "video"):
        group = [r for r in rows if r["kind"] == kind]
        if not group:
            continue
        text.append(f"{kind.upper()} MODELS (ivg {kind} --model ID)")
        for r in group:
            tag = " (default)" if r["default"] else ""
            text.append(f"  {r['id']}{tag}: {r['summary']} From {r['from']}.")
    text.append("Details and settings: ivg models MODEL")
    out.emit(rows, "\n".join(text))
    return 0


def _from_price(model: catalog.Model) -> str:
    try:
        table, _ = pricing.openpix_table()
        if model.kind == "image":
            spec = {"kind": "image", "resolution": "1K", "quality": "low", "refs": []}
            price = plan.route_price(spec, model.routes[0], table)
            return plan.money(price) + (" per run (4 images)" if model.id == "mj-v8.2" else " per image")
        caps, _ = catalog.video_caps()
        best = None
        for route in model.routes:
            if route.backup:
                continue
            c = catalog.caps_for(route, caps)
            if not c:
                continue
            for res in c.get("resolutions") or []:
                d = min(c.get("durations") or [5])
                price = plan.route_price({"kind": "video", "duration": d, "resolution": res}, route, table)
                if best is None or price["zl"] < best[0]["zl"]:
                    best = (price, d, res)
        if best:
            return f"{plan.money(best[0])} ({best[1]} s {best[2]})"
    except IvgError:
        pass
    return "?"


def _route_rate(route: catalog.Route, caps: dict, table: dict) -> list[str]:
    c = catalog.caps_for(route, caps)
    if not c:
        return ["not listed by OpenPix right now"]
    rates = []
    for res in c.get("resolutions") or []:
        durations = c.get("durations") or [5]
        try:
            lo = plan.route_price({"kind": "video", "duration": durations[0], "resolution": res}, route, table)
            hi = plan.route_price({"kind": "video", "duration": durations[-1], "resolution": res}, route, table)
        except IvgError as error:
            return [str(error)]
        if abs(lo["amount"] - hi["amount"]) < 1e-9:
            rates.append(f"{res} {plan.money(lo)} per clip")
        else:
            per = hi["amount"] / durations[-1]
            zl_per = hi["zl"] / durations[-1]
            unit = "$" if lo["currency"] == "USD" else "¥"
            rates.append(f"{res} {unit}{per:.3f}/s = {zl_per:.3f} zł/s")
    return rates


def _model_detail(model: catalog.Model) -> dict:
    data = {
        "id": model.id,
        "kind": model.kind,
        "name": model.name,
        "maker": model.maker,
        "default": model.default,
        "summary": model.summary,
        "notes": model.notes,
        "references": model.refs,
    }
    table, price_source = pricing.openpix_table()
    data["price_source"] = price_source
    if model.kind == "image":
        data["settings"] = [p.describe() for p in model.params]
        spec = {"kind": "image", "resolution": "1K", "quality": "low", "refs": []}
        data["price"] = plan.money(plan.route_price(spec, model.routes[0], table))
        if model.id == "grok-imagine-image-2.0":
            data["price"] += " (low 1K; medium/2K/references cost more, see notes)"
            data["notes"] = model.notes + ["Low: 1K ¥0.070, 1.5K ¥0.070, 2K ¥0.083. Medium: ¥0.083 / ¥0.094 / ¥0.105."]
        backup = next((r for r in model.routes if r.backup), None)
        if backup:
            try:
                data["backup"] = {"line": backup.label, "note": backup.note,
                                  "price": plan.money(plan.route_price(spec, backup)) + " at 1K"}
            except IvgError as error:
                data["backup"] = {"line": backup.label, "note": backup.note, "price": f"(price unavailable: {error})"}
        data["usage"] = f'ivg image --model {model.id} --prompt "..." [--ref FILE|URL]... [--out DIR|FILE]'
        return data
    caps, caps_source = catalog.video_caps()
    limits = catalog.model_video_limits(model, caps)
    settings = []
    for p in model.params:
        d = p.describe()
        if p.name == "duration":
            d["choices"] = plan._ranges(limits["durations"])
        elif p.name == "resolution":
            d["choices"] = ["auto (768p up to 15 s, 672p at 20/30 s)"] if model.id == "minimax-h3" else limits["resolutions"]
            d["default"] = None if model.id == "minimax-h3" else ("720p" if "720p" in limits["resolutions"] else limits["resolutions"][0])
        elif p.name == "aspect":
            d["choices"] = limits["aspects"]
        elif p.name == "audio" and not limits["audio_switch"]:
            continue
        settings.append(d)
    settings.append({"name": "first_frame", "type": "file|url", "help": "Start frame image (not with reference files)."})
    settings.append({"name": "last_frame", "type": "file|url", "help": "End frame image (not with reference files)."})
    data["settings"] = settings
    data["caps_source"] = caps_source
    routes = []
    for route in model.routes:
        c = catalog.caps_for(route, caps) or {}
        media = c.get("media") or {}
        routes.append({
            "line": route.label,
            "id": route.id,
            "stable": not route.risky,
            "backup": route.backup,
            "note": route.note,
            "lengths": plan._ranges(c.get("durations") or []),
            "resolutions": c.get("resolutions"),
            "frames": "start+end" if media.get("last_frame") else ("start" if media.get("first_frame") else "none"),
            "sound_switch": bool(c.get("generate_audio")),
            "max_refs": {k: (media.get(f"reference_{k}") or {}).get("max", 0) for k in ("image", "video", "audio")},
            "price": _route_rate(route, caps, table),
        })
    data["routes"] = routes
    data["usage"] = (f'ivg video --model {model.id} --prompt "..." [--duration N] [--resolution R] [--aspect A] '
                     "[--ref FILE|URL]... [--first-frame F] [--last-frame F] [--out DIR|FILE]")
    return data


def _model_detail_text(d: dict) -> str:
    lines = [f"{d['id']}{' (default)' if d['default'] else ''}: {d['name']} by {d['maker']}", f"  {d['summary']}"]
    if d.get("price"):
        lines.append(f"  price: {d['price']}")
    lines.append("  settings:")
    for s in d["settings"]:
        extra = ""
        if s.get("choices") is not None:
            ch = s["choices"]
            extra = f" [{ch if isinstance(ch, str) else ', '.join(map(str, ch))}]"
        elif s.get("min") is not None:
            extra = f" [{s['min']:g}-{s['max']:g}]"
        default = f" default {s['default']}" if s.get("default") is not None else ""
        lines.append(f"    --{s['name'].replace('_', '-')}{extra}{default}: {s['help']}")
    refs = d["references"]
    lines.append("  references (--ref, cite as @image1 @video1 @audio1): " + ", ".join(f"{refs[k]} {k}" for k in ("image", "video", "audio") if refs.get(k)))
    for note in d["notes"]:
        lines.append(f"  note: {note}")
    if d.get("routes"):
        lines.append("  routes (ivg picks the cheapest that can do the job):" if len(d["routes"]) > 1 else "  route:")
        for r in d["routes"]:
            flag = "" if r["stable"] else " (may stop any time)"
            if r.get("backup"):
                flag = " (only after OpenPix fails, needs `ivg confirm`)"
            lines.append(f"    {r['line']}{flag}: {'; '.join(r['price'])}. {r['lengths']} s, {', '.join(r['resolutions'] or [])}, "
                         f"frames {r['frames']}, refs {r['max_refs']['image']}/{r['max_refs']['video']}/{r['max_refs']['audio']}"
                         + (", sound switch" if r["sound_switch"] else "") + (f". {r['note']}" if r["note"] else ""))
    if d.get("backup"):
        b = d["backup"]
        lines.append(f"  backup: {b['line']} {b['price']} ({b['note']}); automatic with key after an uncharged OpenPix failure up to 3 zł per job or batch.")
    if d["kind"] == "image" and d["id"] != "mj-v8.2":
        lines.append("  model settings not listed as flags go in --param key=value")
    if d["id"] == "mj-v8.2":
        lines.append("  Midjourney extras go in --param, e.g. --param stylize=250 --param sref=random")
    lines.append(f"  usage: {d['usage']}")
    return "\n".join(lines)


def cmd_prices(args, out: Out) -> int:
    table, price_source = pricing.openpix_table(refresh=args.refresh)
    caps, _ = catalog.video_caps(refresh=args.refresh)
    rows = []
    for model in catalog.IMAGE_MODELS + catalog.VIDEO_MODELS:
        if args.kind and model.kind != args.kind:
            continue
        if model.kind == "image":
            rows.append({"model": model.id, "kind": "image", "route": model.routes[0].label, "price": [_from_price(model)]})
            for route in model.routes[1:]:
                try:
                    price = plan.money(plan.route_price({"kind": "image", "resolution": "1K", "quality": "low", "refs": []}, route))
                    price += " per run (4 images)" if model.id == "mj-v8.2" else (
                        " per image at 1K, low quality" if model.id.startswith("gpt") else " per image at 1K")
                except IvgError as error:
                    price = str(error)
                rows.append({"model": model.id, "kind": "image", "route": route.label, "backup": True,
                             "price": [price + ", automatic with key after an uncharged OpenPix failure up to 3 zł per job or batch"]})
        else:
            for route in model.routes:
                rows.append({"model": model.id, "kind": "video", "route": route.label, "stable": not route.risky,
                             "backup": route.backup, "price": _route_rate(route, caps, table)})
    from ivg import rates

    cny = rates.rate("CNY")
    usd = rates.rate("USD")
    text = [f"Prices ({price_source}); 1 OpenPix credit = ¥1 = {cny['pln']:.4f} zł, KovAPI $1 = {usd['pln']:.4f} zł "
            f"(NBP {cny['date']})"]
    last = None
    for r in rows:
        if r["model"] != last:
            text.append(r["model"])
            last = r["model"]
        flag = "" if r.get("stable", True) else " (may stop any time)"
        if r["kind"] == "video" and r.get("backup"):
            flag = " (only after OpenPix fails, needs `ivg confirm`)"
        text.append(f"  {r['route']}{flag}: {'; '.join(r['price'])}")
    out.emit({"source": price_source, "cny_pln": cny, "rows": rows}, "\n".join(text))
    return 0


def store_has_kovapi() -> bool:
    from ivg.paths import has_kovapi_key

    return has_kovapi_key()


def cmd_price(args, out: Out) -> int:
    if args.batch:
        data = _batch_items(args.batch)
        quotes, total, video_total = [], 0.0, 0.0
        for index, (kind, raw) in enumerate(data["items"]):
            spec = _spec(kind, raw)
            q = plan.quote(spec)
            view = _quote_view(spec, q)
            view["index"] = index
            quotes.append(view)
            total += q["zl"]
            if kind == "video":
                video_total += q["zl"]
        result = {"jobs": quotes, "total_zl": round(total, 2), "video_zl": round(video_total, 2),
                  "needs_confirmation": video_total > plan.CONFIRM_ZL}
        text = [f"#{q['index']} {q['model']}: {q['price']} via {q['route']}" for q in quotes]
        text.append(f"total {plan.zl(total)} (videos {plan.zl(video_total)})"
                    + ("; over 3 zł: the batch needs one `ivg confirm`" if result["needs_confirmation"] else ""))
        out.emit(result, "\n".join(text))
        return 0
    kind = args.kind
    raw = _raw_image(args) if kind == "image" else _raw_video(args)
    if args.model:
        spec = _spec(kind, raw)
        q = _quote_view(spec, plan.quote(spec))
        out.emit(q, _quote_text(q))
        return 0
    # no model: compare every model of this kind that can do the job
    rows, text = [], []
    for model in catalog.IMAGE_MODELS if kind == "image" else catalog.VIDEO_MODELS:
        attempt = dict(raw, model=model.id)
        if kind == "image":
            attempt["params"] = {k: v for k, v in (raw.get("params") or {}).items() if model.param(k)}
            for key in ("size", "quality", "format", "background", "complexity", "resolution", "aspect"):
                if key in attempt and not model.param(key):
                    attempt.pop(key)
        try:
            spec = _spec(kind, attempt)
            q = plan.quote(spec)
            rows.append({"model": model.id, "ok": True, "route": q["route"]["label"], "price": plan.money(q["price"]), "zl": round(q["zl"], 4)})
        except IvgError as error:
            rows.append({"model": model.id, "ok": False, "why": str(error)})
    rows.sort(key=lambda r: (not r["ok"], r.get("zl", 0)))
    for r in rows:
        text.append(f"{r['model']}: {r['price']} via {r['route']}" if r["ok"] else f"{r['model']}: can't: {r['why']}")
    out.emit(rows, "\n".join(text))
    return 0


def _wait_jobs(ids: list[str], limit: float, batch: str | None = None) -> tuple[int, list[dict]]:
    """Silent wait. Exit code: 0 done, 1 failed, 2 needs confirmation, 3 still running."""
    deadline = time.monotonic() + limit
    while True:
        engine.tick(ids)
        jobs = [store.get(i) for i in ids]
        states = {j["state"] for j in jobs}
        if states & set(store.ATTENTION):
            return (2 if "needs_confirmation" in states else 1), jobs
        if all(j["state"] in store.FINAL for j in jobs):
            return (0 if states == {"done"} else 1), jobs
        if time.monotonic() >= deadline:
            return 3, jobs
        next_checks = [j.get("next_check", 0) for j in jobs if j["state"] in store.ACTIVE]
        pause = min([max(1.0, n - time.time()) for n in next_checks] or [3.0])
        time.sleep(min(pause, 10.0, max(0.5, deadline - time.monotonic())))


def _finish_wait(code: int, jobs: list[dict], out: Out, target: str) -> int:
    views = [engine.view(j) for j in jobs]
    word = {0: "done", 1: "failed", 2: "needs confirmation", 3: "still running"}[code]
    payload = {"target": target, "result": word, "jobs": views}
    if code == 3:
        payload["next"] = f"ivg wait {target}"
    text = [f"{target}: {word}"] + [_job_text(v) for v in views]
    if code == 3:
        text.append(f"Run `ivg wait {target}` again to keep waiting.")
    out.emit(payload, "\n".join(text))
    return code


def cmd_image(args, out: Out) -> int:
    spec = plan.image_spec(_raw_image(args))
    job = engine.create_job(spec)
    job = engine.step(job["id"], force=True)
    if args.no_wait or job["state"] in store.FINAL:
        if args.no_wait and job["state"] not in store.FINAL:
            v = engine.view(job)
            v["next"] = f"ivg wait {job['id']}"
            out.emit(v, _job_text(v) + f"\nRun `ivg wait {job['id']}` (in the background) to get the file.")
            return 0
        return _finish_wait(0 if job["state"] == "done" else 1, [job], out, job["id"])
    code, jobs = _wait_jobs([job["id"]], IMAGE_WAIT_LIMIT)
    return _finish_wait(code, jobs, out, job["id"])


def cmd_video(args, out: Out) -> int:
    spec = plan.video_spec(_raw_video(args))
    job = engine.create_job(spec, approved_in_chat=args.approved_in_chat)
    if job["state"] == "queued":
        job = engine.step(job["id"], force=True)
    if args.wait and job["state"] in store.ACTIVE:
        code, jobs = _wait_jobs([job["id"]], WAIT_LIMIT)
        return _finish_wait(code, jobs, out, job["id"])
    v = engine.view(job)
    if job["state"] in store.ACTIVE:
        v["next"] = f"ivg wait {job['id']}"
        out.emit(v, _job_text(v) + f"\nStarted. Run `ivg wait {job['id']}` as a background command to be woken when it ends.")
    else:
        out.emit(v, _job_text(v))
    return 0 if job["state"] not in ("failed", "unknown") else 1


def _batch_items(path: str) -> dict:
    try:
        data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise IvgError(f"Can't read batch file {path}: {error}", code="bad_batch") from error
    if isinstance(data, dict):
        jobs, default_out = data.get("jobs"), data.get("out")
    else:
        jobs, default_out = data, None
    if not isinstance(jobs, list) or not jobs:
        raise IvgError("A batch file is a JSON array of jobs (or {\"jobs\": [...]}).", code="bad_batch")
    items = []
    for index, item in enumerate(jobs):
        if not isinstance(item, dict):
            raise IvgError(f"Batch job #{index} is not an object.", code="bad_batch")
        item = dict(item)
        kind = item.pop("kind", None) or item.pop("type", None)
        if kind is None and item.get("model") in catalog.MODELS:
            kind = catalog.MODELS[item["model"]].kind
        if kind not in ("image", "video"):
            raise IvgError(f"Batch job #{index}: give \"kind\": \"image\" or \"video\" (or a model).", code="bad_batch")
        if default_out and not item.get("out"):
            item["out"] = default_out
        if "ref" in item and "refs" not in item:
            item["refs"] = item.pop("ref")
        items.append((kind, item))
    return {"items": items}


def cmd_batch(args, out: Out) -> int:
    data = _batch_items(args.file)
    specs, problems = [], []
    for index, (kind, raw) in enumerate(data["items"]):
        if args.out and not raw.get("out"):
            raw["out"] = args.out
        try:
            spec = _spec(kind, raw)
            specs.append((spec, plan.quote(spec)))
        except IvgError as error:
            problems.append(f"#{index}: {error}")
    if problems:
        raise IvgError("Batch not started, fix these first: " + " | ".join(problems), code="bad_batch")
    video_zl = sum(q["zl"] for s, q in specs if s["kind"] == "video")
    total_zl = sum(q["zl"] for _, q in specs)
    hold = video_zl > plan.CONFIRM_ZL and not args.approved_in_chat
    batch_id = store.new_id("b")
    jobs = []
    for spec, q in specs:
        held = hold and spec["kind"] == "video"
        job = engine.create_job(spec, approved_in_chat=args.approved_in_chat, batch=batch_id, hold=held, quote=q)
        jobs.append(job)
    store.insert_batch({"id": batch_id, "jobs": [j["id"] for j in jobs], "total_zl": round(total_zl, 4),
                        "video_zl": round(video_zl, 4), "approved_in_chat": args.approved_in_chat, "file": str(Path(args.file).resolve())})
    engine.tick([j["id"] for j in jobs if j["state"] == "queued"])
    views = [engine.view(store.get(j["id"])) for j in jobs]
    result = {"batch": batch_id, "jobs": views, "total_zl": round(total_zl, 2), "video_zl": round(video_zl, 2),
              "needs_confirmation": hold}
    text = [f"batch {batch_id}: {len(jobs)} jobs, total {plan.zl(total_zl)} (videos {plan.zl(video_zl)})"]
    text += [f"  {v['id']} {v['state']} {v['model']} {v['price']}" for v in views]
    if hold:
        result["next"] = f"ivg confirm {batch_id}"
        text.append(f"Videos total over 3 zł: run `ivg confirm {batch_id}` to start them, or `ivg drop {batch_id}`.")
    text.append(f"Run `ivg wait {batch_id}` as a background command to be woken when it ends.")
    out.emit(result, "\n".join(text))
    return 0


def _resolve_targets(target: str) -> tuple[list[str], str | None]:
    if target.startswith("b-"):
        batch = store.get_batch(target)
        return batch["jobs"], target
    store.get(target)
    return [target], None


def cmd_confirm(args, out: Out) -> int:
    jobs = engine.confirm(args.id, args.note)
    views = [engine.view(j) for j in jobs]
    out.emit(views, "\n".join(_job_text(v) for v in views) + f"\nRun `ivg wait {args.id}` as a background command to be woken when it ends.")
    return 0


def cmd_drop(args, out: Out) -> int:
    jobs = engine.drop(args.id)
    views = [engine.view(j) for j in jobs]
    out.emit(views, "\n".join(_job_text(v) for v in views) or "nothing to drop")
    return 0


def cmd_jobs(args, out: Out) -> int:
    states = None
    if args.state == "active":
        states = list(store.ACTIVE)
    elif args.state == "attention":
        states = list(store.ATTENTION)
    elif args.state:
        states = [args.state]
    since = None if args.all else time.time() - 7 * 86400
    jobs = store.find(states=states, batch=args.batch, limit=args.limit, since=since)
    engine.tick([j["id"] for j in jobs if j["state"] in store.ACTIVE])
    views = [engine.view(store.get(j["id"])) for j in jobs]
    text = [f"{v['id']}  {v['state']:<18} {v['model']:<24} {v['price']}" + (f"  {v['files'][0]}" if v.get("files") else "")
            for v in views] or ["no jobs"]
    out.emit(views, "\n".join(text))
    return 0


def cmd_status(args, out: Out) -> int:
    ids, batch = _resolve_targets(args.id)
    engine.tick([i for i in ids if store.get(i)["state"] in store.ACTIVE])
    for i in ids:
        if engine.late_checkable(store.get(i)):
            engine.step(i, force=True)
    views = [engine.view(store.get(i)) for i in ids]
    if batch:
        out.emit({"batch": batch, "jobs": views}, f"batch {batch}\n" + "\n".join(_job_text(v) for v in views))
    else:
        out.emit(views[0], _job_text(views[0]))
    return 0


def cmd_result(args, out: Out) -> int:
    ids, batch = _resolve_targets(args.id)
    data = []
    for i in ids:
        job = store.get(i)
        data.append({"id": i, "state": job["state"], "result": job.get("result"), "error": job.get("error"),
                     "events": job.get("events")})
    if not batch:
        data = data[0]
    out.emit(data, json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_wait(args, out: Out) -> int:
    ids, batch = _resolve_targets(args.id)
    limit = min(args.timeout or WAIT_LIMIT, 7200)
    code, jobs = _wait_jobs(ids, limit, batch)
    return _finish_wait(code, jobs, out, args.id)


def cmd_balance(args, out: Out) -> int:
    from ivg import rates
    from ivg.openpix import OpenPix

    data = {}
    try:
        credits = OpenPix().balance_credits()
        data["openpix"] = {"credits": round(credits, 4), "zl": round(rates.to_pln(credits, "CNY")[0], 2)}
    except Exception as error:  # noqa: BLE001 - shown to the agent
        data["openpix"] = {"error": str(error)}
    if store_has_kovapi():
        try:
            from ivg.kovapi import KovAPI

            usd = KovAPI().balance_usd()
            data["kovapi"] = {"usd": usd, "zl": round(rates.to_pln(usd, "USD")[0], 2)}
        except Exception as error:  # noqa: BLE001
            data["kovapi"] = {"error": str(error)}
    lines = []
    for name, info in data.items():
        if "error" in info:
            lines.append(f"{name}: can't read balance: {info['error']}")
        elif name == "openpix":
            lines.append(f"openpix: {info['credits']:.2f} credits (¥) = {info['zl']:.2f} zł")
        else:
            lines.append(f"kovapi: ${info['usd']:.2f} = {info['zl']} zł")
    out.emit(data, "\n".join(lines))
    return 0


def cmd_sync(args, out: Out) -> int:
    from ivg import sync

    report = sync.check(accept=args.accept)
    if args.todoist and report["major"]:
        if sync.already_reported(report):
            report["todoist"] = "same changes as the last task, not added again"
        else:
            report["todoist"] = sync.todoist_task(report)
    out.emit(report, sync.report_text(report))
    return 0


def cmd_worker(args, out: Out) -> int:
    stop = {"now": False}

    def handle(signum, frame):
        stop["now"] = True

    signal.signal(signal.SIGTERM, handle)
    signal.signal(signal.SIGINT, handle)
    with store.global_lock("worker"):
        while not stop["now"]:
            try:
                engine.tick()
            except Exception as error:  # noqa: BLE001 - keep the worker alive
                print(f"ivg worker: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
            if args.once:
                break
            for _ in range(int(args.interval * 2)):
                if stop["now"]:
                    break
                time.sleep(0.5)
    return 0


# --------------------------------------------------------------------------
# parser
# --------------------------------------------------------------------------


def _image_args(p: argparse.ArgumentParser, model_required: bool = False):
    p.add_argument("--model", "-m", help="Image model (default nano-banana-3). See `ivg models`.")
    p.add_argument("--prompt", "-p", required=True)
    p.add_argument("--ref", "-r", action="append", help="Reference image: file or https URL. Repeat. Cite as @image1, @image2.")
    p.add_argument("--aspect", help="Aspect ratio, e.g. 1:1, 16:9, 9:16.")
    p.add_argument("--resolution", help="Size tier, e.g. 1K, 2K, 4K (model-dependent).")
    p.add_argument("--size", help="Exact pixels WxH (GPT, Seedream).")
    p.add_argument("--quality", help="Model quality setting.")
    p.add_argument("--format", help="GPT only: png, jpeg, webp or gif.")
    p.add_argument("--background", help="GPT only: transparent.")
    p.add_argument("--complexity", help="GPT only: low, medium, high.")
    p.add_argument("--param", action="append", help="Other model setting as key=value (see `ivg models MODEL`).")
    p.add_argument("--out", "-o", help="Output folder, or file path. Default ~/ivg-output/YYYY-MM-DD/.")


def _video_args(p: argparse.ArgumentParser):
    p.add_argument("--model", "-m", help="Video model (default minimax-h3). See `ivg models`.")
    p.add_argument("--prompt", "-p", required=True)
    p.add_argument("--duration", "-d", type=int, help="Length in seconds.")
    p.add_argument("--resolution", help="480p, 720p, 1080p, 4k (model-dependent).")
    p.add_argument("--aspect", help="Aspect ratio, e.g. 16:9, 9:16, 1:1.")
    p.add_argument("--audio", choices=["on", "off"], help="Sound on/off, only where the model has a switch.")
    p.add_argument("--ref", "-r", action="append", help="Reference image/video/audio: file or https URL. Repeat. Cite as @image1 @video1 @audio1.")
    p.add_argument("--first-frame", help="Start frame image (file or https URL).")
    p.add_argument("--last-frame", help="End frame image (file or https URL).")
    p.add_argument("--out", "-o", help="Output folder, or file path. Default ~/ivg-output/YYYY-MM-DD/.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ivg",
        description="Make images and videos. Videos return a job id at once; images wait by default. "
                    "Prices in zł. Videos over 3 zł need `ivg confirm` unless the user approved in chat.",
    )
    parser.add_argument("--version", action="version", version=f"ivg {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name, help_text):
        p = sub.add_parser(name, help=help_text, description=help_text)
        p.add_argument("--json", action="store_true", help="JSON output.")
        return p

    p = add("models", "List models, or show one model's settings, limits, routes and prices.")
    p.add_argument("model", nargs="?")
    p.add_argument("--kind", choices=["image", "video"])
    p.set_defaults(func=cmd_models)

    p = add("prices", "Rate card for every model and route, in zł.")
    p.add_argument("--kind", choices=["image", "video"])
    p.add_argument("--refresh", action="store_true", help="Fetch prices now instead of the hourly cache.")
    p.set_defaults(func=cmd_prices)

    p = add("price", "Quote one job (no model: compare all models), or a batch file. Nothing is sent.")
    price_sub = p.add_subparsers(dest="kind")
    pi = price_sub.add_parser("image", help="Quote an image job.")
    pi.add_argument("--json", action="store_true")
    _image_args(pi)
    pi.set_defaults(func=cmd_price, batch=None)
    pv = price_sub.add_parser("video", help="Quote a video job.")
    pv.add_argument("--json", action="store_true")
    _video_args(pv)
    pv.set_defaults(func=cmd_price, batch=None)
    p.add_argument("--batch", help="Quote a batch file.")
    p.set_defaults(func=cmd_price)

    p = add("image", "Make an image. Waits for the file unless --no-wait.")
    _image_args(p)
    p.add_argument("--no-wait", action="store_true", help="Return the job id at once.")
    p.set_defaults(func=cmd_image)

    p = add("video", "Start a video. Returns a job id at once; use `ivg wait ID`.")
    _video_args(p)
    p.add_argument("--approved-in-chat", metavar="WHAT_USER_SAID", help="The user already approved this spend in chat: skip confirming. Quote their words.")
    p.add_argument("--wait", action="store_true", help="Wait for the result (up to 25 min).")
    p.set_defaults(func=cmd_video)

    p = add("batch", "Run a JSON batch file: one quote, one confirm if videos total over 3 zł.")
    p.add_argument("file")
    p.add_argument("--approved-in-chat", metavar="WHAT_USER_SAID")
    p.add_argument("--out", "-o", help="Default output folder for jobs without their own out.")
    p.set_defaults(func=cmd_batch)

    p = add("confirm", "Start a job or batch that waits for confirmation (price, or a new line after a failure).")
    p.add_argument("id")
    p.add_argument("--note", help="What the user said, kept in the receipt.")
    p.set_defaults(func=cmd_confirm)

    p = add("drop", "Cancel a job or batch that has not been sent.")
    p.add_argument("id")
    p.set_defaults(func=cmd_drop)

    p = add("jobs", "List recent jobs (last 7 days unless --all).")
    p.add_argument("--state", help="active, attention, or a state (queued, running, done, failed, ...).")
    p.add_argument("--batch")
    p.add_argument("--all", action="store_true")
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(func=cmd_jobs)

    p = add("status", "Show one job or batch now.")
    p.add_argument("id")
    p.set_defaults(func=cmd_status)

    p = add("wait", "Wait silently until a job/batch is done, failed or needs confirmation (max 25 min). "
                    "Exit 0 done, 1 failed, 2 needs confirmation, 3 still running. Run it in the background.")
    p.add_argument("id")
    p.add_argument("--timeout", type=int, help="Seconds (default 1500).")
    p.set_defaults(func=cmd_wait)

    p = add("result", "Full record of a finished job or batch: files, checks, receipt, events.")
    p.add_argument("id")
    p.set_defaults(func=cmd_result)

    p = add("balance", "Provider balances in zł.")
    p.set_defaults(func=cmd_balance)

    p = add("sync", "Check OpenPix prices and lines for big changes against the last accepted state.")
    p.add_argument("--check", action="store_true", help="Check only (default).")
    p.add_argument("--accept", action="store_true", help="Accept the current state as the new baseline.")
    p.add_argument("--todoist", action="store_true", help="On major changes, add a Todoist task due today.")
    p.set_defaults(func=cmd_sync)

    p = add("worker", "Background loop that checks running jobs and saves results (for the ivg-worker service).")
    p.add_argument("--once", action="store_true")
    p.add_argument("--interval", type=float, default=3.0)
    p.set_defaults(func=cmd_worker)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "price" and not args.batch and not getattr(args, "kind", None):
        parser.error("use `ivg price image ...`, `ivg price video ...` or `ivg price --batch FILE`")
    out = Out(getattr(args, "json", False))
    try:
        return args.func(args, out)
    except IvgError as error:
        payload = {"error": {"code": error.code, "message": str(error), **error.extra}}
        if out.as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"ivg: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
