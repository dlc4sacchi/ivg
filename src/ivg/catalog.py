"""The models ivg offers, their settings, limits and routes.

Routes are added by hand only. Video line limits come from OpenPix's
/v1/videos/models (live, cached, with a bundled snapshot); the rules OpenPix
only states in prose are coded here.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from importlib import resources
from typing import Any, Callable

from ivg import net
from ivg.paths import IvgError, cache_dir

VIDEO_CAPS_URL = "https://manxiaobai.top/v1/videos/models"
CAPS_MAX_AGE = 6 * 3600


@dataclass
class Param:
    name: str
    kind: str  # choice | int | float | bool | str | size | ref
    help: str
    choices: list | None = None
    min: float | None = None
    max: float | None = None
    default: Any = None

    def describe(self) -> dict:
        out = {"name": self.name, "type": self.kind, "help": self.help}
        if self.choices is not None:
            out["choices"] = self.choices
        if self.min is not None:
            out["min"] = self.min
        if self.max is not None:
            out["max"] = self.max
        if self.default is not None:
            out["default"] = self.default
        return out


@dataclass
class Route:
    call_id: str
    label: str
    provider: str = "openpix"
    caps_id: str | None = None
    risky: bool = False
    note: str = ""
    max_refs_total: int | None = None
    min_ref_video_pixels: int | None = None
    backup: bool = False  # used only after the main route failed

    @property
    def id(self) -> str:
        return f"{self.provider}:{self.call_id}"

    def caps_key(self) -> str:
        return self.caps_id or self.call_id


@dataclass
class Model:
    id: str
    kind: str  # image | video
    name: str
    maker: str
    summary: str
    params: list[Param]
    routes: list[Route]
    refs: dict  # max per type: image/video/audio
    notes: list[str] = field(default_factory=list)
    check: Callable[[dict], str | None] | None = None
    default: bool = False

    def param(self, name: str) -> Param | None:
        for p in self.params:
            if p.name == name:
                return p
        return None


# --------------------------------------------------------------------------
# Image models
# --------------------------------------------------------------------------

ASPECTS_10 = ["1:1", "3:2", "2:3", "4:3", "3:4", "4:5", "5:4", "16:9", "9:16", "21:9"]


def _p_aspect(choices, default="1:1"):
    return Param("aspect", "choice", "Aspect ratio.", choices=choices, default=default)


def _check_gpt(spec: dict) -> str | None:
    if spec.get("format") == "gif":
        if spec.get("refs"):
            return "GIF output is text only: remove the reference images."
        if spec.get("background") == "transparent":
            return "GIF output cannot have a transparent background."
    if spec.get("background") == "transparent" and spec.get("format") not in (None, "png"):
        return "A transparent background needs --format png."
    return None


def _check_seedream(spec: dict) -> str | None:
    aspect = spec.get("aspect")
    if spec.get("resolution") == "1.5K" and (aspect != "auto" or spec.get("size")):
        return "Seedream 1.5K only works with --aspect auto."
    limit = 10 if (not spec.get("size") and aspect in ("auto", "1:1")) else 9
    if len(spec.get("refs") or []) > limit:
        return f"With these size settings Seedream 5.5 takes at most {limit} reference images."
    return None


def _check_mj(spec: dict) -> str | None:
    refs = len(spec.get("refs") or [])
    budget = len(spec.get("prompt", "").strip()) + 110 * refs
    if budget > 3000:
        return f"Midjourney limit: prompt characters + 110 per reference image must be at most 3000 (now {budget})."
    return None


# KovAPI is a backup for every model it also sells (2026-12-18). It is used only after the OpenPix
# route failed: images switch automatically within the spending limit (see engine._auto_backup),
# videos wait for `ivg confirm`. Veo 3.1 is KovAPI's own. Limits and prices: docs.kovapi.com, 2026-12-18.
def _kov_backup(call_id: str, note: str) -> Route:
    return Route(call_id, "KovAPI (backup)", provider="kovapi", backup=True, note=note)


KOVAPI_SEEDREAM = _kov_backup("seedream-5.5", "1K or 2K, fixed aspect ratios")
KOVAPI_GROK = _kov_backup("grok-imagine-image-2.0", "1K or 2K, up to 3 reference images")

IMAGE_MODELS = [
    Model(
        id="nano-banana-3",
        kind="image",
        name="Nano Banana 3",
        maker="Google (Gemini)",
        summary="Strong all-rounder, good text in images, up to 8K. Same price at every size.",
        default=True,
        params=[
            _p_aspect(ASPECTS_10),
            Param("resolution", "choice", "Output size tier.", choices=["1K", "2K", "4K", "8K"], default="2K"),
        ],
        refs={"image": 14, "video": 0, "audio": 0},
        routes=[Route("gemini-nano-banana-3", "OpenPix Banana group"),
                _kov_backup("nano-banana-3", "1K to 8K, up to 14 reference images")],
        notes=["Reference images: up to 14 (OpenPix tested 15).", "Output may be JPEG."],
    ),
    *[
        Model(
            id=f"gpt-image-2.6-{variant}",
            kind="image",
            name=f"GPT Image 2.6 {variant.title()}",
            maker="OpenAI",
            summary=summary,
            params=[
                _p_aspect(ASPECTS_10),
                Param("resolution", "choice", "Output size tier (made at 1K, then enlarged).", choices=["1K", "2K", "4K"], default="2K"),
                Param("size", "size", "Exact pixels WxH (longest side up to 4096), or 'auto'. Overrides aspect/resolution."),
                Param("quality", "choice", "Generation quality (same price).", choices=["auto", "low", "medium", "high", "xhigh", "max"], default="max"),
                Param("complexity", "choice", "Layout complexity: low simple edits, medium normal, high complex layouts/lots of text.", choices=["low", "medium", "high"]),
                Param("format", "choice", "File type. gif makes a short looping animation (text only).", choices=["png", "jpeg", "webp", "gif"], default="png"),
                Param("background", "choice", "transparent gives a PNG with a transparent background.", choices=["transparent", "opaque", "auto"]),
            ],
            refs={"image": 10, "video": 0, "audio": 0},
            routes=[Route(f"gpt-image-2.6-{variant}-1k", "OpenPix GPT 1K group"),
                    _kov_backup(f"gpt-image-2.6-{variant}", "png/jpeg/webp (no GIF), price rises with quality")],
            notes=["Made at native 1K and enlarged up to 4096 px.", "GIF: text only, about 438 px, about 9 frames."],
            check=_check_gpt,
        )
        for variant, summary in (
            ("sunburst", "GPT Image 2.6 Sunburst: precise, follows instructions, good with text."),
            ("flare", "GPT Image 2.6 Flare: livelier, more stylised look."),
        )
    ],
    Model(
        id="grok-imagine-image-2.0",
        kind="image",
        name="Grok Imagine Image 2.0",
        maker="xAI",
        summary="Fast, photographic, loose with rules.",
        params=[
            _p_aspect(["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3"]),
            Param("resolution", "choice", "Output size tier.", choices=["1K", "1.5K", "2K"], default="2K"),
            Param("quality", "choice", "auto = low without references, medium with them.", choices=["auto", "low", "medium"], default="auto"),
        ],
        refs={"image": 5, "video": 0, "audio": 0},
        routes=[Route("grok-imagine-image-2.0", "OpenPix Grok group"), KOVAPI_GROK],
        notes=["Each reference image adds ¥0.0125."],
    ),
    Model(
        id="seedream-5.5",
        kind="image",
        name="Seedream 5.5",
        maker="ByteDance",
        summary="Clean, commercial look; strong at product and poster images.",
        params=[
            _p_aspect(["auto", "1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9"]),
            Param("resolution", "choice", "Output size tier (1.5K only with aspect auto).", choices=["1K", "1.5K", "2K"], default="2K"),
            Param("size", "size", "Exact pixels WxH, each side 1-4096, ratio between 1:3 and 3:1. Overrides aspect/resolution."),
        ],
        refs={"image": 10, "video": 0, "audio": 0},
        routes=[Route("seedream-5.5", "OpenPix Seedream group"), KOVAPI_SEEDREAM],
        notes=["Reference images: 10 with aspect auto or 1:1, otherwise 9."],
        check=_check_seedream,
    ),
    Model(
        id="mj-v8.2",
        kind="image",
        name="Midjourney v8.2",
        maker="Midjourney",
        summary="Artistic, stylised images. One run returns 4 images (plus a grid when available).",
        params=[
            _p_aspect(ASPECTS_10),
            Param("quality", "choice", "Midjourney quality (--q).", choices=["0.25", "0.5", "1", "2"]),
            Param("stylize", "int", "Style strength (--s).", min=0, max=1000),
            Param("chaos", "int", "Variety between the 4 images (--c).", min=0, max=100),
            Param("weird", "int", "Unusual look (--w).", min=0, max=3000),
            Param("exp", "int", "Aesthetic expressiveness (--exp).", min=0, max=100),
            Param("seed", "int", "Random seed.", min=0, max=4294967295),
            Param("raw", "bool", "Raw, more literal style (--raw)."),
            Param("tile", "bool", "Seamless tiling texture (--tile)."),
            Param("negative_prompt", "str", "Things to leave out (--no)."),
            Param("iw", "float", "Weight of reference images (--iw).", min=0, max=3),
            Param("oref", "ref", "Omni reference: character/subject image (file or https URL)."),
            Param("ow", "int", "Omni reference weight.", min=0, max=1000),
            Param("sref", "str", "Style reference: style code, 'random', image file or https URL."),
            Param("sw", "int", "Style reference weight.", min=0, max=1000),
            Param("sv", "choice", "Style reference version.", choices=["1", "2", "3", "4", "6"]),
            Param("dref", "ref", "Detail reference image (file or https URL)."),
            Param("dw", "int", "Detail reference weight.", min=0, max=100),
        ],
        refs={"image": 5, "video": 0, "audio": 0},
        routes=[Route("mj-v8.2", "OpenPix Midjourney group"),
                _kov_backup("midjourney", "fast mode; prompt with settings under 1024 characters; oref/dref/sref as https links")],
        notes=["Prompt characters + 110 per reference image: at most 3000.", "Fixed 1K output."],
        check=_check_mj,
    ),
]


# --------------------------------------------------------------------------
# Video models
# --------------------------------------------------------------------------


def _total_refs(spec: dict) -> int:
    return len(spec.get("refs") or [])


def _count(spec: dict, kind: str) -> int:
    return sum(1 for r in spec.get("refs") or [] if r["type"] == kind)


def _check_minimax(spec: dict) -> str | None:
    d = spec["duration"]
    if d > 8 and spec["aspect"] not in ("16:9", "9:16"):
        return "Above 8 s MiniMax H3 only makes 16:9 or 9:16."
    if spec.get("first_frame") or spec.get("last_frame"):
        if d > 8:
            return "MiniMax H3 start/end frames only work on 2-8 s clips."
        if not spec.get("last_frame"):
            return "MiniMax H3 needs an end frame (start + end, or end only); a start frame alone is not allowed."
    images = _count(spec, "image")
    limit = 8 if d <= 8 else 7 if d <= 15 else 9
    if images > limit:
        return f"At {d} s MiniMax H3 takes at most {limit} reference images."
    if _total_refs(spec) > 12:
        return "MiniMax H3 takes at most 12 reference files in total."
    return None


def _check_kling(fixed_with_refs: int, plain: tuple[int, ...]):
    def check(spec: dict) -> str | None:
        images = _count(spec, "image")
        d = spec["duration"]
        if images:
            if d != fixed_with_refs:
                return f"With reference images this Kling model always makes a {fixed_with_refs} s clip: use --duration {fixed_with_refs}."
            if spec.get("audio") == "off":
                return "With reference images Kling keeps its sound on: drop --audio off."
        elif d not in plain:
            return f"Without reference images this Kling model makes {' or '.join(map(str, plain))} s clips."
        return None

    return check


def _check_happywan(spec: dict) -> str | None:
    if _total_refs(spec) > 50:
        return "HappyWan takes at most 50 reference files in total."
    return None


def _check_seedance(spec: dict) -> str | None:
    videos = [r for r in spec.get("refs") or [] if r["type"] == "video"]
    total = 0.0
    for ref in videos:
        seconds = ref.get("seconds")
        if seconds is None:
            continue
        if seconds < 2 or seconds > 30:
            return f"Seedance reference videos must each be 2-30 s ({ref['src']} is {seconds:.1f} s)."
        total += seconds
    if total > 30.5:
        return f"Seedance reference videos may total at most 30 s (now {total:.1f} s)."
    return None


SEEDANCE_LINES = [
    Route("seedance-2.5-line-b", "Line B", note="all qualities incl. 4K"),
    Route("seedance-2.5-line-e", "Line E", risky=True, note="may stop any time; needs a reference image", min_ref_video_pixels=407_696),
    Route("seedance-2.5-line-w", "Line W", note="720p, one price per clip", max_refs_total=30),
    Route("seedance-2.5-line-y", "Line Y", risky=True, note="may stop any time; always 30 s", max_refs_total=40),
    Route("seedance-2.5-line-a", "Line A", note="start/end frames, sound switch"),
    Route("JM-seedance-2.5-720p", "JM 720p", note="via the Jimeng app", max_refs_total=30),
    Route("JM-seedance-2.5-720p-满参", "JM 720p full", note="via the Jimeng app, takes reference videos", max_refs_total=30),
    Route("JM-seedance-2.5-480p-满参", "JM 480p full", note="via the Jimeng app", max_refs_total=30),
    Route("JM-seedance-2.5-1080p", "JM 1080p", note="via the Jimeng app", max_refs_total=30),
]

FLASH_LINES = [
    Route("2.5flash-d", "Flash line D", note="720p, one price per clip", max_refs_total=20),
    Route("seedance-2.5-flash-line-b", "Flash line B", max_refs_total=20),
    Route("seedance-2.5-flash-line-a", "Flash line A", note="start/end frames, sound switch", max_refs_total=20),
    Route("JM-seedance-2.5-flash-480p-满参", "JM Flash 480p", note="via the Jimeng app", max_refs_total=20),
    Route("JM-seedance-2.5-flash-720p-满参", "JM Flash 720p", note="via the Jimeng app", max_refs_total=20),
]

def _video_params(durations_help: str, default_duration: int, extra: list[Param] | None = None) -> list[Param]:
    return [
        Param("duration", "int", durations_help, default=default_duration),
        Param("resolution", "choice", "Output resolution (see limits)."),
        Param("aspect", "choice", "Aspect ratio.", default="16:9"),
        Param("audio", "choice", "Sound on/off where the model has a switch. Leave out to let the model decide.", choices=["on", "off"]),
        *(extra or []),
    ]


VIDEO_MODELS = [
    Model(
        id="minimax-h3",
        kind="video",
        name="MiniMax H3",
        maker="MiniMax (Hailuo)",
        summary="Cheap, good motion. 2-15 s, or exactly 20 or 30 s. One price per clip.",
        default=True,
        params=_video_params("2-15, 20 or 30 seconds.", 6),
        refs={"image": 9, "video": 3, "audio": 3},
        routes=[Route("MiniMax-H3", "OpenPix video group"), _kov_backup("minimax-h3", "4-15 s, 768p")],
        notes=[
            "Resolution is automatic: 768p up to 15 s, 672p at 20 or 30 s.",
            "Above 8 s only 16:9 or 9:16.",
            "Start/end frames: 2-8 s only; end frame required (end only is fine, start only is not).",
            "Reference images: 8 (2-8 s), 7 (9-15 s), 9 (20/30 s); 3 videos, 3 audio, 12 files in total.",
        ],
        check=_check_minimax,
    ),
    Model(
        id="gemini-omni-1.2-flash",
        kind="video",
        name="Gemini Omni 1.2 Flash",
        maker="Google",
        summary="3-15 s, 720p to 4K at one price per clip.",
        params=_video_params("3-15 seconds.", 5),
        refs={"image": 10, "video": 3, "audio": 0},
        routes=[Route("gemini-omni-1.2-flash", "OpenPix video group"),
                _kov_backup("gemini-omni-1.2-flash", "up to 3 reference images, no reference videos")],
        notes=["16:9 or 9:16 only.", "Start frame, or start + end."],
    ),
    Model(
        id="kling-4.0",
        kind="video",
        name="Kling 4.0",
        maker="Kuaishou",
        summary="Very cheap 5 s clips (6 s with reference images), 720p, sound switch.",
        params=_video_params("5 s, or 6 s with reference images.", 5),
        refs={"image": 10, "video": 0, "audio": 0},
        routes=[Route("kling-v4.0", "OpenPix video group"), _kov_backup("kling-4.0", "sound always on")],
        notes=["In prompts write @image1; ivg turns it into Kling's image_1.", "Content-moderation failures are not refunded (since 2026-12-04)."],
        check=_check_kling(6, (5,)),
    ),
    Model(
        id="kling-4.0-flash",
        kind="video",
        name="Kling 4.0 Flash",
        maker="Kuaishou",
        summary="Very cheap 5 or 10 s clips (11 s with reference images), 720p.",
        params=_video_params("5 or 10 s, or 11 s with reference images.", 5),
        refs={"image": 10, "video": 0, "audio": 0},
        routes=[Route("kling-v4.0-flash", "OpenPix video group"), _kov_backup("kling-4.0-flash", "no start frame, sound always on")],
        notes=["Start frame only (no end frame).", "Content-moderation failures are not refunded (since 2026-12-04)."],
        check=_check_kling(11, (5, 10)),
    ),
    Model(
        id="seedance-2.5",
        kind="video",
        name="Seedance 2.5",
        maker="ByteDance",
        summary="Top quality, 4-30 s, up to 4K, many references. ivg picks the cheapest line that can do the job.",
        params=_video_params(
            "4-30 seconds.",
            5,
        ),
        refs={"image": 30, "video": 10, "audio": 10},
        routes=[*SEEDANCE_LINES, _kov_backup("seedance-2.5", "no start/end frames, sound always on")],
        notes=[
            "Reference videos: each 2-30 s, 30 s in total.",
            "Lines E and Y may stop any time; when prices tie a stable line wins.",
            "4K and cheap 1080p only exist on Line B.",
        ],
        check=_check_seedance,
    ),
    Model(
        id="seedance-2.5-flash",
        kind="video",
        name="Seedance 2.5 Flash",
        maker="ByteDance",
        summary="Faster, cheaper Seedance, 4-30 s, 480p/720p.",
        params=_video_params(
            "4-30 seconds.",
            5,
            [],
        ),
        refs={"image": 10, "video": 5, "audio": 5},
        routes=[*FLASH_LINES, _kov_backup("seedance-2.5-flash", "no start/end frames, sound always on")],
        notes=["At most 20 reference files in total.", "Reference videos: each 2-30 s, 30 s in total."],
        check=_check_seedance,
    ),
    Model(
        id="grok-imagine-video-1.5",
        kind="video",
        name="Grok Imagine Video 1.5",
        maker="xAI",
        summary="4-15 s, 480p-1080p, many aspect ratios, priced per second.",
        params=_video_params("4-15 seconds.", 6),
        refs={"image": 14, "video": 0, "audio": 0},
        routes=[Route("grok-imagine-video-1.5", "OpenPix Grok group"),
                _kov_backup("grok-imagine-video-1.5", "references only (no start frame), up to 7 images")],
        notes=["Start frame only.", "1080p pixel size varies with aspect ratio."],
    ),
    Model(
        id="happywan",
        kind="video",
        name="HappyWan",
        maker="Alibaba (Wan)",
        summary="Long clips: 4-45 s, 480p-1080p, up to 50 reference images.",
        params=_video_params("4-45 seconds.", 5),
        refs={"image": 50, "video": 0, "audio": 10},
        routes=[Route("happywan", "OpenPix Alibaba group"), _kov_backup("happywan", "sound always on")],
        notes=["Reference audio needs at least one reference image.", "At most 50 reference files in total."],
        check=_check_happywan,
    ),
    Model(
        id="veo-3.1",
        kind="video",
        name="Veo 3.1",
        maker="Google",
        summary="8 s clips with sound, 720p or 1080p, one price per clip. Runs on KovAPI.",
        params=_video_params("Always 8 seconds.", 8),
        refs={"image": 3, "video": 0, "audio": 0},
        routes=[Route("veo-3.1", "KovAPI", provider="kovapi")],
        notes=["16:9 or 9:16 only. Sound is always on.",
               "Start frame, or start + end (720p only); or 1-3 reference images.",
               "Usually ready in 1-3 minutes."],
    ),
]

MODELS = {m.id: m for m in IMAGE_MODELS + VIDEO_MODELS}
DEFAULT = {"image": "nano-banana-3", "video": "minimax-h3"}


def get_model(model_id: str | None, kind: str) -> Model:
    model_id = model_id or DEFAULT[kind]
    model = MODELS.get(model_id)
    if model is None:
        names = ", ".join(m.id for m in (IMAGE_MODELS if kind == "image" else VIDEO_MODELS))
        raise IvgError(f"Unknown {kind} model {model_id!r}. {kind.title()} models: {names}.", code="bad_model")
    if model.kind != kind:
        raise IvgError(f"{model_id} is an {model.kind} model; use `ivg {model.kind}`.", code="bad_model")
    return model


# --------------------------------------------------------------------------
# Video line capabilities
# --------------------------------------------------------------------------

_caps_memo: dict | None = None


def video_caps(refresh: bool = False) -> tuple[dict, str]:
    """{caps_id: capability dict} from /v1/videos/models (cached), and source."""
    global _caps_memo
    path = cache_dir() / "video-caps.json"
    data, source = None, None
    if not refresh and _caps_memo is not None:
        return _caps_memo["by_id"], _caps_memo["source"]
    if path.is_file():
        try:
            cached = json.loads(path.read_text())
            if not refresh and time.time() - cached.get("_fetched", 0) < CAPS_MAX_AGE:
                data, source = cached, "cache"
        except ValueError:
            cached = None
    else:
        cached = None
    if data is None:
        try:
            status, live = net.get_json(VIDEO_CAPS_URL, timeout=30, tries=2)
            if status == 200 and live.get("data"):
                live["_fetched"] = time.time()
                path.write_text(json.dumps(live, ensure_ascii=False))
                data, source = live, "live"
        except net.NetworkError:
            pass
    if data is None and cached:
        data, source = cached, "cache-stale"
    if data is None:
        data = json.loads(resources.files("ivg.data").joinpath("video-caps.json").read_text(encoding="utf-8"))
        source = "snapshot"
    by_id = {m["id"]: m for m in data.get("data", [])}
    _caps_memo = {"by_id": by_id, "source": source}
    return by_id, source


def _kov(durations, resolutions, aspects, *, first=False, last=False, images=0, videos=0, audio=0,
         video_seconds=0, **extra) -> dict:
    """A KovAPI video model's limits, in the same shape as OpenPix's /v1/videos/models."""
    return {
        "durations": list(durations), "resolutions": resolutions, "aspect_ratios": aspects,
        "generate_audio": [], "audio_always": True, "text_to_video": True,
        "media": {
            "first_frame": first, "last_frame": last, "last_frame_alone": False,
            "reference_image": {"max": images} if images else None,
            "reference_video": {"max": videos} if videos else None,
            "reference_audio": {"max": audio} if audio else None,
        },
        "ref_video_seconds": video_seconds,
        **extra,
    }


# From docs.kovapi.com/<model> (2026-12-18), with ivg's resolution names (KovAPI wants "720P").
KOVAPI_VIDEO_CAPS = {
    "veo-3.1": _kov([8], ["720p", "1080p"], ["16:9", "9:16"], first=True, last=True, images=3,
                    last_frame_resolution="720p"),
    "minimax-h3": _kov(range(4, 16), ["768p"], ["16:9", "9:16", "1:1", "4:3", "3:4", "3:2", "2:3", "21:9"],
                       first=True, last=True, images=9, videos=3, audio=3, video_seconds=15),
    "gemini-omni-1.2-flash": _kov(range(3, 16), ["720p", "1080p", "4k"], ["16:9", "9:16"], first=True, last=True,
                                  images=3, frames_max_duration=10),
    "kling-4.0": _kov(range(3, 31), ["720p", "1080p"], ["16:9", "9:16", "1:1", "21:9"], first=True, last=True,
                      images=10, videos=5, video_seconds=30),
    "kling-4.0-flash": _kov(range(3, 21), ["720p"], ["16:9", "9:16", "1:1", "21:9"], images=10, videos=5,
                            video_seconds=20),
    "seedance-2.5": _kov(range(4, 31), ["480p", "720p", "1080p", "4k"], ["16:9", "9:16", "1:1", "4:3", "3:4", "adaptive"],
                         images=30, videos=10, audio=10, video_seconds=30),
    "seedance-2.5-flash": _kov(range(4, 31), ["480p", "720p"], ["16:9", "9:16", "1:1", "4:3", "3:4"],
                               images=10, videos=5, audio=5, video_seconds=30),
    "grok-imagine-video-1.5": _kov(range(4, 16), ["480p", "720p", "1080p"], ["16:9", "9:16", "1:1", "4:3", "3:4"],
                                   images=7),
    "happywan": _kov(range(2, 46), ["480p", "720p", "1080p"], ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"],
                     images=50, videos=10, audio=10, video_seconds=45),
}


def caps_for(route: Route, caps: dict) -> dict | None:
    if route.provider == "kovapi":
        return KOVAPI_VIDEO_CAPS.get(route.call_id)
    return caps.get(route.caps_key())


def model_video_limits(model: Model, caps: dict) -> dict:
    """Union of a video model's main route limits (backups never widen what a model can do)."""
    durations, resolutions, aspects, audio = set(), [], [], set()
    for route in model.routes:
        if route.backup:
            continue
        c = caps_for(route, caps)
        if not c:
            continue
        durations |= set(c.get("durations") or [])
        for r in c.get("resolutions") or []:
            if r not in resolutions:
                resolutions.append(r)
        for a in c.get("aspect_ratios") or []:
            if a not in aspects and a != "adaptive":
                aspects.append(a)
        audio |= set(c.get("generate_audio") or [])
    order = {"480p": 0, "672p": 1, "720p": 2, "768p": 3, "1080p": 4, "4k": 5}
    resolutions.sort(key=lambda r: order.get(r, 9))
    return {
        "durations": sorted(durations),
        "resolutions": resolutions,
        "aspects": aspects,
        "audio_switch": bool(audio),
    }


