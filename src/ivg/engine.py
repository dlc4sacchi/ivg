"""Job lifecycle: create, submit once, check, download, receipt.

Every paid request is sent at most once. When the outcome of a send is
unclear the job becomes `unknown` and is never resent automatically. Only a clearly uncharged
OpenPix image failure can automatically switch to KovAPI within the limit.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import math
import time
import uuid
from pathlib import Path

from ivg import catalog, media, net, plan, store
from ivg.openpix import OpenPix, Rejected, Uncertain
from ivg.paths import IvgError, default_output_dir, has_kovapi_key

MAX_INFLIGHT = {("openpix", "video"): 4, ("openpix", "image"): 6, ("kovapi", "image"): 4, ("kovapi", "video"): 4}
VIDEO_RUNNING_LIMIT = 6 * 3600
IMAGE_RUNNING_LIMIT = 45 * 60
# A job past its running limit becomes `unknown`, but ivg keeps asking about it
# (read-only, never resending) so a late finish is still downloaded in time.
LATE_WINDOW = 24 * 3600
LATE_INTERVAL = 600
# A finished job whose download keeps failing gives up after this long.
DOWNLOAD_RETRY = 60
DOWNLOAD_GIVE_UP = 3600
MEDIA_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4"}


def _now() -> float:
    return time.time()


def _event(job: dict, what: str) -> None:
    job.setdefault("events", []).append({"at": round(_now(), 1), "what": what})


# --------------------------------------------------------------------------
# Creating jobs
# --------------------------------------------------------------------------


def _resolve_out(out: str | None) -> dict:
    if out:
        path = Path(out).expanduser().resolve()
        if path.suffix.lower() in MEDIA_SUFFIXES:
            return {"file": str(path)}
        return {"dir": str(path)}
    return {"dir": str(default_output_dir())}


def create_job(spec: dict, *, approved_in_chat: str | None = None, batch: str | None = None,
               hold: bool = False, quote: dict | None = None) -> dict:
    quote = quote or plan.quote(spec)
    kind = spec["kind"]
    job = {
        "id": store.new_id("i" if kind == "image" else "v"),
        "batch": batch,
        "kind": kind,
        "state": "queued",
        "spec": spec,
        "route": quote["route"],
        "price": quote["price"],
        "quote": {"alternatives": quote["alternatives"], "skipped": quote["skipped"]},
        "out": _resolve_out(spec.get("out")),
        "tried": [],
        "remote": {},
        "events": [],
    }
    if quote.get("backup_only") and not approved_in_chat and not hold:
        skipped = "; ".join(f"{s['label']}: {', '.join(s['why'])}" for s in quote["skipped"])
        job["state"] = "needs_confirmation"
        job["attention"] = {
            "reason": "backup_only",
            "message": f"OpenPix can't take this job ({skipped}). {quote['route']['label']} can, at "
                       f"{plan.money(quote['price'])}. Run `ivg confirm {job['id']}` to send it there, or `ivg drop {job['id']}`.",
        }
    elif kind == "image":
        job["approval"] = {"how": "image (no confirmation needed)"}
    elif approved_in_chat:
        job["approval"] = {"how": "approved in chat", "text": approved_in_chat, "at": _now()}
    elif hold:
        job["state"] = "needs_confirmation"
        job["attention"] = {"reason": "batch", "message": f"Part of batch {batch}: confirm the batch."}
    elif quote["over_limit"]:
        job["state"] = "needs_confirmation"
        job["attention"] = {
            "reason": "over_limit",
            "message": f"{plan.money(quote['price'])} is over {plan.CONFIRM_ZL:.0f} zł. "
                       f"Run `ivg confirm {job['id']}` to start it, or `ivg drop {job['id']}`.",
        }
    else:
        job["approval"] = {"how": f"under {plan.CONFIRM_ZL:.0f} zł"}
    _event(job, f"created: {quote['route']['label']} {plan.money(quote['price'])}")
    store.insert(job)
    return job


def confirm(job_id: str, note: str | None = None) -> list[dict]:
    if job_id.startswith("b-"):
        batch = store.get_batch(job_id)
        done = []
        for job in store.find(batch=job_id, limit=0):
            if job["state"] == "needs_confirmation":
                done.extend(confirm(job["id"], note))
        if not done:
            raise IvgError(f"Nothing in batch {job_id} is waiting for confirmation.", code="nothing_to_confirm")
        batch["confirmed_at"] = _now()
        store.save_batch(batch)
        return done
    with store.job_lock(job_id, wait=True):
        job = store.get(job_id)
        if job["state"] != "needs_confirmation":
            raise IvgError(f"{job_id} is {job['state']}, not waiting for confirmation.", code="nothing_to_confirm")
        attention = job.get("attention") or {}
        if attention.get("reason") == "fallback":
            nxt = attention["next"]
            _switch_route(job, nxt)
            _event(job, f"confirmed switch to {nxt['route']['label']} {plan.money(nxt['price'])}")
        else:
            _event(job, "confirmed")
        job["approval"] = {"how": "confirmed with ivg confirm", "text": note, "at": _now()}
        job.pop("attention", None)
        job.pop("error", None)
        job["state"] = "queued"
        store.save(job)
    return [step(job_id)]


def drop(job_id: str) -> list[dict]:
    if job_id.startswith("b-"):
        store.get_batch(job_id)
        out = []
        for job in store.find(batch=job_id, limit=0):
            if job["state"] in ("needs_confirmation", "queued"):
                out.extend(drop(job["id"]))
        return out
    with store.job_lock(job_id, wait=True):
        job = store.get(job_id)
        if job["state"] not in ("needs_confirmation", "queued", "unknown"):
            raise IvgError(
                f"{job_id} is {job['state']}: it was already sent and can't be dropped.",
                code="cannot_drop",
            )
        job["state"] = "dropped"
        _event(job, "dropped")
        store.save(job)
    return [job]


# --------------------------------------------------------------------------
# Stepping jobs
# --------------------------------------------------------------------------


def late_checkable(job: dict) -> bool:
    """An `unknown` job that only ran past its time limit: still safe to ask about."""
    remote = job.get("remote") or {}
    return (job["state"] == "unknown" and bool(remote.get("timed_out"))
            and _now() - (remote.get("sent_at") or job["created"]) < LATE_WINDOW)


def tick(job_ids: list[str] | None = None) -> None:
    """Only the worker passes None. An empty selection must never start other jobs."""
    if job_ids is None:
        jobs = store.find(states=(*store.ACTIVE, "unknown"), limit=0)
    else:
        jobs = [store.get(j) for j in job_ids]
    # oldest first so queued work starts in order
    for job in sorted(jobs, key=lambda j: j["created"]):
        if job.get("next_check", 0) > _now():
            continue
        if job["state"] in store.ACTIVE or late_checkable(job):
            try:
                step(job["id"])
            except IvgError:
                pass


def step(job_id: str, force: bool = False) -> dict:
    with store.job_lock(job_id) as mine:
        job = store.get(job_id)
        if not mine:
            return job
        if not force and job.get("next_check", 0) > _now():
            return job
        try:
            if job["state"] == "queued":
                return _submit(job)
            if job["state"] == "submitting":
                return _recover(job)
            if job["state"] == "running":
                return _poll(job)
            if late_checkable(job):
                return _late_poll(job)
        except net.NetworkError as error:
            job["next_check"] = _now() + 15
            job["last_network_error"] = str(error)[:300]
            store.save(job)
        return job


def _submit(job: dict) -> dict:
    provider, kind = job["route"]["provider"], job["kind"]
    inflight = store.count(("submitting", "running"), kind=kind, provider=provider)
    if inflight >= MAX_INFLIGHT.get((provider, kind), 4):
        job["next_check"] = _now() + 5
        store.save(job)
        return job
    if not store.claim(job["id"], "queued", "submitting"):
        return store.get(job["id"])
    job["state"] = "submitting"
    try:
        if provider == "kovapi":
            return _submit_kovapi(job)
        if kind == "image":
            return _submit_image(job)
        return _submit_video(job)
    except Rejected as error:
        return _refused(job, error)
    except Uncertain as error:
        return _unknown(job, f"the send may or may not have reached the provider ({error})")
    except (IvgError, net.NetworkError, OSError) as error:
        # Nothing paid was sent yet (uploads or preparation failed).
        job["state"] = "failed"
        job["error"] = f"Could not prepare the job, nothing was charged: {error}"
        _event(job, job["error"])
        store.save(job)
        return job


def _recover(job: dict) -> dict:
    """A job left in `submitting` by a process that died."""
    remote = job.get("remote") or {}
    if job["kind"] == "video" and job["route"]["provider"] == "openpix" and remote.get("request_id"):
        job["state"] = "running"
        _event(job, "resuming: checking the original order receipt")
        store.save(job)
        return job
    if remote.get("task_id") or remote.get("kov_id"):
        job["state"] = "running"
        store.save(job)
        return job
    if not remote.get("sending"):
        job["state"] = "failed"
        job["error"] = "Stopped before sending, nothing was charged. Run the job again."
        store.save(job)
        return job
    return _unknown(job, "ivg stopped while sending this job")


def _unknown(job: dict, why: str, late: bool = False) -> dict:
    job["state"] = "unknown"
    remote = job.setdefault("remote", {})
    if late:
        remote["timed_out"] = True
        job["next_check"] = _now() + LATE_INTERVAL
        until = dt.datetime.fromtimestamp((remote.get("sent_at") or job["created"]) + LATE_WINDOW).strftime("%Y-%m-%d %H:%M")
        job["error"] = (
            f"The provider took this job but {why}. It was paid once and ivg will not resend it. "
            f"ivg keeps checking it every {LATE_INTERVAL // 60} minutes until {until} and saves the result if it finishes "
            f"(`ivg status {job['id']}` checks now). `ivg drop {job['id']}` stops that."
        )
    else:
        remote.pop("timed_out", None)
        job["error"] = (
            f"Unclear whether the provider took this job: {why}. ivg will not resend it, to avoid paying twice. "
            f"Check `ivg balance` or the provider's log; if nothing was made, run it again. `ivg drop {job['id']}` clears it."
        )
    _event(job, "unknown: " + why)
    store.save(job)
    return job


def _refused(job: dict, error: Rejected) -> dict:
    label = job["route"]["label"]
    if error.status == 402 or "quota" in error.code.lower() or "insufficient" in error.message.lower():
        job["state"] = "failed"
        job["error"] = f"Not enough balance on {job['route']['provider']}: top up, then run the job again. ({error.message})"
        _event(job, job["error"])
        store.save(job)
        return job
    if error.status in (401, 403):
        job["state"] = "failed"
        job["error"] = f"The {job['route']['provider']} key was refused ({error.message})."
        _event(job, job["error"])
        store.save(job)
        return job
    if error.status == 429:
        job["state"] = "queued"
        job["next_check"] = _now() + 30
        _event(job, f"{label} is busy (429), will try again")
        store.save(job)
        return job
    return _line_failed(job, f"{label} refused the job before starting it, nothing was charged: {error.message}", uncharged=True)


def _switch_route(job: dict, nxt: dict) -> None:
    job.update(route=nxt["route"], price=nxt["price"], remote={}, next_check=0)


def _auto_backup(job: dict, nxt: dict) -> bool:
    if (job["kind"] != "image" or job["route"]["provider"] != "openpix"
            or job.get("remote", {}).get("timed_out")
            or nxt["route"]["provider"] != "kovapi" or not has_kovapi_key()):
        return False

    # Serialize the price check and reservation across the worker and CLI.
    with store.global_lock("backup"):
        total = nxt["price"]["zl"]
        if job.get("batch"):
            try:
                batch = store.get_batch(job["batch"])
            except IvgError:
                return False  # batch creation has not finished
            jobs = store.find(batch=job["batch"], limit=0)
            if set(batch["jobs"]) != {j["id"] for j in jobs}:
                return False
            total = math.fsum(total if j["id"] == job["id"] else j["price"]["zl"] for j in jobs)
        if not 0 <= total <= plan.CONFIRM_ZL:
            return False
        _switch_route(job, nxt)
        job["state"] = "queued"
        job["approval"] = {"how": "automatic KovAPI backup", "total_zl": total, "at": _now()}
        _event(job, f"automatic switch to KovAPI at {plan.money(job['price'])}")
        store.save(job)
        return True


def _line_failed(job: dict, reason: str, *, uncharged: bool = False) -> dict:
    model = catalog.MODELS[job["spec"]["model"]]
    job.setdefault("tried", []).append(job["route"]["route"])
    _event(job, reason)
    if len(model.routes) > 1:
        try:
            nxt = plan.quote(job["spec"], exclude=set(job["tried"]))
        except IvgError:
            nxt = None
        if nxt:
            if uncharged and _auto_backup(job, nxt):
                return job
            job["state"] = "needs_confirmation"
            job["attention"] = {
                "reason": "fallback",
                "message": f"{reason}. Next line: {nxt['route']['label']} at {plan.money(nxt['price'])}. "
                           f"Run `ivg confirm {job['id']}` to send it there, or `ivg drop {job['id']}`.",
                "next": {"route": nxt["route"], "price": nxt["price"]},
            }
            store.save(job)
            return job
        reason += ". No other line can do this job"
    job["state"] = "failed"
    job["error"] = reason
    store.save(job)
    return job


# ----------------------------------------------------------------- images


def _data_url(ref: dict) -> str:
    if not ref.get("local"):
        return ref["url"]
    data = Path(ref["path"]).read_bytes()
    return f"data:{ref['mime']};base64,{base64.b64encode(data).decode('ascii')}"


def _inline_bytes(ref: dict) -> tuple[str, str]:
    """(mime, base64) of a reference, downloading URL references."""
    if ref.get("local"):
        return ref["mime"], base64.b64encode(Path(ref["path"]).read_bytes()).decode("ascii")
    reply = net.call("GET", ref["url"], timeout=60, max_bytes=25 * 1024 * 1024)
    if reply.status != 200:
        raise IvgError(f"Could not fetch reference {ref['url']} (HTTP {reply.status}).", code="bad_ref")
    kind = net.sniff_image(reply.body[:64])
    mime = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}[kind]
    return mime, base64.b64encode(reply.body).decode("ascii")


def pixels(aspect: str, long_side: int) -> str:
    a, b = (float(x) for x in aspect.split(":"))
    if a >= b:
        w, h = long_side, long_side * b / a
    else:
        w, h = long_side * a / b, long_side
    return f"{int(round(w / 16) * 16)}x{int(round(h / 16) * 16)}"


def _public_url(client: OpenPix, value: str) -> str:
    if value.startswith("https://"):
        return value
    path = Path(value).expanduser()
    if path.is_file():
        from ivg.refs import parse_ref

        ref = parse_ref(str(path), want="image", probe_media=False)
        return client.upload(Path(ref["path"]), ref["mime"])
    return value


def build_image_request(job: dict, client: OpenPix | None) -> tuple[str, dict, bool]:
    """('async'|'gemini', body, edit)."""
    spec, call_id = job["spec"], job["route"]["call_id"]
    model = spec["model"]
    refs = spec["refs"]
    if model == "nano-banana-3":
        parts: list[dict] = [{"text": spec["prompt"]}]
        for ref in refs:
            mime, data = _inline_bytes(ref)
            parts.append({"inlineData": {"mimeType": mime, "data": data}})
        body = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "responseModalities": ["TEXT", "IMAGE"],
                "imageConfig": {"aspectRatio": spec["aspect"], "imageSize": spec["resolution"]},
            },
        }
        return "gemini", body, False
    body: dict = {"model": call_id, "prompt": spec["prompt"], "n": 1}
    if model.startswith("gpt-image-2.6"):
        if spec.get("format") == "gif":
            body["size"] = "auto"
        elif spec.get("size"):
            body["size"] = spec["size"]
        else:
            body["size"] = pixels(spec["aspect"], {"1K": 1024, "2K": 2048, "4K": 4096}[spec["resolution"]])
        body["quality"] = spec.get("quality", "max")
        body["output_format"] = spec.get("format", "png")
        for key in ("complexity", "background"):
            if spec.get(key):
                body[key] = spec[key]
        if refs:
            body["images"] = [{"image_url": _data_url(r)} for r in refs]
        return "async", body, bool(refs)
    if model == "grok-imagine-image-2.0":
        body["size"] = pixels(spec["aspect"], {"1K": 1024, "1.5K": 1536, "2K": 2048}[spec["resolution"]])
        if spec.get("quality") and spec["quality"] != "auto":
            body["quality"] = spec["quality"]
        if refs:
            body["images"] = [{"image_url": _data_url(r)} for r in refs]
        return "async", body, bool(refs)
    if model == "seedream-5.5":
        if spec.get("size"):
            body["size"] = spec["size"]
        else:
            body["size"] = spec["aspect"]
            body["resolution"] = spec["resolution"]
        if refs:
            body["images"] = [_data_url(r) for r in refs]
        return "async", body, False
    if model == "mj-v8.2":
        body["size"] = spec["aspect"]
        numeric = {"quality": float, "stylize": int, "chaos": int, "weird": int, "exp": int, "seed": int,
                   "iw": float, "ow": int, "sw": int, "dw": int, "sv": int}
        for key, cast in numeric.items():
            if spec.get(key) is not None:
                body[key] = cast(spec[key])
        for key in ("raw", "tile"):
            if spec.get(key) is not None:
                body[key] = bool(spec[key])
        if spec.get("negative_prompt"):
            body["negative_prompt"] = spec["negative_prompt"]
        for key in ("oref", "dref"):
            if spec.get(key):
                ref = spec[key]
                body[key] = ref["url"] if not ref.get("local") else (client.upload(Path(ref["path"]), ref["mime"]) if client else "<upload>")
        if spec.get("sref"):
            body["sref"] = _public_url(client, spec["sref"]) if client else spec["sref"]
        if refs:
            body["images"] = [_data_url(r) for r in refs]
        return "async", body, False
    raise IvgError(f"No request builder for {model}.", code="internal")


def _submit_image(job: dict) -> dict:
    client = OpenPix()
    how, body, edit = build_image_request(job, client)
    job["remote"] = {"sending": True, "sent_at": _now()}
    store.save(job)
    if how == "gemini":
        result = client.gemini_generate(job["route"]["call_id"], body)
        items, texts = [], []
        for cand in result.get("candidates") or []:
            for part in (cand.get("content") or {}).get("parts") or []:
                inline = part.get("inlineData") or part.get("inline_data")
                if inline and inline.get("data"):
                    items.append({"b64_json": inline["data"]})
                elif part.get("text"):
                    texts.append(part["text"])
        job["remote"]["sending"] = False
        if not items:
            note = (" ".join(texts))[:300] or "no image in the reply"
            job["state"] = "failed"
            job["error"] = f"Nano Banana 3 returned no image: {note}"
            _event(job, job["error"])
            store.save(job)
            return job
        return _finish(job, items=items)
    task_id = client.image_submit(body, edit)
    job["remote"].update({"task_id": task_id, "sending": False})
    job["state"] = "running"
    job["next_check"] = _now() + 3
    _event(job, f"sent to {job['route']['label']}, task {task_id}")
    store.save(job)
    return job


# ------------------------------------------------------------------ video


def build_video_request(job: dict, client: OpenPix | None) -> dict:
    spec, route = job["spec"], job["route"]
    model = spec["model"]
    style = "kling" if model.startswith("kling") else "openpix"
    body = {
        "model": route["call_id"],
        "prompt": catalog.convert_tags(spec["prompt"], style),
        "duration": spec["duration"],
        "resolution": spec["resolution"],
        "aspect_ratio": spec["aspect"],
    }
    uploads = job.setdefault("remote", {}).setdefault("uploads", {})

    def url_of(ref: dict) -> str:
        if not ref.get("local"):
            return ref["url"]
        if ref["path"] not in uploads:
            uploads[ref["path"]] = client.upload(Path(ref["path"]), ref["mime"]) if client else "<upload>"
        return uploads[ref["path"]]

    media_list = []
    if spec.get("first_frame"):
        media_list.append({"role": "first_frame", "url": url_of(spec["first_frame"])})
    if spec.get("last_frame"):
        media_list.append({"role": "last_frame", "url": url_of(spec["last_frame"])})
    for ref in spec["refs"]:
        media_list.append({"role": f"reference_{ref['type']}", "url": url_of(ref)})
    if media_list:
        body["media"] = media_list
    has_images = any(r["type"] == "image" for r in spec["refs"])
    if spec.get("audio") is not None and not (model.startswith("kling") and has_images):
        body["generate_audio"] = spec["audio"] == "on"
    return body


def _submit_video(job: dict) -> dict:
    client = OpenPix()
    body = build_video_request(job, client)
    request_id = str(uuid.uuid4())
    job["remote"].update({"request_id": request_id, "sending": True, "sent_at": _now()})
    store.save(job)
    receipt = client.video_submit(request_id, body)
    job["remote"]["sending"] = False
    job["remote"]["receipt_state"] = receipt.get("state")
    if receipt.get("remote_id"):
        job["remote"]["remote_id"] = receipt["remote_id"]
    if receipt.get("state") == "rejected":
        store.save(job)
        return _line_failed(job, f"{job['route']['label']} refused the job, nothing was charged: {_receipt_reason(receipt)}")
    job["state"] = "running"
    job["next_check"] = _now() + 5
    _event(job, f"sent to {job['route']['label']} (receipt {request_id})")
    store.save(job)
    return job


def _receipt_reason(receipt: dict) -> str:
    error = receipt.get("error")
    if isinstance(error, dict):
        error = error.get("message") or error.get("code")
    return str(error or receipt.get("message") or "rejected")[:400]


def mj_prompt(spec: dict) -> str:
    """Midjourney prompt with its settings written as --flags, the way KovAPI takes them."""
    parts = [catalog.convert_tags(spec["prompt"], "words")]
    flags = [("aspect", "ar"), ("quality", "q"), ("stylize", "s"), ("chaos", "c"), ("weird", "w"), ("exp", "exp"),
             ("seed", "seed"), ("iw", "iw"), ("ow", "ow"), ("sw", "sw"), ("sv", "sv"), ("dw", "dw")]
    for key, flag in flags:
        if spec.get(key) is not None:
            parts.append(f"--{flag} {spec[key]}")
    for key in ("raw", "tile"):
        if spec.get(key):
            parts.append(f"--{key}")
    if spec.get("negative_prompt"):
        parts.append(f"--no {spec['negative_prompt']}")
    for key in ("oref", "dref"):
        ref = spec.get(key)
        if isinstance(ref, dict):
            parts.append(f"--{key} {ref.get('url') or ref['src']}")
    if spec.get("sref"):
        parts.append(f"--sref {spec['sref']}")
    parts.append("--v 8.2")
    return " ".join(parts)


def build_kovapi_image_request(job: dict) -> dict:
    """KovAPI image job (a backup route)."""
    spec = job["spec"]
    model = spec["model"]
    refs = [_data_url(r) for r in spec["refs"]]
    if model == "mj-v8.2":
        body = {"model": job["route"]["call_id"], "prompt": mj_prompt(spec), "speed": "fast", "n": 1}
        if refs:
            body["images"] = refs
        return body
    body = {
        "model": job["route"]["call_id"],
        "prompt": catalog.convert_tags(spec["prompt"], "words"),
        "size": spec["aspect"],
        "resolution": spec["resolution"],
        "n": 1,
    }
    if model == "grok-imagine-image-2.0":
        quality = spec.get("quality", "auto")
        body["quality"] = quality if quality in ("low", "medium") else ("medium" if spec["refs"] else "low")
    if model.startswith("gpt-image-2.6"):
        if spec.get("size") == "auto":
            body["size"] = "auto"
        quality = spec.get("quality", "max")
        body["quality"] = "medium" if quality == "auto" else quality
        body["output_format"] = spec.get("format", "png")
        for key in ("complexity", "background"):
            if spec.get(key):
                body[key] = spec[key]
    if refs:
        body["images"] = refs
    return body


# KovAPI video models that take image_role (others treat every image as a reference).
KOVAPI_IMAGE_ROLE = {"veo-3.1", "minimax-h3", "gemini-omni-1.2-flash", "kling-4.0"}


def build_kovapi_video_request(job: dict) -> dict:
    spec, call_id = job["spec"], job["route"]["call_id"]
    style = "words" if call_id.startswith("kling") else "kovapi"
    resolution = spec["resolution"] if call_id == "veo-3.1" else spec["resolution"].upper()
    body = {
        "model": call_id,
        "prompt": catalog.convert_tags(spec["prompt"], style),
        "duration": spec["duration"],
        "resolution": resolution,
        "size": spec["aspect"],
    }
    refs = spec["refs"]
    if spec.get("first_frame") or spec.get("last_frame"):
        body["images"] = [_data_url(f) for f in (spec.get("first_frame"), spec.get("last_frame")) if f]
        body["image_role"] = "first_frame"
    else:
        images = [_data_url(r) for r in refs if r["type"] == "image"]
        if images:
            body["images"] = images
        if refs and call_id in KOVAPI_IMAGE_ROLE:
            body["image_role"] = "reference"
        videos = [_data_url(r) for r in refs if r["type"] == "video"]
        if videos:
            body["video_references"] = videos
        audio = [r["url"] for r in refs if r["type"] == "audio"]
        if audio:
            body["audio_reference"] = audio
    return body


def _submit_kovapi(job: dict) -> dict:
    from ivg.kovapi import KovAPI

    client = KovAPI()
    body = build_kovapi_image_request(job) if job["kind"] == "image" else build_kovapi_video_request(job)
    job["remote"] = {"sending": True, "sent_at": _now()}
    store.save(job)
    kov_id = client.submit(job["kind"], body)
    job["remote"].update({"kov_id": kov_id, "sending": False})
    job["state"] = "running"
    job["next_check"] = _now() + (5 if job["kind"] == "image" else 10)
    _event(job, f"sent to KovAPI, job {kov_id}")
    store.save(job)
    return job


# ---------------------------------------------------------------- polling


def _poll_once(job: dict) -> dict:
    if job["route"]["provider"] == "kovapi":
        return _poll_kovapi(job)
    return _poll_image(job) if job["kind"] == "image" else _poll_video(job)


def _poll(job: dict) -> dict:
    # Always ask first: a job that finished just before the limit must not be given up on.
    job = _poll_once(job)
    if job["state"] != "running":
        return job
    age = _now() - (job["remote"].get("sent_at") or job["created"])
    if job["kind"] == "image" and age > IMAGE_RUNNING_LIMIT:
        return _unknown(job, "the image task has not finished after 45 minutes", late=True)
    if job["kind"] == "video" and age > VIDEO_RUNNING_LIMIT:
        return _unknown(job, "the video has not finished after 6 hours", late=True)
    return job


def _late_poll(job: dict) -> dict:
    """Re-check a timed-out job. Read-only: nothing is ever resent."""
    error = job.get("error")
    job["state"] = "running"
    try:
        job = _poll_once(job)
    except net.NetworkError:
        job["state"] = "running"
    if job["state"] == "running":
        job["state"] = "unknown"
        job["error"] = error
        job["next_check"] = _now() + LATE_INTERVAL
        store.save(job)
    elif job["state"] == "done":
        job.pop("error", None)
        _event(job, "finished after the time limit; saved")
        store.save(job)
    return job


def _poll_image(job: dict) -> dict:
    task = OpenPix().image_task(job["remote"]["task_id"])
    if task.get("submission_uncertain"):
        return _unknown(job, "OpenPix marked the submission uncertain")
    status = str(task.get("status") or task.get("state") or "").lower()
    if status in ("completed", "succeeded", "success"):
        nested = task.get("result") if isinstance(task.get("result"), dict) else {}
        items = task.get("data") or nested.get("data") or []
        if not items:
            job["state"] = "failed"
            job["error"] = "The task finished without images."
            store.save(job)
            return job
        job["remote"]["final"] = {k: v for k, v in task.items() if k not in ("data", "result")}
        return _deliver(job, items=items)
    if status in ("failed", "failure", "error", "cancelled", "canceled", "expired"):
        error = task.get("error")
        message = error.get("message") if isinstance(error, dict) else error
        billing = (task.get("billing") or {}).get("status")
        charge = " (not charged)" if billing == "not_charged" else f" (billing: {billing})" if billing else ""
        reason = f"{job['route']['label']}: {status}: {message or 'no reason given'}{charge}"
        return _line_failed(job, reason, uncharged=billing in ("not_charged", "refunded")
                            and status not in ("cancelled", "canceled"))
    delay = task.get("poll_after_ms", 3000)
    job["next_check"] = _now() + (min(30, max(1, delay / 1000)) if isinstance(delay, (int, float)) else 3)
    store.save(job)
    return job


def _poll_video(job: dict) -> dict:
    client = OpenPix()
    remote = job["remote"]
    if not remote.get("remote_id"):
        status, receipt = client.video_receipt(remote["request_id"])
        remote["receipt_state"] = receipt.get("state")
        if status == 200 and receipt.get("remote_id"):
            remote["remote_id"] = receipt["remote_id"]
            _event(job, f"accepted, task {receipt['remote_id']}")
        elif receipt.get("state") == "rejected":
            store.save(job)
            return _line_failed(job, f"{job['route']['label']} refused the job, nothing was charged: {_receipt_reason(receipt)}")
        elif receipt.get("state") == "unknown" or status in (401, 403):
            return _unknown(job, f"OpenPix can't confirm the order (receipt {receipt.get('state') or status})")
        elif status == 404 and _now() - remote.get("sent_at", job["created"]) > 300:
            return _unknown(job, "OpenPix has no record of the order receipt")
        job["next_check"] = _now() + 5
        store.save(job)
        return job
    status, task, retry = client.video_task(remote["remote_id"])
    if status == 200:
        remote["status"] = task.get("status")
        remote["progress"] = task.get("progress")
        if task.get("official_video_url"):
            remote["official_video_url"] = task["official_video_url"]
        if task.get("status") == "completed":
            return _deliver(job, video_id=remote["remote_id"])
        if task.get("status") == "failed":
            error = task.get("error")
            message = (error.get("message") or error.get("code")) if isinstance(error, dict) else error
            store.save(job)
            return _line_failed(job, f"{job['route']['label']} failed the job (refunded unless Kling moderation): {message or 'no reason given'}")
    elif status == 404:
        return _unknown(job, "OpenPix no longer finds the task")
    job["next_check"] = _now() + max(3.0, min(30.0, retry))
    store.save(job)
    return job


def _poll_kovapi(job: dict) -> dict:
    from ivg.kovapi import KovAPI

    data = KovAPI().job(job["kind"], job["remote"]["kov_id"])
    status = data.get("status")
    remote = job["remote"]
    remote["status"] = status
    remote["queue_position"] = data.get("queue_position")
    if status == "succeeded":
        items = [d for d in (data.get("data") or []) if isinstance(d, dict) and (d.get("url") or d.get("b64_json"))]
        if not items:
            job["state"] = "failed"
            job["error"] = "KovAPI finished without a result."
            store.save(job)
            return job
        remote["usage"] = {k: v for k, v in (data.get("usage") or {}).items() if isinstance(v, (int, float, str))}
        if job["kind"] == "image":
            return _deliver(job, items=items)
        return _deliver(job, video_url=items[0]["url"])
    if status == "failed":
        error = data.get("error") or {}
        code = error.get("code") if isinstance(error, dict) else error
        message = error.get("message") if isinstance(error, dict) else ""
        return _line_failed(job, f"KovAPI failed the job (refunded): {code or ''} {message or ''}".strip())
    job["next_check"] = _now() + (4 if job["kind"] == "image" else 10)
    store.save(job)
    return job


# ------------------------------------------------------------- finishing


def _targets(job: dict, count: int, ext: str) -> list[Path]:
    out = job["out"]
    if out.get("file"):
        base = Path(out["file"])
        if count == 1:
            return [base.with_suffix("." + ext) if base.suffix.lower().lstrip(".") != ext else base]
        return [base.with_name(f"{base.stem}-{i}.{ext}") for i in range(1, count + 1)]
    folder = Path(out["dir"])
    stamp = dt.datetime.fromtimestamp(job["created"]).strftime("%H%M%S")
    stem = f"{stamp}-{job['spec']['model']}-{job['id']}"
    if count == 1:
        return [folder / f"{stem}.{ext}"]
    return [folder / f"{stem}-{i}.{ext}" for i in range(1, count + 1)]


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    for i in range(2, 1000):
        candidate = path.with_name(f"{path.stem}~{i}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise IvgError(f"Too many files named like {path}.", code="output")


def _finish(job: dict, items: list[dict] | None = None, video_id: str | None = None,
            video_url: str | None = None) -> dict:
    files = []
    if job["kind"] == "image":
        blobs = []
        for item in items or []:
            if item.get("b64_json"):
                data = base64.b64decode(item["b64_json"])
                blobs.append(("bytes", data, net.sniff_image(data[:64])))
            elif item.get("url"):
                blobs.append(("url", item["url"], None))
        targets = None
        for index, (how, value, ext) in enumerate(blobs):
            if how == "bytes":
                if targets is None:
                    targets = _targets(job, len(blobs), ext)
                target = _unique(targets[index].with_suffix("." + ext))
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(value)
                digest = hashlib.sha256(value).hexdigest()
            else:
                if targets is None:
                    targets = _targets(job, len(blobs), "img")
                tmp = targets[index].with_suffix(".download")
                digest = net.download(value, tmp, check_head=net.sniff_image, timeout=180, max_bytes=256 * 1024 * 1024)
                with tmp.open("rb") as handle:
                    ext = net.sniff_image(handle.read(64))
                target = _unique(targets[index].with_suffix("." + ext))
                tmp.rename(target)
            check = media.check_image(target, job["spec"])
            files.append({"path": str(target), "sha256": digest, "bytes": target.stat().st_size, "check": check})
    else:
        target = _unique(_targets(job, 1, "mp4")[0])
        if video_url:
            digest = net.download(video_url, target, check_head=net.sniff_mp4, timeout=180)
        else:
            digest = OpenPix().video_download(video_id, target, job["remote"].get("official_video_url"))
        check = media.check_video(target, job["spec"])
        grid = media.frame_grid(target, target.with_name(target.stem + ".grid.jpg"), check["got"].get("duration"))
        files.append({"path": str(target), "sha256": digest, "bytes": target.stat().st_size, "check": check,
                      "grid": str(grid) if grid else None})
    mismatches = [m for f in files for m in f["check"]["mismatches"]]
    job["result"] = {"files": files, "mismatches": mismatches}
    job["state"] = "done"
    _event(job, f"done: {len(files)} file(s)" + (f", {len(mismatches)} mismatch(es)" if mismatches else ""))
    receipt = Path(files[0]["path"]).with_name(Path(files[0]["path"]).stem.rsplit("-", 1)[0] + ".receipt.json") \
        if job["kind"] == "image" and len(files) > 1 else Path(files[0]["path"]).with_suffix(".receipt.json")
    job["result"]["receipt"] = str(receipt)
    store.save(job)
    _write_receipt(job, receipt)
    return job


def _deliver(job: dict, **where) -> dict:
    """_finish, with download failures retried for a while instead of looping forever."""
    try:
        return _finish(job, **where)
    except (net.NetworkError, IvgError, OSError) as error:
        remote = job["remote"]
        first = remote.setdefault("download_failing_since", _now())
        job["state"] = "running"
        if _now() - first >= DOWNLOAD_GIVE_UP:
            job["state"] = "failed"
            job["error"] = (f"The provider finished this job (it was paid) but ivg could not download the result "
                            f"for {DOWNLOAD_GIVE_UP // 60} minutes: {error}")
            _event(job, job["error"])
            store.save(job)
            return job
        job["next_check"] = _now() + DOWNLOAD_RETRY
        _event(job, f"download failed, retrying: {str(error)[:200]}")
        store.save(job)
        return job


def _write_receipt(job: dict, path: Path) -> None:
    spec = dict(job["spec"])
    spec["refs"] = [{k: r[k] for k in ("type", "src", "seconds") if k in r} for r in spec.get("refs") or []]
    for key in ("first_frame", "last_frame", "oref", "dref"):
        if isinstance(spec.get(key), dict):
            spec[key] = spec[key]["src"]
    remote = {k: v for k, v in (job.get("remote") or {}).items() if k not in ("uploads", "sending")}
    receipt = {
        "job": job["id"],
        "batch": job.get("batch"),
        "kind": job["kind"],
        "model": spec["model"],
        "route": job["route"],
        "price": {k: v for k, v in job["price"].items()},
        "approval": job.get("approval"),
        "requested": spec,
        "delivered": job["result"]["files"],
        "mismatches": job["result"]["mismatches"],
        "provider_ids": remote,
        "tried_routes": job.get("tried"),
        "events": job.get("events"),
        "created": dt.datetime.fromtimestamp(job["created"]).isoformat(timespec="seconds"),
        "finished": dt.datetime.now().isoformat(timespec="seconds"),
    }
    path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")


# ------------------------------------------------------------------- views


def view(job: dict) -> dict:
    out = {
        "id": job["id"],
        "kind": job["kind"],
        "model": job["spec"]["model"],
        "state": job["state"],
        "route": job["route"]["label"],
        "price": plan.money(job["price"]),
        "zl": round(job["price"]["zl"], 4),
    }
    if job.get("batch"):
        out["batch"] = job["batch"]
    if job["state"] == "needs_confirmation":
        out["message"] = (job.get("attention") or {}).get("message")
        out["next"] = f"ivg confirm {job['batch'] if (job.get('attention') or {}).get('reason') == 'batch' else job['id']}"
    if job.get("error"):
        out["message"] = job["error"]
    if job["state"] == "running":
        remote = job.get("remote") or {}
        out["provider_status"] = remote.get("status") or remote.get("receipt_state") or "sent"
        if remote.get("queue_position") is not None:
            out["queue_position"] = remote["queue_position"]
        out["running_for_s"] = int(_now() - (remote.get("sent_at") or job["created"]))
    if job.get("result"):
        out["files"] = [f["path"] for f in job["result"]["files"]]
        grids = [f["grid"] for f in job["result"]["files"] if f.get("grid")]
        if grids:
            out["grid"] = grids[0]
        out["receipt"] = job["result"].get("receipt")
        out["mismatches"] = job["result"]["mismatches"]
    return out
