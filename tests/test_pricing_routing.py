import pytest

from ivg import catalog, expr, plan, pricing
from ivg.paths import IvgError


def test_expr_basic():
    f = 'u("resolution") == "480p" ? tier("480p", u("seconds") * 0.16) : u("resolution") == "720p" ? tier("720p", u("seconds") * 0.20) : tier("4k", u("seconds") * 0.29)'
    assert expr.evaluate(f, {"resolution": "720p", "seconds": 10})[0] == pytest.approx(2.0)
    assert expr.evaluate(f, {"resolution": "4k", "seconds": 10})[0] == pytest.approx(2.9)
    assert expr.evaluate('tier("request", 0.66)', {})[0] == pytest.approx(0.66)
    assert expr.evaluate('tier("image", u("charge_milli") / 1000)', {"charge_milli": 83})[0] == pytest.approx(0.083)
    text = '(len <= 272000 ? tier("base", p * 5) : tier("long", p * 10)) * (param("service_tier") == "priority" ? 2 : 1)'
    assert expr.evaluate(text, {"len": 10, "p": 1}, {"service_tier": "priority"})[0] == pytest.approx(10)


def test_expr_errors():
    with pytest.raises(expr.ExprError):
        expr.evaluate("tier(\"x\", 1) +", {})
    with pytest.raises(expr.MissingUsage):
        expr.evaluate('tier("x", u("seconds"))', {})


def test_openpix_prices_from_snapshot():
    table, source = pricing.openpix_table()
    assert source == "snapshot"
    assert pricing.openpix_price("gpt-image-2.6-sunburst-1k", {}, table)["credits"] == pytest.approx(0.008)
    assert pricing.openpix_price("gemini-nano-banana-3", {}, table)["credits"] == pytest.approx(0.06)
    assert pricing.openpix_price("mj-v8.2", {}, table)["credits"] == pytest.approx(0.25)
    assert pricing.openpix_price("kling-v4.0", {"seconds": 5, "resolution": "720p"}, table)["credits"] == pytest.approx(0.08)
    assert pricing.openpix_price("MiniMax-H3", {"seconds": 6, "resolution": "768p"}, table)["credits"] == pytest.approx(0.3)
    assert pricing.openpix_price("seedance-2.5-line-b", {"seconds": 15, "resolution": "1080p"}, table)["credits"] == pytest.approx(3.9)
    assert pricing.openpix_price("seedance-2.5-line-y", {"seconds": 30, "resolution": "720p"}, table)["credits"] == pytest.approx(5)


def test_grok_image_table():
    assert pricing.grok_image_credits({"resolution": "1K", "quality": "auto", "refs": 0}) == pytest.approx(0.070)
    assert pricing.grok_image_credits({"resolution": "1K", "quality": "auto", "refs": 1}) == pytest.approx(0.096)
    assert pricing.grok_image_credits({"resolution": "1K", "quality": "auto", "refs": 2}) == pytest.approx(0.108)


def q(media_dir=None, **raw):
    raw.setdefault("prompt", "x")
    spec = plan.video_spec(raw)
    return plan.quote(spec)


@pytest.mark.parametrize(
    "raw,label,credits",
    [
        (dict(model="seedance-2.5", duration=30, aspect="9:16", refs=["IMG"], prompt="a @image1"), "Line E", 3.0),
        (dict(model="seedance-2.5", duration=30, aspect="9:16"), "Line W", 4.0),
        (dict(model="seedance-2.5", duration=15, resolution="1080p"), "Line B", 3.9),
        (dict(model="seedance-2.5", duration=15, first_frame="IMG", last_frame="IMG"), "JM 720p", 4.95),
        (dict(model="seedance-2.5", duration=15, audio="off"), "Line A", 6.3),
        (dict(model="seedance-2.5-flash", duration=15), "Flash line D", 2.5),
        (dict(model="seedance-2.5-flash", duration=5), "Flash line B", 0.85),
        (dict(model="minimax-h3", duration=30), "OpenPix video group", 0.3),
        (dict(model="grok-imagine-video-1.5", duration=15, resolution="720p"), "OpenPix Grok group", 1.05),
        (dict(model="happywan", duration=30, resolution="720p"), "OpenPix Alibaba group", 6.9),
    ],
)
def test_routes(media_dir, raw, label, credits):
    img = str(media_dir / "face.png")
    raw = {k: ([img if r == "IMG" else r for r in v] if k == "refs" else (img if v == "IMG" else v)) for k, v in raw.items()}
    quote = q(**raw)
    assert quote["route"]["label"] == label
    assert quote["price"]["amount"] == pytest.approx(credits)


