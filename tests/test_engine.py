import base64
import json
import shutil
from pathlib import Path

import pytest

from ivg import catalog, cli, engine, plan, store
from ivg.paths import IvgError
from ivg.openpix import Rejected, Uncertain


class FakeOpenPix:
    """Records calls; behaviour set per test."""

    calls: list = []
    reject_models: set = set()
    uncertain = False
    video_file: Path | None = None
    png: bytes = b""

    def __init__(self, key=None):
        pass

    def upload(self, path, mime):
        FakeOpenPix.calls.append(("upload", str(path)))
        return "https://openpix.cc/v2/video-inputs/" + "a" * 64

    def image_submit(self, body, edit):
        FakeOpenPix.calls.append(("image_submit", body, edit))
        if FakeOpenPix.uncertain:
            raise Uncertain("timeout")
        return "task_img1"

    def image_task(self, task_id):
        return {"status": "completed", "data": [{"b64_json": base64.b64encode(FakeOpenPix.png).decode()}]}

    def gemini_generate(self, model, body):
        FakeOpenPix.calls.append(("gemini", body))
        return {"candidates": [{"content": {"parts": [{"text": "ok"}, {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(FakeOpenPix.png).decode()}}]}}]}

    def video_submit(self, request_id, body):
        FakeOpenPix.calls.append(("video_submit", body))
        if body["model"] in FakeOpenPix.reject_models:
            raise Rejected(400, "line closed", "invalid_request")
        return {"request_id": request_id, "state": "accepted", "remote_id": "task_" + body["model"].replace(".", "")[:20]}

    def video_receipt(self, request_id):
        return 200, {"state": "accepted", "remote_id": "task_recovered"}

    def video_task(self, remote_id):
        return 200, {"id": remote_id, "status": "completed"}, 5

    def video_download(self, remote_id, dest, fallback_url=None):
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(FakeOpenPix.video_file, dest)
        return "sha"


@pytest.fixture
def fake(monkeypatch, media_dir):
    FakeOpenPix.calls = []
    FakeOpenPix.reject_models = set()
    FakeOpenPix.uncertain = False
    FakeOpenPix.video_file = media_dir / "result.mp4"
    FakeOpenPix.png = (media_dir / "face.png").read_bytes()
    monkeypatch.setattr(engine, "OpenPix", FakeOpenPix)
    return FakeOpenPix


def run(job_id, times=4):
    for _ in range(times):
        job = engine.step(job_id, force=True)
        if job["state"] in store.FINAL or job["state"] == "needs_confirmation":
            return job
    return store.get(job_id)


def test_video_happy_path(fake, media_dir):
    spec = plan.video_spec({"model": "minimax-h3", "prompt": "boat @image1", "duration": 5,
                            "refs": [str(media_dir / "face.png")]})
    job = engine.create_job(spec)
    assert job["state"] == "queued"
    job = run(job["id"])
    assert job["state"] == "done", job.get("error")
    sent = [c for c in fake.calls if c[0] == "video_submit"][0][1]
    assert sent["model"] == "MiniMax-H3" and sent["resolution"] == "768p"
    assert sent["media"] == [{"role": "reference_image", "url": "https://openpix.cc/v2/video-inputs/" + "a" * 64}]
    files = job["result"]["files"]
    assert Path(files[0]["path"]).is_file() and files[0]["grid"] and Path(files[0]["grid"]).is_file()
    receipt = json.loads(Path(job["result"]["receipt"]).read_text())
    assert receipt["route"]["label"] == "OpenPix video group" and receipt["mismatches"] == []
    assert receipt["approval"]["how"].startswith("under")


def test_over_limit_needs_confirm(fake):
    spec = plan.video_spec({"model": "seedance-2.5", "prompt": "x", "duration": 30, "resolution": "4k"})
    job = engine.create_job(spec)
    assert job["state"] == "needs_confirmation"
    assert not [c for c in fake.calls if c[0] == "video_submit"]
    engine.confirm(job["id"], "user said go")
    job = run(job["id"])
    assert job["state"] == "done"
    assert job["approval"]["how"].startswith("confirmed")