# --------------------------------------------------------------------------
# Prompt reference tags
# --------------------------------------------------------------------------

TAG = re.compile(r"@(image|video|audio)(\d+)\b", re.IGNORECASE)


def check_tags(prompt: str, refs: list[dict]) -> str | None:
    counts = {"image": 0, "video": 0, "audio": 0}
    for ref in refs:
        counts[ref["type"]] += 1
    for match in TAG.finditer(prompt):
        kind, number = match.group(1).lower(), int(match.group(2))
        if number < 1 or number > counts[kind]:
            have = counts[kind]
            return f"The prompt mentions @{kind}{number} but there {'is' if have == 1 else 'are'} {have} reference {kind}{'' if have == 1 else 's'}."
    return None


def convert_tags(prompt: str, style: str) -> str:
    """Turn the agent's @image1/@video1/@audio1 into a provider's own style."""
    if style == "kling":
        return TAG.sub(lambda m: f"{m.group(1).lower()}_{m.group(2)}", prompt)
    if style == "words":
        return TAG.sub(lambda m: f"{m.group(1).lower()} {m.group(2)}", prompt)
    if style == "kovapi":
        return TAG.sub(lambda m: f"@{m.group(1).title()}{m.group(2)}", prompt)
    return TAG.sub(lambda m: f"@{m.group(1).lower()}{m.group(2)}", prompt)