def test_over_limit_flag():
    assert q(model="seedance-2.5", duration=30, resolution="4k")["over_limit"] is True
    assert q(model="minimax-h3")["over_limit"] is False


def test_tie_prefers_stable(monkeypatch, media_dir):
    # Line E (risky) and Line W at the same price: stable W must win.
    real = pricing.openpix_price

    def fake(call_id, usage, table=None):
        out = real(call_id, usage, table)
        if call_id in ("seedance-2.5-line-e", "seedance-2.5-line-w"):
            out = dict(out, credits=1.0)
        return out

    monkeypatch.setattr(pricing, "openpix_price", fake)
    spec = plan.video_spec({"model": "seedance-2.5", "prompt": "x", "duration": 30, "refs": [str(media_dir / "face.png")]})
    viable, _ = plan.candidate_routes(spec, catalog.MODELS["seedance-2.5"])
    assert [r["label"] for r in viable[:2]] == ["Line W", "Line E"]


def test_exclude_gives_next_line():
    spec = plan.video_spec({"model": "seedance-2.5-flash", "prompt": "x", "duration": 5})
    first = plan.quote(spec)
    second = plan.quote(spec, exclude={first["route"]["route"]})
    assert second["route"]["label"] != first["route"]["label"]
    assert second["price"]["zl"] >= first["price"]["zl"]


def test_kovapi_video_prices():
    from ivg import pricing

    def spec(res, d, refs=()):
        return {"resolution": res, "duration": d, "refs": list(refs)}

    vid = {"type": "video", "seconds": 4.2}
    assert pricing.kovapi_video_usd("veo-3.1", spec("1080p", 8)) == 0.22
    assert pricing.kovapi_video_usd("seedance-2.5", spec("720p", 5)) == 0.95
    # with a reference video: (5 + 5) s at the reference-video rate
    assert pricing.kovapi_video_usd("seedance-2.5", spec("720p", 5, [vid])) == 1.15
    # Kling: rate x 0.6 x max(2 x 10, 10 + 5)
    assert pricing.kovapi_video_usd("kling-4.0", spec("720p", 10, [vid])) == round(0.09 * 0.6 * 20, 4)
    assert pricing.kovapi_video_usd("minimax-h3", spec("768p", 6, [vid])) == round(0.025 * 11, 4)
    with pytest.raises(IvgError):
        pricing.kovapi_video_usd("seedance-2.5", spec("720p", 5, [{"type": "video"}]))


def test_kovapi_image_prices_and_rules(media_dir):
    from ivg import pricing

    table = {"data": [{"model_name": m, "model_price": p} for m, p in
                      (("gpt-image-2.6-flare", 0.04), ("nano-banana-3", 0.02), ("midjourney", 0.045))]}
    assert pricing.kovapi_image_usd("gpt-image-2.6-flare", {"resolution": "2K", "quality": "max", "refs": 7}, table) == round(0.27 + 2 * 0.006, 4)
    assert pricing.kovapi_image_usd("gpt-image-2.6-flare", {"resolution": "1K", "quality": "auto", "refs": 0}, table) == 0.04
    assert pricing.kovapi_image_usd("nano-banana-3", {"resolution": "8K", "refs": 3}, table) == 0.09
    assert pricing.kovapi_image_usd("midjourney", {"resolution": "1K", "refs": 0}, table) == 0.055
    gif = plan.image_spec({"model": "gpt-image-2.6-flare", "prompt": "x", "format": "gif"})
    assert "no GIF" in plan.image_route_problems(gif, catalog.MODELS["gpt-image-2.6-flare"].routes[1])
    long_mj = plan.image_spec({"model": "mj-v8.2", "prompt": "x" * 1100})
    assert any("1024" in w for w in plan.image_route_problems(long_mj, catalog.MODELS["mj-v8.2"].routes[1]))


def test_kovapi_video_backup_rules(media_dir):
    img = str(media_dir / "face.png")
    grok = catalog.MODELS["grok-imagine-video-1.5"].routes[1]
    spec = plan.video_spec({"model": "grok-imagine-video-1.5", "prompt": "x", "first_frame": img})
    assert "no start frame" in plan.route_problems(spec, grok, {})
    # the backup never widens what a model can do
    with pytest.raises(IvgError):
        plan.video_spec({"model": "kling-4.0", "prompt": "x", "duration": 20})
    sd = plan.video_spec({"model": "seedance-2.5", "prompt": "x", "aspect": "21:9"})
    assert "no 21:9" in plan.route_problems(sd, catalog.MODELS["seedance-2.5"].routes[-1], {})