def test_approved_in_chat_skips_confirm(fake):
    spec = plan.video_spec({"model": "seedance-2.5", "prompt": "x", "duration": 30, "resolution": "4k"})
    job = engine.create_job(spec, approved_in_chat="yes make the 4k one")
    assert job["state"] == "queued" and job["approval"]["text"] == "yes make the 4k one"


def test_fallback_needs_confirmation(fake):
    fake.reject_models = {"seedance-2.5-flash-line-b"}
    spec = plan.video_spec({"model": "seedance-2.5-flash", "prompt": "x", "duration": 5})
    job = engine.create_job(spec)
    job = run(job["id"])
    assert job["state"] == "needs_confirmation"
    assert job["attention"]["reason"] == "fallback"
    nxt = job["attention"]["next"]["route"]["label"]
    assert nxt == "JM Flash 720p"
    engine.confirm(job["id"])
    job = run(job["id"])
    assert job["state"] == "done"
    assert job["route"]["label"] == "JM Flash 720p"
    assert job["tried"] == ["openpix:seedance-2.5-flash-line-b"]


class FakeKovVideo:
    sent: list = []
    fail = False

    def __init__(self, key=None):
        pass

    def submit(self, kind, body):
        FakeKovVideo.sent.append((kind, body))
        if FakeKovVideo.fail:
            raise Rejected(400, "bad", "invalid_request")
        return "vid_1"

    def job(self, kind, job_id):
        return {"status": "succeeded", "data": [{"url": "https://img.kovapi.com/i/x.mp4"}]}


@pytest.fixture
def kov(fake, monkeypatch):
    import ivg.kovapi as kovapi

    FakeKovVideo.sent, FakeKovVideo.fail = [], False
    monkeypatch.setenv("IVG_KOVAPI_KEY", "fake")
    monkeypatch.setattr(kovapi, "KovAPI", FakeKovVideo)

    def fake_download(url, dest, **kw):
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(FakeOpenPix.video_file, dest)
        return "sha"

    monkeypatch.setattr(engine.net, "download", fake_download)
    return FakeKovVideo


def test_video_rejection_offers_kovapi_backup_after_confirm(kov):
    FakeOpenPix.reject_models = {"MiniMax-H3"}
    job = engine.create_job(plan.video_spec({"model": "minimax-h3", "prompt": "x"}))
    job = run(job["id"])
    # videos never switch by themselves
    assert job["state"] == "needs_confirmation" and "KovAPI" in job["attention"]["message"]
    assert not kov.sent
    engine.confirm(job["id"])
    job = run(job["id"])
    assert job["state"] == "done", job.get("error")
    kind, body = kov.sent[0]
    assert kind == "video" and body["model"] == "minimax-h3" and body["resolution"] == "768P"


def test_last_route_rejection_fails(kov):
    FakeOpenPix.reject_models = {"MiniMax-H3"}
    kov.fail = True
    job = run(engine.create_job(plan.video_spec({"model": "minimax-h3", "prompt": "x"}))["id"])
    engine.confirm(job["id"])
    job = run(job["id"])
    assert job["state"] == "failed" and "refused" in job["error"]


def test_veo(kov, media_dir):
    img = str(media_dir / "face.png")
    spec = plan.video_spec({"model": "veo-3.1", "prompt": "a cat surfs", "first_frame": img, "last_frame": img})
    q = plan.quote(spec)
    assert q["route"]["provider"] == "kovapi" and not q["backup_only"] and q["price"]["amount"] == 0.20
    job = run(engine.create_job(spec, quote=q)["id"])
    assert job["state"] == "done", job.get("error")
    body = kov.sent[0][1]
    assert body["duration"] == 8 and body["resolution"] == "720p" and body["image_role"] == "first_frame"
    assert len(body["images"]) == 2
    with pytest.raises(IvgError, match="720p"):
        plan.quote(plan.video_spec({"model": "veo-3.1", "prompt": "x", "resolution": "1080p",
                                    "first_frame": img, "last_frame": img}))
    refs = plan.video_spec({"model": "veo-3.1", "prompt": "@image1 waves", "refs": [img]})
    body = engine.build_kovapi_video_request({"spec": refs, "route": plan.quote(refs)["route"]})
    assert body["image_role"] == "reference" and body["prompt"] == "@Image1 waves"


