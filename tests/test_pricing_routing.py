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
        (dict(model="seedance-2.5", duration=15, resolution="1080p", real_people=True), "JM 1080p", 16.05),
        (dict(model="seedance-2.5", duration=15, first_frame="IMG", last_frame="IMG"), "JM 720p", 4.95),
        (dict(model="seedance-2.5", duration=15, audio="off"), "Line A", 6.3),
        (dict(model="seedance-2.5-flash", duration=15), "Flash line D", 2.5),
        (dict(model="seedance-2.5-flash", duration=5), "Flash line B", 0.85),
        (dict(model="seedance-2.5-flash", duration=5, real_people=True), "JM Flash 720p", 1.125),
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
    assert q(model="seedance-2.5", duration=15, resolution="1080p", real_people=True)["over_limit"] is True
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


def test_4k_real_people_refused():
    with pytest.raises(IvgError) as err:
        q(model="seedance-2.5", duration=10, resolution="4k", real_people=True)
    assert err.value.code == "no_route"


def test_exclude_gives_next_line():
    spec = plan.video_spec({"model": "seedance-2.5-flash", "prompt": "x", "duration": 5})
    first = plan.quote(spec)
    second = plan.quote(spec, exclude={first["route"]["route"]})
    assert second["route"]["label"] != first["route"]["label"]
    assert second["price"]["zl"] >= first["price"]["zl"]