def test_backup_only_when_openpix_cannot_take_it(kov, monkeypatch):
    real = plan.pricing.openpix_price

    def gone(call_id, usage, table=None):
        if call_id == "MiniMax-H3":
            raise IvgError("OpenPix no longer lists MiniMax-H3 in its prices.", code="route_unavailable")
        return real(call_id, usage, table)

    monkeypatch.setattr(plan.pricing, "openpix_price", gone)
    spec = plan.video_spec({"model": "minimax-h3", "prompt": "x"})
    q = plan.quote(spec)
    assert q["backup_only"] and q["route"]["provider"] == "kovapi"
    job = engine.create_job(spec, quote=q)
    assert job["state"] == "needs_confirmation" and job["attention"]["reason"] == "backup_only"
    engine.confirm(job["id"])
    assert run(job["id"])["state"] == "done"


def test_uncertain_image_is_never_resent(fake):
    fake.uncertain = True
    spec = plan.image_spec({"model": "gpt-image-2.6-sunburst", "prompt": "x"})
    job = engine.create_job(spec)
    job = run(job["id"])
    assert job["state"] == "unknown"
    run(job["id"])
    assert len([c for c in fake.calls if c[0] == "image_submit"]) == 1
    assert engine.drop(job["id"])[0]["state"] == "dropped"


def test_image_async_and_gemini(fake, tmp_path):
    spec = plan.image_spec({"model": "gpt-image-2.6-flare", "prompt": "x", "aspect": "16:9", "out": str(tmp_path / "poster.png")})
    job = run(engine.create_job(spec)["id"])
    assert job["state"] == "done"
    assert job["result"]["files"][0]["path"] == str(tmp_path / "poster.png")
    body = [c for c in fake.calls if c[0] == "image_submit"][0][1]
    assert body["model"] == "gpt-image-2.6-flare-1k" and body["size"] == "2048x1152" and body["quality"] == "max"
    spec = plan.image_spec({"model": "nano-banana-3", "prompt": "x", "aspect": "1:1", "resolution": "1K"})
    job = run(engine.create_job(spec)["id"])
    assert job["state"] == "done"
    body = [c for c in fake.calls if c[0] == "gemini"][0][1]
    assert body["generationConfig"]["imageConfig"] == {"aspectRatio": "1:1", "imageSize": "1K"}
    assert job["result"]["mismatches"] == []


def test_recover_submitting_video(fake):
    job = engine.create_job(plan.video_spec({"model": "minimax-h3", "prompt": "x"}))
    job["state"] = "submitting"
    job["remote"] = {"request_id": "req-12345678", "sending": True, "sent_at": 0}
    store.save(job)
    job = engine.step(job["id"], force=True)
    assert job["state"] == "running"
    job = run(job["id"])
    assert job["state"] == "done" and job["remote"]["remote_id"] == "task_recovered"


def test_batch_hold_and_confirm(fake, tmp_path, capsys):
    batch_file = tmp_path / "b.json"
    batch_file.write_text(json.dumps([
        {"model": "seedance-2.5", "prompt": "a", "duration": 15, "resolution": "1080p"},
        {"model": "seedance-2.5", "prompt": "b", "duration": 15, "resolution": "1080p"},
        {"kind": "image", "prompt": "c", "out": str(tmp_path / "imgs")},
    ]))
    code = cli.main(["batch", str(batch_file), "--json"])
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["needs_confirmation"] is True
    states = {j["model"]: j["state"] for j in data["jobs"]}
    assert states["seedance-2.5"] == "needs_confirmation"
    assert not [c for c in fake.calls if c[0] == "video_submit"]
    code = cli.main(["confirm", data["batch"], "--json"])
    assert code == 0
    capsys.readouterr()
    code = cli.main(["wait", data["batch"], "--timeout", "60", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["result"] == "done"
    assert len([c for c in fake.calls if c[0] == "video_submit"]) == 2


def test_kovapi_image_body(media_dir):
    spec = plan.image_spec({"model": "grok-imagine-image-2.0", "prompt": "put @image1 on @image2", "aspect": "16:9",
                            "resolution": "2K", "refs": [str(media_dir / "face.png")] * 2})
    job = {"spec": spec, "route": {"call_id": "grok-imagine-image-2.0", "provider": "kovapi"}}
    body = engine.build_kovapi_image_request(job)
    assert body["model"] == "grok-imagine-image-2.0" and body["size"] == "16:9" and body["resolution"] == "2K"
    assert body["prompt"] == "put image 1 on image 2"
    assert body["quality"] == "medium"
    assert len(body["images"]) == 2 and body["images"][0].startswith("data:image/png;base64,")


@pytest.mark.parametrize("automatic", [True, False])
def test_openpix_rejection_switches_to_kovapi(fake, monkeypatch, media_dir, tmp_path, automatic):
    monkeypatch.setenv("IVG_KOVAPI_KEY", "fake")
    if not automatic:
        monkeypatch.setattr(plan, "CONFIRM_ZL", 0.01)

    def refuse(self, body, edit):
        FakeOpenPix.calls.append(("image_submit", body, edit))
        raise Rejected(422, "upstream_error request_rejected", "upstream_error")

    class FakeKov:
        sent = []

        def __init__(self, key=None):
            pass

        def submit(self, kind, body):
            FakeKov.sent.append(body)
            return "img_1"

        def job(self, kind, job_id):
            return {"status": "succeeded", "data": [{"url": "https://img.kovapi.com/i/x.png"}]}

    def fake_download(url, dest, **kw):
        shutil.copy(media_dir / "face.png", dest)
        return "sha"

    import ivg.kovapi as kovapi

    monkeypatch.setattr(FakeOpenPix, "image_submit", refuse)
    monkeypatch.setattr(kovapi, "KovAPI", FakeKov)
    monkeypatch.setattr(engine.net, "download", fake_download)
    spec = plan.image_spec({"model": "seedream-5.5", "prompt": "a poster", "resolution": "2K", "out": str(tmp_path)})
    job = engine.create_job(spec)
    job = engine.step(job["id"], force=True)
    assert not FakeKov.sent
    if automatic:
        assert job["state"] == "queued" and job["remote"] == {}
    else:
        assert job["state"] == "needs_confirmation" and job["attention"]["reason"] == "fallback"
        assert "KovAPI" in job["attention"]["message"]
        engine.confirm(job["id"], "ok use kovapi")
    job = run(job["id"])
    assert job["state"] == "done", job.get("error")
    assert job["route"]["provider"] == "kovapi" and len(FakeKov.sent) == 1


def test_kling_body(media_dir):
    spec = plan.video_spec({"model": "kling-4.0", "prompt": "@image1 on a beach", "refs": [str(media_dir / "face.png")], "audio": "on"})
    job = {"spec": spec, "route": {"call_id": "kling-v4.0"}, "remote": {}}
    body = engine.build_video_request(job, None)
    assert body["prompt"] == "image_1 on a beach" and body["duration"] == 6
    assert "generate_audio" not in body


def test_seedance_line_a_sound_switch():
    spec = plan.video_spec({"model": "seedance-2.5", "prompt": "x", "audio": "off", "duration": 8})
    quote = plan.quote(spec)
    job = {"spec": spec, "route": quote["route"], "remote": {}}
    body = engine.build_video_request(job, None)
    assert body["model"] == "seedance-2.5-line-a" and body["generate_audio"] is False


def test_image_bodies(media_dir):
    img = str(media_dir / "face.png")
    cases = {
        "seedream-5.5": {"aspect": "16:9"},
        "mj-v8.2": {"aspect": "16:9", "params": {"stylize": "250", "raw": "true", "sref": "random"}},
        "grok-imagine-image-2.0": {"aspect": "1:1", "resolution": "1K"},
    }
    for model, extra in cases.items():
        spec = plan.image_spec({"model": model, "prompt": "x @image1", "refs": [img], **extra})
        route = plan.quote(spec)["route"]
        how, body, edit = engine.build_image_request({"spec": spec, "route": route}, None)
        assert how == "async"
        if model == "seedream-5.5":
            assert body["size"] == "16:9" and body["resolution"] == "2K" and isinstance(body["images"][0], str) and not edit
        if model == "mj-v8.2":
            assert body["stylize"] == 250 and body["raw"] is True and body["sref"] == "random" and isinstance(body["images"][0], str)
        if model == "grok-imagine-image-2.0":
            assert body["size"] == "1024x1024" and edit and body["images"][0]["image_url"].startswith("data:")


def _running_video(fake):
    spec = plan.video_spec({"model": "minimax-h3", "prompt": "boat", "duration": 5})
    return engine.step(engine.create_job(spec)["id"], force=True)


def test_finished_just_past_limit_is_saved_not_unknown(fake, monkeypatch):
    job = _running_video(fake)
    assert job["state"] == "running"
    later = engine._now() + engine.VIDEO_RUNNING_LIMIT + 60
    monkeypatch.setattr(engine, "_now", lambda: later)
    assert engine.step(job["id"], force=True)["state"] == "done"


def test_timed_out_job_is_rechecked_and_saved_late(fake, monkeypatch):
    job = _running_video(fake)
    other = _running_video(fake)
    progress = {"status": "in_progress"}
    monkeypatch.setattr(FakeOpenPix, "video_task", lambda self, rid: (200, dict(progress), 5))
    start = engine._now()
    monkeypatch.setattr(engine, "_now", lambda: start + engine.VIDEO_RUNNING_LIMIT + 60)
    engine.tick()
    job = store.get(job["id"])
    assert job["state"] == "unknown" and engine.late_checkable(job)
    assert "keeps checking" in job["error"]
    sends = len([c for c in FakeOpenPix.calls if c[0] == "video_submit"])
    # still running on the next late check: stays unknown, nothing resent
    monkeypatch.setattr(engine, "_now", lambda: start + engine.VIDEO_RUNNING_LIMIT + 60 + engine.LATE_INTERVAL + 1)
    engine.tick()
    assert store.get(job["id"])["state"] == "unknown"
    # past the 24 h window nothing is checked any more
    monkeypatch.setattr(engine, "_now", lambda: start + engine.LATE_WINDOW + 1)
    assert not engine.late_checkable(store.get(other["id"]))
    # inside the window, a finish is downloaded
    monkeypatch.setattr(engine, "_now", lambda: start + engine.VIDEO_RUNNING_LIMIT + 60 + 2 * engine.LATE_INTERVAL + 2)
    progress["status"] = "completed"
    engine.tick()
    job = store.get(job["id"])
    assert job["state"] == "done" and "error" not in job
    assert len([c for c in FakeOpenPix.calls if c[0] == "video_submit"]) == sends


def test_failing_download_retries_then_fails(fake, monkeypatch):
    job = _running_video(fake)

    def broken(self, rid, dest, fallback_url=None):
        raise engine.net.NetworkError("HTTP 404")

    monkeypatch.setattr(FakeOpenPix, "video_download", broken)
    start = engine._now()
    job = engine.step(job["id"], force=True)
    assert job["state"] == "running" and job["remote"]["download_failing_since"]
    monkeypatch.setattr(engine, "_now", lambda: start + engine.DOWNLOAD_GIVE_UP + 1)
    job = engine.step(job["id"], force=True)
    assert job["state"] == "failed" and "was paid" in job["error"]

@pytest.mark.parametrize("billing,expected", [
    ("not_charged", "queued"), ("refunded", "queued"),
    ("charged", "needs_confirmation"), (None, "needs_confirmation"),
])
def test_grok_backup_billing(fake, monkeypatch, billing, expected):
    monkeypatch.setenv("IVG_KOVAPI_KEY", "fake")
    monkeypatch.setattr(fake, "image_task", lambda self, task: {"status": "failed", "billing": {"status": billing}})
    job = engine.create_job(plan.image_spec({"model": "grok-imagine-image-2.0", "prompt": "teapot"}))
    assert engine.step(job["id"], force=True)["state"] == "running"
    result = engine.step(job["id"], force=True)
    assert result["state"] == expected
    if expected == "queued":
        assert result["route"]["provider"] == "kovapi"
        assert result["remote"] == {}
        assert result["next_check"] == 0


def test_backup_batch_reserves_revised_prices(monkeypatch):
    monkeypatch.setenv("IVG_KOVAPI_KEY", "fake")
    spec = plan.image_spec({"model": "seedream-5.5", "prompt": "teapot"})
    first, second = [engine.create_job(spec, batch="b-example") for _ in range(2)]
    store.insert_batch({"id": "b-example", "jobs": [first["id"], second["id"]]})
    second["price"]["zl"] = 1.0
    store.save(second)
    nxt = plan.quote(spec, exclude={first["route"]["route"]})
    nxt["price"]["zl"] = 2.0
    assert engine._auto_backup(first, nxt)
    assert store.get(first["id"])["approval"]["total_zl"] == 3.0
    nxt["price"]["zl"] = 1.0001
    assert not engine._auto_backup(second, nxt)


def test_backup_requires_key_and_respects_single_limit(monkeypatch):
    spec = plan.image_spec({"model": "seedream-5.5", "prompt": "teapot"})
    job = engine.create_job(spec)
    with pytest.raises(IvgError, match="no KovAPI key"):
        plan.quote(spec, exclude={job["route"]["route"]})
    monkeypatch.setenv("IVG_KOVAPI_KEY", "fake")
    nxt = plan.quote(spec, exclude={job["route"]["route"]})
    monkeypatch.delenv("IVG_KOVAPI_KEY")
    assert not engine._auto_backup(job, nxt)
    monkeypatch.setenv("IVG_KOVAPI_KEY", "fake")
    nxt["price"]["zl"] = 3.0001
    assert not engine._auto_backup(job, nxt)
    nxt["price"]["zl"] = 3.0
    job["remote"]["timed_out"] = True
    assert not engine._auto_backup(job, nxt)
    job["remote"].clear()
    assert engine._auto_backup(job, nxt)


def test_kovapi_backup_image_bodies(media_dir):
    img = str(media_dir / "face.png")
    spec = plan.image_spec({"model": "nano-banana-3", "prompt": "x @image1", "refs": [img], "resolution": "4K"})
    body = engine.build_kovapi_image_request({"spec": spec, "route": {"call_id": "nano-banana-3"}})
    assert body["size"] == "1:1" and body["resolution"] == "4K" and body["images"][0].startswith("data:")
    spec = plan.image_spec({"model": "gpt-image-2.6-sunburst", "prompt": "x", "format": "webp", "quality": "auto"})
    body = engine.build_kovapi_image_request({"spec": spec, "route": {"call_id": "gpt-image-2.6-sunburst"}})
    assert body["quality"] == "medium" and body["output_format"] == "webp"
    spec = plan.image_spec({"model": "mj-v8.2", "prompt": "fox", "aspect": "3:2",
                            "params": {"stylize": "250", "raw": "true", "sref": "random"}})
    body = engine.build_kovapi_image_request({"spec": spec, "route": {"call_id": "midjourney"}})
    assert body["prompt"] == "fox --ar 3:2 --s 250 --raw --sref random --v 8.2" and body["speed"] == "fast"
