#!/usr/bin/env python3
"""
aegisub-inkflow: ass_handwriting_reveal.py
------------------------------------------
Self-contained CLI, Aegisub worker, and optional Tkinter GUI that generates
realistic frame-by-frame handwriting / calligraphy reveal effects in ASS
subtitle format for both Arabic (RTL cursive) and Latin (LTR) text.

Features:
- Cross-platform font lookup with fontTools OS/2 libass/VSFilter metric calibration
- Pillow + libraqm/HarfBuzz shaping (with arabic-reshaper + python-bidi fallback)
- OpenCV connected-component separation (main cursive bodies vs. floating dots/diacritics)
- scikit-image morphological skeletonization + directional momentum-walk stroke ordering
- Incremental Shapely capsule union + simplify(0.8) + winding-safe ASS \\clip(m ...)
- Optional 1-layer or 2-layer glowing \\p1 pen-tip marker at the active stroke nib
- Standalone modes: --job-json (Aegisub worker), --text (single line), --input (batch .ass), --gui (Tkinter)
"""

from __future__ import annotations

import argparse
import dataclasses
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

def _preload_windows_fribidi() -> None:
    """Ensure Pillow's vendored libraqm shim can load FriBiDi DLL on Windows."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        cand_dirs: List[Path] = []
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            cand_dirs.append(Path(meipass))
        cand_dirs.append(Path(__file__).resolve().parent)
        cand_dirs.append(Path(sys.executable).resolve().parent)

        dll_names = ("fribidi-0.dll", "fribidi.dll", "libfribidi-0.dll")
        for d in cand_dirs:
            if not d.is_dir():
                continue
            if hasattr(os, "add_dll_directory"):
                try:
                    os.add_dll_directory(str(d))
                except OSError:
                    pass
            for name in dll_names:
                fp = d / name
                if fp.is_file():
                    try:
                        ctypes.CDLL(str(fp))
                        return
                    except OSError:
                        pass
    except Exception:
        pass


_preload_windows_fribidi()

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont, features as pil_features
from scipy.ndimage import distance_transform_edt
from shapely.geometry import GeometryCollection, LineString, MultiPolygon, Point, Polygon
from shapely.geometry.polygon import orient as shapely_orient
from shapely.ops import unary_union
from skimage.morphology import skeletonize

try:
    from fontTools.ttLib import TTCollection, TTFont

    HAS_FONTTOOLS = True
except Exception:
    TTCollection = None  # type: ignore
    TTFont = None  # type: ignore
    HAS_FONTTOOLS = False

try:
    import arabic_reshaper
    from bidi.algorithm import get_display as bidi_get_display

    HAS_ARABIC_FALLBACK = True
except Exception:
    arabic_reshaper = None  # type: ignore
    bidi_get_display = None  # type: ignore
    HAS_ARABIC_FALLBACK = False


# =============================================================================
# Constants & Defaults
# =============================================================================

DEFAULT_DIRECTION = "Auto-Detect"
DEFAULT_BRUSH_RADIUS = 6.0
DEFAULT_EASING = "Ease-In-Out"
DEFAULT_END_HOLD_PCT = 15.0
DEFAULT_PEN_TIP_ENABLED = True
DEFAULT_PEN_TIP_STYLE = "2-Layer Glow (Halo + Core)"
DEFAULT_PEN_TIP_COLOR = "#FFF8DC"
DEFAULT_PEN_TIP_GLOW_SIZE = 8.0
DEFAULT_SIMPLIFY_TOLERANCE = 0.8
DEFAULT_FALLBACK_FPS = 23.976

DIRECTION_CHOICES = [
    "Auto-Detect",
    "Arabic (RTL Cursive)",
    "Latin (LTR)",
]
EASING_CHOICES = [
    "Linear",
    "Ease-In-Out",
    "Ease-Out",
]
PEN_TIP_STYLES = [
    "2-Layer Glow (Halo + Core)",
    "Single Dot",
]

ARABIC_RANGE_RE = re.compile(
    r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]"
)
LATIN_RANGE_RE = re.compile(r"[A-Za-z\u00C0-\u024F]")

OVERRIDE_BLOCK_RE = re.compile(r"\{([^}]*)\}")
TAG_NUM_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)")
CLIP_TAG_RE = re.compile(r"\\i?clip\([^)]*\)")

_WARNED_NO_RAQM = False
_FONT_CACHE: Dict[Tuple[str, bool, bool], "ResolvedFont"] = {}
_SYSTEM_FONT_INDEX: Optional[List[Tuple[str, int, Tuple[str, ...], str, bool, bool]]] = None
_WINDOWS_GDI_ENUM_CACHE: Optional[List[Any]] = None
_WINDOWS_DWRITE_FILES_CACHE: Optional[List[Tuple[str, int]]] = None


# =============================================================================
# Data Models
# =============================================================================


@dataclass
class RevealConfig:
    direction: str = DEFAULT_DIRECTION
    brush_radius: float = DEFAULT_BRUSH_RADIUS
    easing: str = DEFAULT_EASING
    end_hold_pct: float = DEFAULT_END_HOLD_PCT
    pen_tip_enabled: bool = DEFAULT_PEN_TIP_ENABLED
    pen_tip_style: str = DEFAULT_PEN_TIP_STYLE
    pen_tip_color: str = DEFAULT_PEN_TIP_COLOR
    pen_tip_glow_size: float = DEFAULT_PEN_TIP_GLOW_SIZE
    simplify_tolerance: float = DEFAULT_SIMPLIFY_TOLERANCE
    fallback_fps: float = DEFAULT_FALLBACK_FPS

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "RevealConfig":
        if not data:
            return cls()
        return cls(
            direction=str(data.get("direction", DEFAULT_DIRECTION)),
            brush_radius=float(data.get("brush_radius", DEFAULT_BRUSH_RADIUS)),
            easing=str(data.get("easing", DEFAULT_EASING)),
            end_hold_pct=max(0.0, min(90.0, float(data.get("end_hold_pct", DEFAULT_END_HOLD_PCT)))),
            pen_tip_enabled=bool(data.get("pen_tip_enabled", DEFAULT_PEN_TIP_ENABLED)),
            pen_tip_style=str(data.get("pen_tip_style", DEFAULT_PEN_TIP_STYLE)),
            pen_tip_color=str(data.get("pen_tip_color", DEFAULT_PEN_TIP_COLOR)),
            pen_tip_glow_size=max(1.0, float(data.get("pen_tip_glow_size", DEFAULT_PEN_TIP_GLOW_SIZE))),
            simplify_tolerance=max(0.0, float(data.get("simplify_tolerance", DEFAULT_SIMPLIFY_TOLERANCE))),
            fallback_fps=max(1.0, float(data.get("fallback_fps", DEFAULT_FALLBACK_FPS))),
        )


@dataclass
class StyleSpec:
    name: str = "Default"
    fontname: str = "DejaVu Sans"
    fontsize: float = 72.0
    primary_colour: str = "&H00FFFFFF"
    secondary_colour: str = "&H000000FF"
    outline_colour: str = "&H00000000"
    back_colour: str = "&H00000000"
    bold: int = 0
    italic: int = 0
    underline: int = 0
    strikeout: int = 0
    scale_x: float = 100.0
    scale_y: float = 100.0
    spacing: float = 0.0
    angle: float = 0.0
    border_style: int = 1
    outline: float = 2.0
    shadow: float = 1.0
    alignment: int = 2
    margin_l: int = 10
    margin_r: int = 10
    margin_v: int = 10
    encoding: int = 1

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "StyleSpec":
        return cls(
            name=str(data.get("name", "Default")),
            fontname=str(data.get("fontname", "DejaVu Sans")),
            fontsize=float(data.get("fontsize", 72.0)),
            primary_colour=str(data.get("primary_colour", "&H00FFFFFF")),
            secondary_colour=str(data.get("secondary_colour", "&H000000FF")),
            outline_colour=str(data.get("outline_colour", "&H00000000")),
            back_colour=str(data.get("back_colour", "&H00000000")),
            bold=int(bool(data.get("bold", 0))) if isinstance(data.get("bold", 0), bool) else int(data.get("bold", 0)),
            italic=int(bool(data.get("italic", 0))) if isinstance(data.get("italic", 0), bool) else int(data.get("italic", 0)),
            underline=int(bool(data.get("underline", 0))) if isinstance(data.get("underline", 0), bool) else int(data.get("underline", 0)),
            strikeout=int(bool(data.get("strikeout", 0))) if isinstance(data.get("strikeout", 0), bool) else int(data.get("strikeout", 0)),
            scale_x=float(data.get("scale_x", 100.0)),
            scale_y=float(data.get("scale_y", 100.0)),
            spacing=float(data.get("spacing", 0.0)),
            angle=float(data.get("angle", 0.0)),
            border_style=int(data.get("border_style", 1)),
            outline=float(data.get("outline", 2.0)),
            shadow=float(data.get("shadow", 1.0)),
            alignment=int(data.get("alignment", 2)),
            margin_l=int(data.get("margin_l", 10)),
            margin_r=int(data.get("margin_r", 10)),
            margin_v=int(data.get("margin_v", 10)),
            encoding=int(data.get("encoding", 1)),
        )

    def to_ass_line(self) -> str:
        return (
            f"Style: {self.name},{self.fontname},{self.fontsize:g},"
            f"{self.primary_colour},{self.secondary_colour},{self.outline_colour},{self.back_colour},"
            f"{self.bold},{self.italic},{self.underline},{self.strikeout},"
            f"{self.scale_x:g},{self.scale_y:g},{self.spacing:g},{self.angle:g},"
            f"{self.border_style},{self.outline:g},{self.shadow:g},"
            f"{self.alignment},{self.margin_l},{self.margin_r},{self.margin_v},{self.encoding}"
        )


@dataclass
class FrameInterval:
    start_ms: int
    end_ms: int


@dataclass
class LineJob:
    layer: int
    start_ms: int
    end_ms: int
    style_name: str
    text: str
    style: StyleSpec
    actor: str = ""
    margin_l: int = 0
    margin_r: int = 0
    margin_v: int = 0
    effect: str = ""
    frames: Optional[List[FrameInterval]] = None


@dataclass
class AssEvent:
    event_type: str
    layer: int
    start_ms: int
    end_ms: int
    style: str
    name: str
    margin_l: int
    margin_r: int
    margin_v: int
    effect: str
    text: str

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)

    def to_ass_line(self) -> str:
        return (
            f"{self.event_type}: {self.layer},"
            f"{ms_to_ass_time(self.start_ms)},{ms_to_ass_time(self.end_ms)},"
            f"{self.style},{self.name},{self.margin_l},{self.margin_r},{self.margin_v},"
            f"{self.effect},{self.text}"
        )


@dataclass
class ResolvedFont:
    path: str
    index: int
    family: str
    upem: int
    win_ascent: int
    win_descent: int
    bold: bool = False
    italic: bool = False

    def metrics_for_fontsize(self, fontsize: float) -> Tuple[float, float, float]:
        """Return (em_px, ascent_px, descent_px) matching libass / VSFilter."""
        total = max(1, self.win_ascent + self.win_descent)
        scale = fontsize / total
        em_px = fontsize * self.upem / total
        ascent_px = self.win_ascent * scale
        descent_px = self.win_descent * scale
        return em_px, ascent_px, descent_px


@dataclass
class ParsedProps:
    fontname: str
    fontsize: float
    pos_x: float
    pos_y: float
    has_pos: bool
    alignment: int
    bold: bool
    italic: bool
    spacing: float
    scale_x: float
    scale_y: float
    bord: float
    xbord: Optional[float]
    ybord: Optional[float]
    shad: float
    primary_colour: str
    outline_colour: str
    frz: float
    raw_lines: List[str]
    plain_text: str


@dataclass
class StrokeComponent:
    comp_id: int
    bbox: Tuple[int, int, int, int]  # (x, y, w, h) in canvas coords
    area: float
    centroid: Tuple[float, float]
    is_floating: bool
    polylines: List[List[Tuple[float, float]]] = field(default_factory=list)
    territory: Optional[Any] = None


@dataclass
class StrokeSegment:
    """A continuous polyline in ASS screen coordinates."""
    points: List[Tuple[float, float]]
    is_floating: bool = False
    line_index: int = 0
    territory: Optional[Any] = None


@dataclass
class RevealPreviewData:
    """Intermediate geometry bundle used by both ASS compilation and GUI preview."""
    direction: str
    play_res_x: int
    play_res_y: int
    effective_radius: float
    segments: List[StrokeSegment]
    text_image_rgba: Image.Image
    canvas_origin_ass: Tuple[float, float]
    canvas_ss: int
    bbox_ass: Tuple[float, float, float, float]
    resolved_font: str = ""
    resolved_font_path: str = ""


# =============================================================================
# Time, Color & Direction Helpers
# =============================================================================


def ms_to_ass_time(ms: int) -> str:
    ms = max(0, int(round(ms)))
    total_cs = (ms + 5) // 10
    cs = total_cs % 100
    total_s = total_cs // 100
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def ass_time_to_ms(ts: str) -> int:
    ts = ts.strip()
    m = re.match(r"^(\d+):(\d{1,2}):(\d{1,2})\.(\d{1,3})$", ts)
    if not m:
        raise ValueError(f"Invalid ASS timestamp: {ts!r}")
    h, mi, s, frac = m.groups()
    frac_ms = int(frac.ljust(3, "0")[:3])
    return ((int(h) * 60 + int(mi)) * 60 + int(s)) * 1000 + frac_ms


def hex_to_ass_bgr(hex_color: str) -> str:
    """Convert '#RRGGBB' (or 'RRGGBB' or '&HBBGGRR&') to ASS '&HBBGGRR&'."""
    s = hex_color.strip()
    if s.upper().startswith("&H"):
        clean = s.upper().lstrip("&H").rstrip("&")
        if len(clean) == 8:
            clean = clean[2:]
        clean = clean.zfill(6)[-6:]
        return f"&H{clean}&"
    s = s.lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6 or not re.match(r"^[0-9A-Fa-f]{6}$", s):
        return "&HDCF8FF&"  # fallback warm white #FFF8DC
    r, g, b = s[0:2].upper(), s[2:4].upper(), s[4:6].upper()
    return f"&H{b}{g}{r}&"


def ass_color_to_rgb(ass_color: str) -> Tuple[int, int, int]:
    """Convert ASS '&HAABBGGRR' / '&HBBGGRR&' to (R, G, B) tuple."""
    s = ass_color.strip().upper().replace("&H", "").replace("&", "")
    if len(s) >= 6:
        s = s[-6:]
        try:
            b = int(s[0:2], 16)
            g = int(s[2:4], 16)
            r = int(s[4:6], 16)
            return (r, g, b)
        except ValueError:
            pass
    return (255, 255, 255)


def detect_direction(text: str, configured: str = DEFAULT_DIRECTION) -> str:
    """Return 'rtl' or 'ltr'."""
    cfg = (configured or "").strip().lower()
    if "arabic" in cfg or cfg == "rtl":
        return "rtl"
    if "latin" in cfg or cfg == "ltr":
        return "ltr"
    ar_count = len(ARABIC_RANGE_RE.findall(text))
    lat_count = len(LATIN_RANGE_RE.findall(text))
    if ar_count > 0 and ar_count >= lat_count:
        return "rtl"
    return "ltr"


def apply_easing(u: float, easing: str) -> float:
    u = max(0.0, min(1.0, float(u)))
    name = (easing or "").strip().lower()
    if "in-out" in name or "inout" in name:
        return 0.5 - 0.5 * math.cos(math.pi * u)
    if "out" in name:
        return 1.0 - (1.0 - u) * (1.0 - u)
    return u


def generate_frame_intervals(
    start_ms: int,
    end_ms: int,
    fps: float = DEFAULT_FALLBACK_FPS,
    explicit_frames: Optional[Sequence[FrameInterval]] = None,
) -> List[FrameInterval]:
    if explicit_frames:
        valid = [
            FrameInterval(int(f.start_ms), int(f.end_ms))
            for f in explicit_frames
            if int(f.end_ms) > int(f.start_ms)
        ]
        if valid:
            return valid

    duration = max(1, end_ms - start_ms)
    fps = max(1.0, float(fps))
    frame_dur = 1000.0 / fps
    n_frames = max(1, int(math.ceil(duration / frame_dur)))
    intervals: List[FrameInterval] = []
    for i in range(n_frames):
        f_start = start_ms + int(round(i * frame_dur))
        f_end = end_ms if i == n_frames - 1 else min(end_ms, start_ms + int(round((i + 1) * frame_dur)))
        if f_end > f_start:
            intervals.append(FrameInterval(f_start, f_end))
    return intervals or [FrameInterval(start_ms, end_ms)]


# =============================================================================
# ASS Parsing & Override Tag Helpers
# =============================================================================


def _parse_ass_tag_float(val: str) -> Optional[float]:
    m = TAG_NUM_RE.match(val.strip())
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def parse_line_properties(
    text: str,
    style: StyleSpec,
    play_res_x: int = 1920,
    play_res_y: int = 1080,
    margin_l: int = 0,
    margin_r: int = 0,
    margin_v: int = 0,
) -> ParsedProps:
    """Extract effective rendering properties from style + inline ASS override tags."""
    fontname = style.fontname
    fontsize = style.fontsize
    alignment = style.alignment if 1 <= style.alignment <= 9 else 2
    bold = style.bold != 0
    italic = style.italic != 0
    spacing = style.spacing
    scale_x = style.scale_x
    scale_y = style.scale_y
    bord = style.outline
    xbord: Optional[float] = None
    ybord: Optional[float] = None
    shad = style.shadow
    primary_colour = style.primary_colour
    outline_colour = style.outline_colour
    frz = style.angle
    has_pos = False
    pos_x = 0.0
    pos_y = 0.0

    # Inspect override blocks (take initial / dominant overrides)
    for block_match in OVERRIDE_BLOCK_RE.finditer(text):
        block = block_match.group(1)
        # \pos(x,y)
        m_pos = re.search(r"\\pos\(\s*([+-]?\d*\.?\d+)\s*,\s*([+-]?\d*\.?\d+)\s*\)", block)
        if m_pos and not has_pos:
            pos_x = float(m_pos.group(1))
            pos_y = float(m_pos.group(2))
            has_pos = True

        # \an<1-9>
        m_an = re.search(r"\\an([1-9])", block)
        if m_an:
            alignment = int(m_an.group(1))

        # \fn<name>
        m_fn = re.search(r"\\fn([^\\}]+)", block)
        if m_fn:
            fn_val = m_fn.group(1).strip()
            if fn_val:
                fontname = fn_val

        # \fs<num> (avoid matching \fsp, \fscx, \fscy)
        m_fs = re.search(r"\\fs(\d+\.?\d*|\.\d+)(?![a-zA-Z])", block)
        if m_fs:
            v = float(m_fs.group(1))
            if v > 0:
                fontsize = v

        # \fsp<num>
        m_fsp = re.search(r"\\fsp([+-]?\d*\.?\d+)", block)
        if m_fsp:
            spacing = float(m_fsp.group(1))

        # \fscx / \fscy
        m_fx = re.search(r"\\fscx([+-]?\d*\.?\d+)", block)
        if m_fx:
            v = float(m_fx.group(1))
            if v > 0:
                scale_x = v
        m_fy = re.search(r"\\fscy([+-]?\d*\.?\d+)", block)
        if m_fy:
            v = float(m_fy.group(1))
            if v > 0:
                scale_y = v

        # \b<0|1|weight>
        m_b = re.search(r"\\b(\d+)", block)
        if m_b:
            bw = int(m_b.group(1))
            bold = bw == 1 or bw >= 600

        # \i<0|1>
        m_i = re.search(r"\\i([01])", block)
        if m_i:
            italic = m_i.group(1) == "1"

        # \bord / \xbord / \ybord / \shad
        m_bord = re.search(r"\\bord([+-]?\d*\.?\d+)", block)
        if m_bord:
            bord = max(0.0, float(m_bord.group(1)))
        m_xb = re.search(r"\\xbord([+-]?\d*\.?\d+)", block)
        if m_xb:
            xbord = max(0.0, float(m_xb.group(1)))
        m_yb = re.search(r"\\ybord([+-]?\d*\.?\d+)", block)
        if m_yb:
            ybord = max(0.0, float(m_yb.group(1)))
        m_shad = re.search(r"\\shad([+-]?\d*\.?\d+)", block)
        if m_shad:
            shad = max(0.0, float(m_shad.group(1)))

        # \c / \1c / \3c
        m_c = re.search(r"\\(?:1c|c)(&H[0-9A-Fa-f]+&?)", block)
        if m_c:
            primary_colour = m_c.group(1)
        m_3c = re.search(r"\\3c(&H[0-9A-Fa-f]+&?)", block)
        if m_3c:
            outline_colour = m_3c.group(1)

        # \frz / \fr
        m_frz = re.search(r"\\frz?([+-]?\d*\.?\d+)", block)
        if m_frz:
            frz = float(m_frz.group(1))

    # Strip override blocks to get plain text and split \N / \n
    stripped = OVERRIDE_BLOCK_RE.sub("", text)
    raw_lines = re.split(r"\\[Nn]", stripped)
    # Replace hard space \h with regular space
    raw_lines = [ln.replace(r"\h", " ") for ln in raw_lines]
    plain_text = "\n".join(raw_lines)

    # Default position when \pos is omitted: derive from PlayRes + margins + \an
    if not has_pos:
        eff_ml = margin_l if margin_l > 0 else style.margin_l
        eff_mr = margin_r if margin_r > 0 else style.margin_r
        eff_mv = margin_v if margin_v > 0 else style.margin_v
        col = (alignment - 1) % 3  # 0=left, 1=center, 2=right
        row = (alignment - 1) // 3  # 0=bottom, 1=middle, 2=top
        if col == 0:
            pos_x = float(eff_ml)
        elif col == 1:
            pos_x = (eff_ml + (play_res_x - eff_mr)) / 2.0
        else:
            pos_x = float(play_res_x - eff_mr)

        if row == 0:  # bottom (\an1,2,3)
            pos_y = float(play_res_y - eff_mv)
        elif row == 1:  # middle (\an4,5,6)
            pos_y = play_res_y / 2.0
        else:  # top (\an7,8,9)
            pos_y = float(eff_mv)

    return ParsedProps(
        fontname=fontname,
        fontsize=fontsize,
        pos_x=pos_x,
        pos_y=pos_y,
        has_pos=has_pos,
        alignment=alignment,
        bold=bold,
        italic=italic,
        spacing=spacing,
        scale_x=scale_x,
        scale_y=scale_y,
        bord=bord,
        xbord=xbord,
        ybord=ybord,
        shad=shad,
        primary_colour=primary_colour,
        outline_colour=outline_colour,
        frz=frz,
        raw_lines=raw_lines,
        plain_text=plain_text,
    )


def inject_clip_tag(text: str, clip_tag: str) -> str:
    """Safely inject/replace a \\clip(...) tag inside the leading override block."""
    # Remove any existing clip/iclip in the leading block (if present)
    if text.startswith("{"):
        end_idx = text.find("}")
        if end_idx != -1:
            inner = CLIP_TAG_RE.sub("", text[1:end_idx])
            return "{" + inner + clip_tag + "}" + text[end_idx + 1 :]
    return "{" + clip_tag + "}" + text


def strip_clip_tags(text: str) -> str:
    """Remove any existing \\clip / \\iclip tags from the leading override block."""
    if text.startswith("{"):
        end_idx = text.find("}")
        if end_idx != -1:
            inner = CLIP_TAG_RE.sub("", text[1:end_idx])
            if inner:
                return "{" + inner + "}" + text[end_idx + 1 :]
            return text[end_idx + 1 :]
    return text


def parse_ass_file(path: str | Path) -> Tuple[List[str], Dict[str, Any], Dict[str, StyleSpec], List[AssEvent]]:
    """Parse an ASS file into (raw_header_lines, script_info, styles_dict, events_list)."""
    content = Path(path).read_text(encoding="utf-8-sig")
    lines = content.splitlines()
    section = ""
    script_info: Dict[str, Any] = {"PlayResX": 1920, "PlayResY": 1080}
    styles: Dict[str, StyleSpec] = {}
    events: List[AssEvent] = []
    style_fields: List[str] = []
    event_fields: List[str] = []
    header_lines: List[str] = []

    for raw in lines:
        s = raw.strip()
        if s.startswith("[") and s.endswith("]"):
            section = s[1:-1].strip().lower()
            if section != "events":
                header_lines.append(raw)
            continue

        if section == "script info":
            header_lines.append(raw)
            if ":" in raw and not s.startswith(";"):
                k, v = raw.split(":", 1)
                k = k.strip()
                v = v.strip()
                if k in ("PlayResX", "PlayResY"):
                    try:
                        script_info[k] = int(float(v))
                    except ValueError:
                        pass
                else:
                    script_info[k] = v
        elif section == "v4+ styles":
            header_lines.append(raw)
            if s.lower().startswith("format:"):
                style_fields = [f.strip().lower() for f in raw.split(":", 1)[1].split(",")]
            elif s.lower().startswith("style:"):
                vals = [v.strip() for v in raw.split(":", 1)[1].split(",")]
                if style_fields and len(vals) >= len(style_fields):
                    row = dict(zip(style_fields, vals))
                    spec = StyleSpec(
                        name=row.get("name", "Default"),
                        fontname=row.get("fontname", "DejaVu Sans"),
                        fontsize=float(row.get("fontsize", 72)),
                        primary_colour=row.get("primarycolour", "&H00FFFFFF"),
                        secondary_colour=row.get("secondarycolour", "&H000000FF"),
                        outline_colour=row.get("outlinecolour", "&H00000000"),
                        back_colour=row.get("backcolour", "&H00000000"),
                        bold=int(row.get("bold", 0)),
                        italic=int(row.get("italic", 0)),
                        underline=int(row.get("underline", 0)),
                        strikeout=int(row.get("strikeout", 0)),
                        scale_x=float(row.get("scalex", 100)),
                        scale_y=float(row.get("scaley", 100)),
                        spacing=float(row.get("spacing", 0)),
                        angle=float(row.get("angle", 0)),
                        border_style=int(row.get("borderstyle", 1)),
                        outline=float(row.get("outline", 2)),
                        shadow=float(row.get("shadow", 1)),
                        alignment=int(row.get("alignment", 2)),
                        margin_l=int(row.get("marginl", 10)),
                        margin_r=int(row.get("marginr", 10)),
                        margin_v=int(row.get("marginv", 10)),
                        encoding=int(row.get("encoding", 1)),
                    )
                    styles[spec.name] = spec
        elif section == "events":
            if s.lower().startswith("format:"):
                event_fields = [f.strip().lower() for f in raw.split(":", 1)[1].split(",")]
            elif s.lower().startswith("dialogue:") or s.lower().startswith("comment:"):
                etype, rest = raw.split(":", 1)
                parts = rest.strip().split(",", 9)
                if len(parts) < 10:
                    continue
                events.append(
                    AssEvent(
                        event_type=etype.strip().capitalize(),
                        layer=int(parts[0].strip()),
                        start_ms=ass_time_to_ms(parts[1].strip()),
                        end_ms=ass_time_to_ms(parts[2].strip()),
                        style=parts[3].strip(),
                        name=parts[4].strip(),
                        margin_l=int(parts[5].strip() or 0),
                        margin_r=int(parts[6].strip() or 0),
                        margin_v=int(parts[7].strip() or 0),
                        effect=parts[8].strip(),
                        text=parts[9],
                    )
                )
        else:
            header_lines.append(raw)

    if "Default" not in styles:
        styles["Default"] = StyleSpec()
    return header_lines, script_info, styles, events


def build_default_ass_document(
    play_res_x: int,
    play_res_y: int,
    styles: Sequence[StyleSpec],
    events: Sequence[AssEvent],
) -> str:
    lines = [
        "[Script Info]",
        "; Script generated by aegisub-inkflow",
        "ScriptType: v4.00+",
        f"PlayResX: {play_res_x}",
        f"PlayResY: {play_res_y}",
        "ScaledBorderAndShadow: yes",
        "WrapStyle: 0",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
    ]
    for st in styles:
        lines.append(st.to_ass_line())
    lines.extend(
        [
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
    )
    for ev in events:
        lines.append(ev.to_ass_line())
    return "\n".join(lines) + "\n"


# =============================================================================
# Cross-Platform Font Lookup & libass Metric Calibration
# =============================================================================


def _normalize_family(name: str) -> str:
    return re.sub(r"[\s_\-]+", "", name.strip().lower())


def _read_font_metrics_and_names(
    path: str, index: int = 0
) -> Tuple[str, List[str], int, int, int, bool, bool]:
    """
    Return (primary_family, all_names, upem, win_ascent, win_descent, bold, italic).
    Collects all decoded TrueType/OpenType name table entries for Name IDs 1, 4, 6, 16
    (plus 16+17 and 1+2 combinations) across all platforms/languages so localized or
    typographic font names match reliably.
    """
    stem = Path(path).stem
    if not HAS_FONTTOOLS:
        return (stem, [stem], 1000, 800, 200, False, False)

    try:
        if path.lower().endswith(".ttc"):
            tt = TTFont(path, fontNumber=index, lazy=True)
        else:
            tt = TTFont(path, lazy=True)
        with tt:
            upem = int(tt["head"].unitsPerEm) if "head" in tt else 1000
            win_asc = 0
            win_desc = 0
            bold = False
            italic = False
            if "OS/2" in tt:
                os2 = tt["OS/2"]
                win_asc = int(getattr(os2, "usWinAscent", 0) or 0)
                win_desc = int(getattr(os2, "usWinDescent", 0) or 0)
                fs_sel = int(getattr(os2, "fsSelection", 0) or 0)
                bold = bool(fs_sel & 0x20)
                italic = bool(fs_sel & 0x01)
            if "head" in tt:
                mac_style = int(getattr(tt["head"], "macStyle", 0) or 0)
                bold = bold or bool(mac_style & 0x01)
                italic = italic or bool(mac_style & 0x02)
            if (win_asc + win_desc) <= 0 and "hhea" in tt:
                hhea = tt["hhea"]
                win_asc = max(0, int(getattr(hhea, "ascender", 0) or 0))
                win_desc = max(0, -int(getattr(hhea, "descender", 0) or 0))
            if (win_asc + win_desc) <= 0:
                win_asc = int(upem * 0.8)
                win_desc = int(upem * 0.2)

            family = stem
            all_names: List[str] = []
            seen_norm: set[str] = set()

            def _add_name(val: Any) -> None:
                if not val:
                    return
                s = str(val).strip()
                if not s:
                    return
                n = _normalize_family(s)
                if n and n not in seen_norm:
                    seen_norm.add(n)
                    all_names.append(s)

            if "name" in tt:
                name_tbl = tt["name"]
                for nid in (16, 1, 4):
                    rec = name_tbl.getDebugName(nid)
                    if rec:
                        family = str(rec).strip()
                        break

                by_lang: Dict[Tuple[int, int, int], Dict[int, str]] = {}
                for rec in name_tbl.names:
                    if rec.nameID not in (1, 2, 4, 6, 16, 17):
                        continue
                    try:
                        decoded = rec.toUnicode().strip()
                    except Exception:
                        continue
                    if not decoded:
                        continue
                    if rec.nameID in (1, 4, 6, 16):
                        _add_name(decoded)
                    lang_key = (rec.platformID, rec.platEncID, rec.langID)
                    by_lang.setdefault(lang_key, {})[rec.nameID] = decoded

                for grp in by_lang.values():
                    if 16 in grp and 17 in grp:
                        _add_name(f"{grp[16]} {grp[17]}")
                    if 1 in grp and 2 in grp:
                        _add_name(f"{grp[1]} {grp[2]}")

            _add_name(stem)
            return (family, all_names, upem, win_asc, win_desc, bold, italic)
    except Exception:
        return (stem, [stem], 1000, 800, 200, False, False)


def _read_font_metrics(path: str, index: int = 0) -> Tuple[str, int, int, int, bool, bool]:
    """Return (family, upem, win_ascent, win_descent, bold, italic)."""
    family, _names, upem, win_asc, win_desc, bold, italic = _read_font_metrics_and_names(path, index)
    return (family, upem, win_asc, win_desc, bold, italic)


def _score_font_candidate(
    target_norm: str,
    candidate_names: Sequence[str],
    cand_bold: bool,
    cand_italic: bool,
    want_bold: bool,
    want_italic: bool,
    cand_weight: Optional[int] = None,
) -> int:
    """
    Score a candidate font against a normalized target name + bold/italic intent.
    Returns >= 100 for exact matches, 35..55 for substring matches, or -100 if unrelated.
    """
    if not target_norm:
        return -100

    best_base = -100
    exact_match = False
    for raw_name in candidate_names:
        cn = _normalize_family(raw_name)
        if not cn:
            continue
        if cn == target_norm:
            best_base = 100
            exact_match = True
            break
        if target_norm in cn:
            score = 55 - abs(len(cn) - len(target_norm))
            if score > best_base:
                best_base = score
        elif cn in target_norm:
            score = 35 - abs(len(cn) - len(target_norm))
            if score > best_base:
                best_base = score

    if best_base < 0:
        return -100

    bonus = 0
    if cand_bold == want_bold:
        bonus += 12
    if cand_italic == want_italic:
        bonus += 12
    if not want_bold and cand_weight is not None and 350 <= cand_weight <= 450:
        bonus += 4
    if exact_match and cand_bold == want_bold and cand_italic == want_italic:
        bonus += 6
    return best_base + bonus


def _iter_font_dirs() -> List[Path]:
    dirs: List[Path] = []
    system = platform.system()
    if system == "Windows":
        windir = os.environ.get("WINDIR", r"C:\Windows")
        dirs.append(Path(windir) / "Fonts")
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            dirs.append(Path(local_app) / "Microsoft" / "Windows" / "Fonts")
    elif system == "Darwin":
        dirs.extend(
            [
                Path("/System/Library/Fonts"),
                Path("/Library/Fonts"),
                Path.home() / "Library" / "Fonts",
            ]
        )
    else:
        dirs.extend(
            [
                Path("/usr/share/fonts"),
                Path("/usr/local/share/fonts"),
                Path.home() / ".local" / "share" / "fonts",
                Path.home() / ".fonts",
            ]
        )
    return [d for d in dirs if d.exists()]


def _build_system_font_index() -> List[Tuple[str, int, Tuple[str, ...], str, bool, bool]]:
    """Index (path, index, all_names_tuple, family_raw, bold, italic) across OS font dirs."""
    global _SYSTEM_FONT_INDEX
    if _SYSTEM_FONT_INDEX is not None:
        return _SYSTEM_FONT_INDEX

    entries: List[Tuple[str, int, Tuple[str, ...], str, bool, bool]] = []
    exts = {".ttf", ".otf", ".ttc"}
    seen_paths = set()

    for root in _iter_font_dirs():
        for dirpath, _dirnames, filenames in os.walk(root):
            for fname in filenames:
                ext = os.path.splitext(fname)[1].lower()
                if ext not in exts:
                    continue
                fpath = os.path.join(dirpath, fname)
                if fpath in seen_paths:
                    continue
                seen_paths.add(fpath)
                if ext == ".ttc" and HAS_FONTTOOLS:
                    try:
                        ttc = TTCollection(fpath, lazy=True)
                        count = len(ttc.fonts)
                    except Exception:
                        count = 1
                    for idx in range(count):
                        fam, all_names, _u, _a, _d, b, it = _read_font_metrics_and_names(fpath, idx)
                        entries.append((fpath, idx, tuple(all_names), fam, b, it))
                else:
                    fam, all_names, _u, _a, _d, b, it = _read_font_metrics_and_names(fpath, 0)
                    entries.append((fpath, 0, tuple(all_names), fam, b, it))

    _SYSTEM_FONT_INDEX = entries
    return entries


def _try_fc_match(font_name: str, bold: bool = False, italic: bool = False) -> Optional[ResolvedFont]:
    fc_match = shutil.which("fc-match")
    if not fc_match:
        return None
    parts = [font_name]
    if bold:
        parts.append("bold")
    if italic:
        parts.append("italic")
    pattern = ":".join(parts)
    try:
        proc = subprocess.run(
            [fc_match, "-f", "%{file}|%{index}|%{family}\n", pattern],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return None
        line = proc.stdout.strip().splitlines()[0]
        file_path, idx_str, fam = line.split("|", 2)
        if not file_path or not os.path.exists(file_path):
            return None
        # Ensure we didn't get a completely unrelated fallback when searching for a named font
        target_norm = _normalize_family(font_name)
        cand_norms = [_normalize_family(f) for f in fam.split(",")]
        if target_norm and not any(target_norm == cn or target_norm in cn or cn in target_norm for cn in cand_norms):
            return None
        idx = int(idx_str) if idx_str.isdigit() else 0
        fam_real, upem, win_asc, win_desc, b, it = _read_font_metrics(file_path, idx)
        return ResolvedFont(
            path=file_path,
            index=idx,
            family=fam_real,
            upem=upem,
            win_ascent=win_asc,
            win_descent=win_desc,
            bold=b,
            italic=it,
        )
    except Exception:
        return None


def _windows_dwrite_collect_local_files() -> List[Tuple[str, int]]:
    """
    Enumerate (file_path, face_index) for all local font files visible to DirectWrite
    using pure ctypes COM calls (no comtypes dependency).
    """
    global _WINDOWS_DWRITE_FILES_CACHE
    if _WINDOWS_DWRITE_FILES_CACHE is not None:
        return _WINDOWS_DWRITE_FILES_CACHE

    files_out: List[Tuple[str, int]] = []
    if platform.system() != "Windows":
        _WINDOWS_DWRITE_FILES_CACHE = files_out
        return files_out

    try:
        import ctypes
        from ctypes import POINTER, byref, c_byte, c_uint32, c_void_p, cast, create_unicode_buffer, wintypes

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_uint32),
                ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16),
                ("Data4", c_byte * 8),
            ]

        def _make_guid(s: str) -> GUID:
            import uuid

            u = uuid.UUID(s)
            b = u.bytes_le
            return GUID.from_buffer_copy(b)

        def _com_call(obj_ptr: c_void_p, vtbl_index: int, restype: Any, argtypes: List[Any], *args: Any) -> Any:
            vtbl = cast(obj_ptr, POINTER(POINTER(c_void_p))).contents
            fn_type = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)
            fn = fn_type(vtbl[vtbl_index])
            return fn(obj_ptr, *args)

        def _release(obj_ptr: Optional[c_void_p]) -> None:
            if obj_ptr and obj_ptr.value:
                try:
                    _com_call(obj_ptr, 2, c_uint32, [])
                except Exception:
                    pass

        dwrite = ctypes.windll.dwrite
        dwrite.DWriteCreateFactory.argtypes = [c_uint32, POINTER(GUID), POINTER(c_void_p)]
        dwrite.DWriteCreateFactory.restype = ctypes.c_long

        iid_factory = _make_guid("b859ee5a-d838-4b5b-a2e8-1adc7d93db48")
        iid_local_loader = _make_guid("b2d9f3ec-c9fe-4a11-a2ec-d86208f7c0a2")

        factory = c_void_p()
        # DWRITE_FACTORY_TYPE_ISOLATED = 1 (sees newly added fonts immediately)
        hr = dwrite.DWriteCreateFactory(1, byref(iid_factory), byref(factory))
        if hr != 0 or not factory.value:
            _WINDOWS_DWRITE_FILES_CACHE = files_out
            return files_out

        seen: set[Tuple[str, int]] = set()
        collection = c_void_p()
        try:
            # IDWriteFactory::GetSystemFontCollection (slot 3), checkForUpdates = True
            hr = _com_call(factory, 3, ctypes.c_long, [POINTER(c_void_p), wintypes.BOOL], byref(collection), True)
            if hr != 0 or not collection.value:
                return files_out

            # IDWriteFontCollection::GetFontFamilyCount (slot 3)
            fam_count = _com_call(collection, 3, c_uint32, [])
            for fi in range(fam_count):
                family = c_void_p()
                # IDWriteFontCollection::GetFontFamily (slot 4)
                if _com_call(collection, 4, ctypes.c_long, [c_uint32, POINTER(c_void_p)], fi, byref(family)) != 0:
                    continue
                try:
                    # IDWriteFontList::GetFontCount (slot 4)
                    font_count = _com_call(family, 4, c_uint32, [])
                    for j in range(font_count):
                        font = c_void_p()
                        # IDWriteFontList::GetFont (slot 5)
                        if _com_call(family, 5, ctypes.c_long, [c_uint32, POINTER(c_void_p)], j, byref(font)) != 0:
                            continue
                        try:
                            face = c_void_p()
                            # IDWriteFont::CreateFontFace (slot 13)
                            if _com_call(font, 13, ctypes.c_long, [POINTER(c_void_p)], byref(face)) != 0:
                                continue
                            try:
                                # IDWriteFontFace::GetIndex (slot 5)
                                face_idx = int(_com_call(face, 5, c_uint32, []))
                                # IDWriteFontFace::GetFiles (slot 4)
                                num_files = c_uint32(0)
                                _com_call(face, 4, ctypes.c_long, [POINTER(c_uint32), POINTER(c_void_p)], byref(num_files), None)
                                if num_files.value < 1:
                                    continue
                                file_arr = (c_void_p * num_files.value)()
                                if _com_call(face, 4, ctypes.c_long, [POINTER(c_uint32), POINTER(c_void_p)], byref(num_files), file_arr) != 0:
                                    continue
                                for k in range(num_files.value):
                                    ff = c_void_p(file_arr[k])
                                    try:
                                        loader = c_void_p()
                                        # IDWriteFontFile::GetLoader (slot 4)
                                        if _com_call(ff, 4, ctypes.c_long, [POINTER(c_void_p)], byref(loader)) != 0:
                                            continue
                                        try:
                                            local_loader = c_void_p()
                                            # IUnknown::QueryInterface (slot 0)
                                            if _com_call(loader, 0, ctypes.c_long, [POINTER(GUID), POINTER(c_void_p)], byref(iid_local_loader), byref(local_loader)) != 0:
                                                continue
                                            try:
                                                ref_key = c_void_p()
                                                ref_key_size = c_uint32(0)
                                                # IDWriteFontFile::GetReferenceKey (slot 3)
                                                if _com_call(ff, 3, ctypes.c_long, [POINTER(c_void_p), POINTER(c_uint32)], byref(ref_key), byref(ref_key_size)) != 0:
                                                    continue
                                                path_len = c_uint32(0)
                                                # IDWriteLocalFontFileLoader::GetFilePathLengthFromKey (slot 4)
                                                if _com_call(local_loader, 4, ctypes.c_long, [c_void_p, c_uint32, POINTER(c_uint32)], ref_key, ref_key_size, byref(path_len)) != 0:
                                                    continue
                                                buf = create_unicode_buffer(path_len.value + 1)
                                                # IDWriteLocalFontFileLoader::GetFilePathFromKey (slot 5)
                                                if _com_call(local_loader, 5, ctypes.c_long, [c_void_p, c_uint32, wintypes.LPWSTR, c_uint32], ref_key, ref_key_size, buf, path_len.value + 1) == 0:
                                                    fp = buf.value
                                                    key_pair = (fp, face_idx)
                                                    if fp and key_pair not in seen and os.path.isfile(fp):
                                                        seen.add(key_pair)
                                                        files_out.append(key_pair)
                                            finally:
                                                _release(local_loader)
                                        finally:
                                            _release(loader)
                                    finally:
                                        _release(ff)
                            finally:
                                _release(face)
                        finally:
                            _release(font)
                finally:
                    _release(family)
        finally:
            _release(collection)
            _release(factory)
    except Exception:
        pass

    _WINDOWS_DWRITE_FILES_CACHE = files_out
    return files_out


def _try_windows_directwrite_font(font_name: str, bold: bool = False, italic: bool = False) -> Optional[ResolvedFont]:
    if platform.system() != "Windows":
        return None
    target_norm = _normalize_family(font_name)
    if not target_norm:
        return None

    best_score = -1
    best_match: Optional[Tuple[str, int, str, int, int, int, bool, bool]] = None
    for fpath, idx in _windows_dwrite_collect_local_files():
        fam, all_names, upem, asc, desc, b, it = _read_font_metrics_and_names(fpath, idx)
        score = _score_font_candidate(target_norm, all_names, b, it, bold, italic)
        if score >= 45 and score > best_score:
            best_score = score
            best_match = (fpath, idx, fam, upem, asc, desc, b, it)

    if best_match is not None:
        fpath, idx, fam, upem, asc, desc, b, it = best_match
        return ResolvedFont(fpath, idx, fam, upem, asc, desc, b, it)
    return None


def _try_windows_gdi_session_font(font_name: str, bold: bool = False, italic: bool = False) -> Optional[ResolvedFont]:
    """
    Resolve ANY font currently loaded in the Windows GDI session — including fonts
    temporarily activated by NexusFont / FontBase / MainType via AddFontResourceW()
    that are NOT in C:\\Windows\\Fonts or the Registry.

    Extracts the standalone SFNT bytes via GetFontData(hdc, 0, 0, ...) into a
    content-hashed cache file so Pillow & fontTools can load it directly.
    """
    if platform.system() != "Windows":
        return None
    target_norm = _normalize_family(font_name)
    if not target_norm:
        return None

    global _WINDOWS_GDI_ENUM_CACHE
    try:
        import ctypes
        from ctypes import POINTER, byref, c_int, c_long, c_ubyte, c_uint32, c_void_p, wintypes
        import hashlib

        LF_FACESIZE = 32
        LF_FULLFACESIZE = 64
        DEFAULT_CHARSET = 1
        GDI_ERROR = 0xFFFFFFFF

        class LOGFONTW(ctypes.Structure):
            _fields_ = [
                ("lfHeight", c_long),
                ("lfWidth", c_long),
                ("lfEscapement", c_long),
                ("lfOrientation", c_long),
                ("lfWeight", c_long),
                ("lfItalic", c_ubyte),
                ("lfUnderline", c_ubyte),
                ("lfStrikeOut", c_ubyte),
                ("lfCharSet", c_ubyte),
                ("lfOutPrecision", c_ubyte),
                ("lfClipPrecision", c_ubyte),
                ("lfQuality", c_ubyte),
                ("lfPitchAndFamily", c_ubyte),
                ("lfFaceName", wintypes.WCHAR * LF_FACESIZE),
            ]

        class ENUMLOGFONTEXW(ctypes.Structure):
            _fields_ = [
                ("elfLogFont", LOGFONTW),
                ("elfFullName", wintypes.WCHAR * LF_FULLFACESIZE),
                ("elfStyle", wintypes.WCHAR * LF_FACESIZE),
                ("elfScript", wintypes.WCHAR * LF_FACESIZE),
            ]

        gdi32 = ctypes.windll.gdi32
        gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        gdi32.CreateCompatibleDC.restype = wintypes.HDC
        gdi32.DeleteDC.argtypes = [wintypes.HDC]
        gdi32.DeleteDC.restype = wintypes.BOOL
        gdi32.CreateFontIndirectW.argtypes = [POINTER(LOGFONTW)]
        gdi32.CreateFontIndirectW.restype = wintypes.HFONT
        gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        gdi32.SelectObject.restype = wintypes.HGDIOBJ
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteObject.restype = wintypes.BOOL
        gdi32.GetTextFaceW.argtypes = [wintypes.HDC, c_int, wintypes.LPWSTR]
        gdi32.GetTextFaceW.restype = c_int
        gdi32.GetFontData.argtypes = [wintypes.HDC, c_uint32, c_uint32, c_void_p, c_uint32]
        gdi32.GetFontData.restype = c_uint32

        ENUM_PROC = ctypes.WINFUNCTYPE(c_int, POINTER(ENUMLOGFONTEXW), c_void_p, c_uint32, c_void_p)
        gdi32.EnumFontFamiliesExW.argtypes = [wintypes.HDC, POINTER(LOGFONTW), ENUM_PROC, c_void_p, c_uint32]
        gdi32.EnumFontFamiliesExW.restype = c_int

        hdc = gdi32.CreateCompatibleDC(None)
        if not hdc:
            return None
        try:
            if _WINDOWS_GDI_ENUM_CACHE is None:
                collected: List[Tuple[LOGFONTW, str, str, str]] = []

                def _cb(lpelfe: Any, _lpntme: Any, _font_type: int, _lparam: Any) -> int:
                    elf = lpelfe.contents
                    lf_copy = LOGFONTW()
                    ctypes.memmove(byref(lf_copy), byref(elf.elfLogFont), ctypes.sizeof(LOGFONTW))
                    collected.append((lf_copy, elf.elfFullName, elf.elfLogFont.lfFaceName, elf.elfStyle))
                    return 1

                cb_obj = ENUM_PROC(_cb)
                lf_query = LOGFONTW()
                lf_query.lfCharSet = DEFAULT_CHARSET
                lf_query.lfFaceName = ""
                gdi32.EnumFontFamiliesExW(hdc, byref(lf_query), cb_obj, None, 0)
                _WINDOWS_GDI_ENUM_CACHE = collected

            best_score = -1
            best_item: Optional[Tuple[LOGFONTW, str, str, str]] = None
            for item in _WINDOWS_GDI_ENUM_CACHE:
                lf_entry, full_name, face_name, style_name = item
                cand_bold = int(lf_entry.lfWeight) >= 600
                cand_italic = bool(lf_entry.lfItalic)
                cand_names = [full_name, face_name, f"{face_name} {style_name}".strip()]
                score = _score_font_candidate(
                    target_norm,
                    cand_names,
                    cand_bold,
                    cand_italic,
                    bold,
                    italic,
                    cand_weight=int(lf_entry.lfWeight),
                )
                if score >= 45 and score > best_score:
                    best_score = score
                    best_item = item

            if best_item is None:
                return None

            sel_lf = LOGFONTW()
            ctypes.memmove(byref(sel_lf), byref(best_item[0]), ctypes.sizeof(LOGFONTW))
            sel_lf.lfHeight = 0
            sel_lf.lfWidth = 0
            hfont = gdi32.CreateFontIndirectW(byref(sel_lf))
            if not hfont:
                return None
            old_obj = gdi32.SelectObject(hdc, hfont)
            try:
                face_buf = ctypes.create_unicode_buffer(128)
                gdi32.GetTextFaceW(hdc, 128, face_buf)
                # dwTable = 0 retrieves the entire SFNT font file bytes
                size = int(gdi32.GetFontData(hdc, 0, 0, None, 0))
                if size == 0 or size == GDI_ERROR:
                    return None
                raw_buf = (c_ubyte * size)()
                got = int(gdi32.GetFontData(hdc, 0, 0, raw_buf, size))
                if got != size:
                    return None
                font_bytes = bytes(raw_buf)
            finally:
                gdi32.SelectObject(hdc, old_obj)
                gdi32.DeleteObject(hfont)

            ext = ".otf" if font_bytes[:4] == b"OTTO" else ".ttf"
            digest = hashlib.sha256(font_bytes).hexdigest()[:16]
            cache_dir = Path(tempfile.gettempdir()) / "inkflow_gdi_fonts"
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache_path = cache_dir / f"{digest}{ext}"
            if not (cache_path.is_file() and cache_path.stat().st_size == len(font_bytes)):
                tmp_path = cache_dir / f"{digest}.{os.getpid()}.tmp"
                tmp_path.write_bytes(font_bytes)
                os.replace(tmp_path, cache_path)

            fam_real, upem, win_asc, win_desc, b, it = _read_font_metrics(str(cache_path), 0)
            return ResolvedFont(
                path=str(cache_path),
                index=0,
                family=fam_real,
                upem=upem,
                win_ascent=win_asc,
                win_descent=win_desc,
                bold=b,
                italic=it,
            )
        finally:
            gdi32.DeleteDC(hdc)
    except Exception:
        return None


def _try_windows_registry(font_name: str, bold: bool = False, italic: bool = False) -> Optional[ResolvedFont]:
    if platform.system() != "Windows":
        return None
    try:
        import winreg  # type: ignore
    except ImportError:
        return None
    target_norm = _normalize_family(font_name)
    windir_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    best: Optional[Tuple[int, str]] = None
    reg_paths = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"),
    ]
    for hive, subkey in reg_paths:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                count = winreg.QueryInfoKey(key)[1]
                for i in range(count):
                    vname, vdata, _vtype = winreg.EnumValue(key, i)
                    clean = re.sub(r"\s*\((TrueType|OpenType)\)\s*$", "", str(vname), flags=re.I)
                    cn = _normalize_family(clean)
                    if target_norm in cn:
                        fp = Path(str(vdata))
                        if not fp.is_absolute():
                            fp = windir_fonts / fp
                        if fp.exists():
                            score = 0
                            if "bold" in cn and bold:
                                score += 2
                            elif "bold" in cn and not bold:
                                score -= 1
                            if "italic" in cn and italic:
                                score += 2
                            elif "italic" in cn and not italic:
                                score -= 1
                            if cn == target_norm:
                                score += 4
                            if best is None or score > best[0]:
                                best = (score, str(fp))
        except OSError:
            continue
    if best:
        fam_real, upem, win_asc, win_desc, b, it = _read_font_metrics(best[1], 0)
        return ResolvedFont(
            path=best[1],
            index=0,
            family=fam_real,
            upem=upem,
            win_ascent=win_asc,
            win_descent=win_desc,
            bold=b,
            italic=it,
        )
    return None


def resolve_font(font_name: str, bold: bool = False, italic: bool = False) -> ResolvedFont:
    """Resolve font name to a system or live-session font file (supports NexusFont/AddFontResourceW)."""
    # Allow direct file path
    if font_name and os.path.isfile(font_name):
        fam, upem, asc, desc, b, it = _read_font_metrics(font_name, 0)
        return ResolvedFont(font_name, 0, fam, upem, asc, desc, b, it)

    key = (_normalize_family(font_name), bool(bold), bool(italic))
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]

    # 1. fontconfig (Linux/macOS)
    rf = _try_fc_match(font_name, bold, italic)
    if rf is not None:
        _FONT_CACHE[key] = rf
        return rf

    # 2. Windows live DirectWrite collection (fast direct disk path)
    rf = _try_windows_directwrite_font(font_name, bold, italic)
    if rf is not None:
        _FONT_CACHE[key] = rf
        return rf

    # 3. Windows live GDI session (catches NexusFont / AddFontResourceW fonts even if not in Registry)
    rf = _try_windows_gdi_session_font(font_name, bold, italic)
    if rf is not None:
        _FONT_CACHE[key] = rf
        return rf

    # 4. Windows Registry
    rf = _try_windows_registry(font_name, bold, italic)
    if rf is not None:
        _FONT_CACHE[key] = rf
        return rf

    # 5. Scan system font directories via fontTools using all name table variants
    target_norm = _normalize_family(font_name)
    best_score = -1
    best_entry: Optional[Tuple[str, int, Tuple[str, ...], str, bool, bool]] = None
    for entry in _build_system_font_index():
        _fp, _idx, all_names, _fam_raw, b, it = entry
        score = _score_font_candidate(target_norm, all_names, b, it, bold, italic)
        if score >= 35 and score > best_score:
            best_score = score
            best_entry = entry

    if best_entry is not None:
        fpath, idx, _names, fam_raw, b, it = best_entry
        fam_real, upem, asc, desc, b2, it2 = _read_font_metrics(fpath, idx)
        rf = ResolvedFont(fpath, idx, fam_real or fam_raw, upem, asc, desc, b2 or b, it2 or it)
        _FONT_CACHE[key] = rf
        return rf

    # 6. Graceful fallback via fc-match default sans/serif
    for fallback_name in ("DejaVu Sans", "Liberation Sans", "Arial", "Amiri", "FreeSans"):
        if _normalize_family(fallback_name) == target_norm:
            continue
        rf = _try_fc_match(fallback_name, bold, italic)
        if rf is not None:
            _log_warn(f"[inkflow] Warning: Font {font_name!r} not found; falling back to {rf.family!r}.")
            _FONT_CACHE[key] = rf
            return rf

    # Last resort: any indexed font
    index = _build_system_font_index()
    if index:
        fpath, idx, _names, fam_raw, b, it = index[0]
        fam_real, upem, asc, desc, b2, it2 = _read_font_metrics(fpath, idx)
        rf = ResolvedFont(fpath, idx, fam_real or fam_raw, upem, asc, desc, b2 or b, it2 or it)
        _log_warn(f"[inkflow] Warning: Font {font_name!r} not found; falling back to {rf.family!r}.")
        _FONT_CACHE[key] = rf
        return rf

    raise FileNotFoundError(f"Could not locate system font matching {font_name!r}")


# =============================================================================
# High-Resolution Arabic & Latin Text Rendering (Pillow + Raqm / Fallback)
# =============================================================================


def _log_warn(msg: str) -> None:
    """Write warning to stderr if available (safe under Windows --noconsole)."""
    if sys.stderr is not None:
        try:
            sys.stderr.write(msg + "\n")
            sys.stderr.flush()
        except Exception:
            pass


def _shape_text_for_pillow(text: str, direction: str) -> Tuple[str, Dict[str, Any]]:
    """Return (display_text, draw_kwargs) using Raqm if available, else fallback."""
    global _WARNED_NO_RAQM
    has_raqm = bool(pil_features.check("raqm"))
    if has_raqm:
        return text, {"direction": direction}

    if direction == "rtl":
        if HAS_ARABIC_FALLBACK and arabic_reshaper is not None and bidi_get_display is not None:
            if not _WARNED_NO_RAQM:
                _log_warn(
                    "[inkflow] Warning: Pillow libraqm/HarfBuzz is unavailable; "
                    "falling back to arabic-reshaper + python-bidi."
                )
                _WARNED_NO_RAQM = True
            reshaped = arabic_reshaper.reshape(text)
            return bidi_get_display(reshaped), {}
        if not _WARNED_NO_RAQM:
            _log_warn(
                "[inkflow] Warning: libraqm is unavailable and arabic-reshaper/python-bidi "
                "are not installed. Arabic text may not shape cursively."
            )
            _WARNED_NO_RAQM = True
    return text, {}


def _load_pil_font(resolved: ResolvedFont, pixel_size: int) -> ImageFont.FreeTypeFont:
    kwargs: Dict[str, Any] = {"size": max(8, int(pixel_size)), "index": resolved.index}
    if pil_features.check("raqm") and hasattr(ImageFont, "Layout"):
        kwargs["layout_engine"] = ImageFont.Layout.RAQM
    return ImageFont.truetype(resolved.path, **kwargs)


def _rotate_point(x: float, y: float, cx: float, cy: float, angle_deg: float) -> Tuple[float, float]:
    """Rotate point by ASS \\frz (counter-clockwise positive in screen coords)."""
    if abs(angle_deg) < 1e-6:
        return (x, y)
    rad = math.radians(-angle_deg)  # screen Y increases downward
    dx = x - cx
    dy = y - cy
    cos_a = math.cos(rad)
    sin_a = math.sin(rad)
    return (cx + dx * cos_a - dy * sin_a, cy + dx * sin_a + dy * cos_a)


def _render_single_line_mask(
    line_text: str,
    resolved: ResolvedFont,
    em_px: float,
    ss: int,
    direction: str,
    scale_x: float = 100.0,
    scale_y: float = 100.0,
    spacing: float = 0.0,
) -> Tuple[np.ndarray, Image.Image, float, float, float]:
    """
    Render a single text line on a transparent RGBA canvas.
    Returns (alpha_uint8, rgba_image, anchor_x_px, baseline_y_px, advance_width_px).
    """
    display_text, draw_kwargs = _shape_text_for_pillow(line_text, direction)
    pil_font = _load_pil_font(resolved, int(round(em_px * ss)))

    # Measure generous canvas bounds
    dummy = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    d_draw = ImageDraw.Draw(dummy)
    try:
        bbox = d_draw.textbbox((0, 0), display_text, font=pil_font, anchor="ls", **draw_kwargs)
    except Exception:
        draw_kwargs = {}
        bbox = d_draw.textbbox((0, 0), display_text, font=pil_font, anchor="ls")

    try:
        adv_w = float(d_draw.textlength(display_text, font=pil_font, **draw_kwargs))
    except Exception:
        adv_w = float(bbox[2] - bbox[0])

    # Handle explicit \fsp on LTR (on RTL we keep full Raqm shaping intact so ligatures never break)
    use_manual_spacing = abs(spacing) > 1e-4 and direction == "ltr" and len(display_text) > 1
    if use_manual_spacing:
        adv_w += spacing * ss * (len(display_text) - 1)

    pad = max(16, int(round(em_px * ss * 0.45)))
    min_x = min(bbox[0], 0)
    max_x = max(bbox[2], int(math.ceil(adv_w)))
    min_y = min(bbox[1], -int(round(em_px * ss)))
    max_y = max(bbox[3], int(round(em_px * ss * 0.45)))

    w = max(8, (max_x - min_x) + 2 * pad)
    h = max(8, (max_y - min_y) + 2 * pad)
    origin_x = float(pad - min_x)
    baseline_y = float(pad - min_y)

    canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    if use_manual_spacing:
        cx = origin_x
        for ch in display_text:
            draw.text((cx, baseline_y), ch, font=pil_font, fill=(255, 255, 255, 255), anchor="ls")
            try:
                cx += float(draw.textlength(ch, font=pil_font)) + spacing * ss
            except Exception:
                cx += em_px * ss * 0.5 + spacing * ss
    else:
        draw.text((origin_x, baseline_y), display_text, font=pil_font, fill=(255, 255, 255, 255), anchor="ls", **draw_kwargs)

    # Apply \fscx / \fscy scaling if non-100%
    if abs(scale_x - 100.0) > 0.5 or abs(scale_y - 100.0) > 0.5:
        sx = max(0.05, scale_x / 100.0)
        sy = max(0.05, scale_y / 100.0)
        new_w = max(1, int(round(canvas.width * sx)))
        new_h = max(1, int(round(canvas.height * sy)))
        canvas = canvas.resize((new_w, new_h), Image.Resampling.BICUBIC)
        origin_x *= sx
        baseline_y *= sy
        adv_w *= sx

    alpha = np.array(canvas.getchannel("A"), dtype=np.uint8)
    return alpha, canvas, origin_x, baseline_y, adv_w


# =============================================================================
# Connected-Component Classification & Skeleton Extraction
# =============================================================================


def _classify_components(
    alpha_mask: np.ndarray,
    fs_px: float,
) -> Tuple[List[Tuple[int, np.ndarray, Tuple[int, int, int, int], float, Tuple[float, float], bool]], np.ndarray]:
    """
    Separate main cursive bodies from floating dots / diacritics (nuqat, hamza, tashkeel, i/j dots).
    Returns (list of (comp_id, sub_mask_bool, bbox(x,y,w,h), area, (cx,cy), is_floating), labels_int32).
    """
    binary = (alpha_mask > 32).astype(np.uint8)
    num_labels, labels, stats, centroids = cv2.connectedComponentsWithStats(binary, connectivity=8)
    if num_labels <= 1:
        return [], labels

    raw = []
    max_area = 0.0
    for cid in range(1, num_labels):
        x = int(stats[cid, cv2.CC_STAT_LEFT])
        y = int(stats[cid, cv2.CC_STAT_TOP])
        w = int(stats[cid, cv2.CC_STAT_WIDTH])
        h = int(stats[cid, cv2.CC_STAT_HEIGHT])
        area = float(stats[cid, cv2.CC_STAT_AREA])
        if area < 2:
            continue
        cx, cy = float(centroids[cid][0]), float(centroids[cid][1])
        max_area = max(max_area, area)
        raw.append((cid, (x, y, w, h), area, (cx, cy)))

    if not raw:
        return [], labels

    # Core vertical band estimated from the larger components
    large = [r for r in raw if r[2] >= 0.22 * max_area]
    if not large:
        large = [max(raw, key=lambda r: r[2])]
    core_cy = float(np.median([r[3][1] for r in large]))
    core_y_min = min(r[1][1] for r in large)
    core_y_max = max(r[1][1] + r[1][3] for r in large)
    core_h = max(1.0, float(core_y_max - core_y_min))

    dot_area_thresh = max(12.0, 0.048 * fs_px * fs_px)
    small_area_thresh = max(16.0, 0.14 * max_area)
    dot_dim_thresh = max(4.0, 0.36 * fs_px)
    # Tight vertical band around the median stroke center
    offset_thresh = max(3.0, 0.22 * fs_px)

    results = []
    for cid, (x, y, w, h), area, (cx, cy) in raw:
        max_dim = float(max(w, h))
        vert_dist = abs(cy - core_cy)
        is_small = area < max(dot_area_thresh, small_area_thresh)
        is_compact = max_dim < dot_dim_thresh
        is_outside_core = (y + h) <= (core_cy - 0.10 * core_h) or y >= (core_cy + 0.10 * core_h)

        is_floating = False
        if area < 0.85 * max_area and is_small:
            if is_compact and (vert_dist > offset_thresh * 0.7 or is_outside_core):
                is_floating = True
            elif area < dot_area_thresh * 0.65 and is_outside_core:
                is_floating = True
            elif max_dim < 0.24 * fs_px:
                is_floating = True

        sub_mask = labels[y : y + h, x : x + w] == cid
        results.append((cid, sub_mask, (x, y, w, h), area, (cx, cy), is_floating))

    # Safety guard: never classify every component as floating
    if results and all(r[5] for r in results):
        largest_idx = max(range(len(results)), key=lambda i: results[i][3])
        cid, sm, bb, ar, ct, _ = results[largest_idx]
        results[largest_idx] = (cid, sm, bb, ar, ct, False)

    return results, labels


def _build_component_territories(
    labels: np.ndarray,
    comp_ids: Sequence[int],
    pad_px: float,
    canvas_x0_ass: float,
    canvas_y0_ass: float,
    ss: int,
    frz: float = 0.0,
    pos_x: float = 0.0,
    pos_y: float = 0.0,
) -> Dict[int, Any]:
    """
    Build an exclusive Voronoi territory polygon (in ASS screen coords) for each
    connected component using Euclidean distance transform so wide reveal capsules
    never bleed into neighbouring syllables or unrevealed floating dots.
    """
    if not comp_ids or labels.size == 0:
        return {}
    has_fg = bool(np.any(labels > 0))
    if not has_fg:
        return {}

    dist, (iy, ix) = distance_transform_edt(labels == 0, return_indices=True)
    nearest = labels[iy, ix]
    pad_px = max(1.0, float(pad_px))
    do_rot = abs(frz) > 1e-4

    def _pts_to_ass(contour: np.ndarray) -> List[Tuple[float, float]]:
        pts_raw = contour.reshape(-1, 2)
        if do_rot:
            return [
                _rotate_point(canvas_x0_ass + float(px) / ss, canvas_y0_ass + float(py) / ss, pos_x, pos_y, frz)
                for px, py in pts_raw
            ]
        return [(canvas_x0_ass + float(px) / ss, canvas_y0_ass + float(py) / ss) for px, py in pts_raw]

    territories: Dict[int, Any] = {}
    for cid in comp_ids:
        mask = ((nearest == cid) & (dist <= pad_px)).astype(np.uint8)
        if not np.any(mask):
            continue
        contours, hierarchy = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
        if not contours or hierarchy is None:
            continue
        hier = hierarchy[0]
        polys: List[Polygon] = []
        for i, cnt in enumerate(contours):
            if hier[i][3] != -1:
                continue  # skip holes; handled with parent shell
            shell = _pts_to_ass(cnt)
            if len(shell) < 3:
                continue
            holes: List[List[Tuple[float, float]]] = []
            child_idx = int(hier[i][2])
            while child_idx != -1:
                hole_pts = _pts_to_ass(contours[child_idx])
                if len(hole_pts) >= 3:
                    holes.append(hole_pts)
                child_idx = int(hier[child_idx][0])
            try:
                poly = Polygon(shell, holes)
                if not poly.is_valid:
                    poly = poly.buffer(0)
                if not poly.is_empty and poly.area > 0.05:
                    polys.append(poly)
            except Exception:
                continue
        if polys:
            geom = unary_union(polys)
            if not geom.is_valid:
                geom = geom.buffer(0)
            simp = geom.simplify(0.5, preserve_topology=True)
            territories[cid] = simp if not simp.is_empty else geom

    return territories


def _skeletonize_component(sub_mask: np.ndarray, offset_x: int, offset_y: int) -> np.ndarray:
    """Return Nx2 array of (x, y) skeleton pixel coordinates in canvas space."""
    # Pad by 1px so edge pixels skeletonize cleanly
    padded = np.pad(sub_mask.astype(bool), 1, mode="constant", constant_values=False)
    skel = skeletonize(padded)[1:-1, 1:-1]
    ys, xs = np.nonzero(skel)
    if len(xs) == 0:
        ys, xs = np.nonzero(sub_mask)
        if len(xs) == 0:
            return np.empty((0, 2), dtype=np.int32)
        cx = int(round(float(np.mean(xs))))
        cy = int(round(float(np.mean(ys))))
        return np.array([[offset_x + cx, offset_y + cy]], dtype=np.int32)
    return np.column_stack((xs + offset_x, ys + offset_y)).astype(np.int32)


# =============================================================================
# Directional Momentum-Walk Stroke Ordering (RTL & LTR)
# =============================================================================


_NEIGHBORS_8 = [
    (-1, -1), (0, -1), (1, -1),
    (-1, 0),           (1, 0),
    (-1, 1),  (0, 1),  (1, 1),
]


def _order_skeleton_points(
    skel_pts: np.ndarray,
    direction: str,
    is_floating: bool,
    pen_lift_dist: float = 6.0,
) -> List[List[Tuple[float, float]]]:
    """
    Order an 8-connected skeleton pixel cloud into smooth drawable polylines
    using a directional momentum walk.

    - Arabic (RTL): start at rightmost tip (or rightmost pixel for loops),
      bias walk toward angular continuity + gentle leftward (-dx) progression.
    - Latin (LTR): start at top-left tip, bias walk toward angular continuity
      + gentle left-to-right (+dx) and top-to-bottom (+dy) progression.
    """
    n = len(skel_pts)
    if n == 0:
        return []
    if n == 1:
        p = (float(skel_pts[0, 0]), float(skel_pts[0, 1]))
        return [[p]]
    if n == 2:
        pts = [(float(skel_pts[0, 0]), float(skel_pts[0, 1])), (float(skel_pts[1, 0]), float(skel_pts[1, 1]))]
        if direction == "rtl" and pts[0][0] < pts[1][0]:
            pts.reverse()
        elif direction == "ltr" and pts[0][0] > pts[1][0]:
            pts.reverse()
        return [pts]

    coord_to_idx: Dict[Tuple[int, int], int] = {
        (int(skel_pts[i, 0]), int(skel_pts[i, 1])): i for i in range(n)
    }
    adj: List[List[int]] = [[] for _ in range(n)]
    for i in range(n):
        x, y = int(skel_pts[i, 0]), int(skel_pts[i, 1])
        for dx, dy in _NEIGHBORS_8:
            nb = coord_to_idx.get((x + dx, y + dy))
            if nb is not None:
                adj[i].append(nb)

    visited = [False] * n
    remaining = n
    polylines: List[List[Tuple[float, float]]] = []
    momentum_decay = 0.65
    w_mom = 2.6

    def pick_start(candidates: Iterable[int]) -> int:
        cand_list = list(candidates)
        endpoints = [idx for idx in cand_list if sum(1 for nb in adj[idx] if not visited[nb]) <= 1]
        pool = endpoints if endpoints else cand_list
        if direction == "rtl":
            # Rightmost tip; slight preference for higher (smaller y) on ties
            return max(pool, key=lambda idx: (skel_pts[idx, 0], -skel_pts[idx, 1]))
        else:
            # Top-leftmost tip for Latin
            return min(pool, key=lambda idx: (skel_pts[idx, 0] + 0.35 * skel_pts[idx, 1]))

    branch_stack: List[int] = []
    init_mx, init_my = (-1.0, 0.0) if direction == "rtl" else (0.6, 0.8)

    while remaining > 0:
        # Choose next starting pixel
        start_idx: Optional[int] = None
        if branch_stack:
            # Pick best unvisited branch from stack (prefer closest/rightmost-or-leftmost)
            valid_branches = [b for b in branch_stack if not visited[b]]
            branch_stack = valid_branches
            if valid_branches:
                if direction == "rtl":
                    start_idx = max(valid_branches, key=lambda idx: skel_pts[idx, 0])
                else:
                    start_idx = min(valid_branches, key=lambda idx: skel_pts[idx, 0] + 0.25 * skel_pts[idx, 1])
                branch_stack.remove(start_idx)

        if start_idx is None:
            unvisited = [i for i in range(n) if not visited[i]]
            start_idx = pick_start(unvisited)

        # Walk from start_idx
        mx, my = init_mx, init_my
        current_poly: List[Tuple[float, float]] = []
        curr = start_idx

        while True:
            visited[curr] = True
            remaining -= 1
            cx, cy = float(skel_pts[curr, 0]), float(skel_pts[curr, 1])
            current_poly.append((cx, cy))

            unvis_nbs = [nb for nb in adj[curr] if not visited[nb]]
            if not unvis_nbs:
                break

            if len(unvis_nbs) == 1:
                nxt = unvis_nbs[0]
            else:
                best_score = -1e9
                nxt = unvis_nbs[0]
                for nb in unvis_nbs:
                    dx = float(skel_pts[nb, 0]) - cx
                    dy = float(skel_pts[nb, 1]) - cy
                    step_len = math.hypot(dx, dy) or 1.0
                    ux, uy = dx / step_len, dy / step_len
                    dot_mom = ux * mx + uy * my
                    if direction == "rtl":
                        dir_bias = -0.45 * ux - 0.08 * uy
                    else:
                        dir_bias = 0.40 * ux + 0.18 * uy
                    # Prefer orthogonal over diagonal slightly on exact ties for cleaner tracing
                    orth_bonus = 0.05 if step_len < 1.2 else 0.0
                    score = w_mom * dot_mom + dir_bias + orth_bonus
                    if score > best_score:
                        best_score = score
                        nxt = nb
                for nb in unvis_nbs:
                    if nb != nxt:
                        branch_stack.append(nb)

            nx, ny = float(skel_pts[nxt, 0]), float(skel_pts[nxt, 1])
            dx, dy = nx - cx, ny - cy
            step_len = math.hypot(dx, dy) or 1.0
            ux, uy = dx / step_len, dy / step_len
            mx = momentum_decay * mx + (1.0 - momentum_decay) * ux
            my = momentum_decay * my + (1.0 - momentum_decay) * uy
            mlen = math.hypot(mx, my)
            if mlen > 1e-6:
                mx /= mlen
                my /= mlen
            curr = nxt

        # Either merge with previous polyline if contiguous or start a new stroke
        if polylines and len(current_poly) > 0:
            prev_end = polylines[-1][-1]
            cur_start = current_poly[0]
            if math.hypot(cur_start[0] - prev_end[0], cur_start[1] - prev_end[1]) <= pen_lift_dist:
                polylines[-1].extend(current_poly)
            else:
                polylines.append(current_poly)
        else:
            polylines.append(current_poly)

    return polylines


def _decimate_polyline(pts: List[Tuple[float, float]], min_step: float = 1.2) -> List[Tuple[float, float]]:
    """Keep key points spaced by at least min_step while preserving endpoints."""
    if len(pts) <= 2:
        return pts
    out = [pts[0]]
    acc = 0.0
    for i in range(1, len(pts) - 1):
        d = math.hypot(pts[i][0] - out[-1][0], pts[i][1] - out[-1][1])
        acc += d
        if d >= min_step:
            out.append(pts[i])
            acc = 0.0
    if pts[-1] != out[-1]:
        out.append(pts[-1])
    return out


def _schedule_components_into_segments(
    components: List[StrokeComponent],
    direction: str,
    fs_eff: float,
    line_index: int,
) -> List[StrokeSegment]:
    """
    Order main bodies (RTL max_x descending / LTR min_x ascending) and schedule
    floating dots/diacritics immediately after the host stroke passes their X.
    """
    mains = [c for c in components if not c.is_floating and c.polylines]
    floats = [c for c in components if c.is_floating and c.polylines]

    if not mains:
        mains = floats
        floats = []

    if direction == "rtl":
        mains.sort(key=lambda c: c.bbox[0] + c.bbox[2], reverse=True)
    else:
        mains.sort(key=lambda c: c.bbox[0])

    # Assign each floating dot/diacritic to its nearest main body
    attached: Dict[int, List[StrokeComponent]] = {m.comp_id: [] for m in mains}
    for fl in floats:
        fx, fy = fl.centroid
        best_m = mains[0]
        best_dist = 1e12
        for m in mains:
            mx0, my0, mw, mh = m.bbox
            mx1 = mx0 + mw
            if mx0 <= fx <= mx1:
                dx = 0.0
            else:
                dx = min(abs(fx - mx0), abs(fx - mx1))
            dy = abs(fy - m.centroid[1]) * 0.35
            dist = dx + dy
            if dist < best_dist:
                best_dist = dist
                best_m = m
        attached[best_m.comp_id].append(fl)

    # Sort attached dots within each host body in writing direction
    for cid, fl_list in attached.items():
        if direction == "rtl":
            fl_list.sort(key=lambda c: c.centroid[0], reverse=True)
        else:
            fl_list.sort(key=lambda c: c.centroid[0])

    segments: List[StrokeSegment] = []
    rtl_offset = 0.12 * fs_eff
    ltr_offset = 0.08 * fs_eff

    for m in mains:
        pending = list(attached.get(m.comp_id, []))
        for poly in m.polylines:
            if not poly:
                continue
            current_chunk: List[Tuple[float, float]] = []
            for pt in poly:
                current_chunk.append(pt)
                if pending:
                    to_emit: List[StrokeComponent] = []
                    still_pending: List[StrokeComponent] = []
                    for fl in pending:
                        trigger_x = (fl.centroid[0] - rtl_offset) if direction == "rtl" else (fl.centroid[0] + ltr_offset)
                        if (direction == "rtl" and pt[0] <= trigger_x) or (
                            direction == "ltr" and pt[0] >= trigger_x
                        ):
                            to_emit.append(fl)
                        else:
                            still_pending.append(fl)
                    if to_emit:
                        if current_chunk:
                            segments.append(
                                StrokeSegment(points=current_chunk, is_floating=False, line_index=line_index, territory=m.territory)
                            )
                            current_chunk = [pt]  # keep continuity on host stroke
                        for fl in to_emit:
                            for fpoly in fl.polylines:
                                if fpoly:
                                    segments.append(
                                        StrokeSegment(points=fpoly, is_floating=True, line_index=line_index, territory=fl.territory)
                                    )
                        pending = still_pending
            if current_chunk:
                segments.append(
                    StrokeSegment(points=current_chunk, is_floating=False, line_index=line_index, territory=m.territory)
                )

        # Emit any remaining attached dots after host body finishes
        for fl in pending:
            for fpoly in fl.polylines:
                if fpoly:
                    segments.append(
                        StrokeSegment(points=fpoly, is_floating=True, line_index=line_index, territory=fl.territory)
                    )

    return segments


# =============================================================================
# Full Line Layout & Stroke Extraction
# =============================================================================


def extract_reveal_geometry(
    props: ParsedProps,
    config: RevealConfig,
    play_res_x: int = 1920,
    play_res_y: int = 1080,
) -> RevealPreviewData:
    """
    Render shaped text (matching libass metrics & alignment), extract connected
    components & skeletons, order strokes (RTL/LTR), and return ASS-space geometry.
    """
    direction = detect_direction(props.plain_text, config.direction)
    resolved = resolve_font(props.fontname, props.bold, props.italic)
    em_px, ascent_px, descent_px = resolved.metrics_for_fontsize(props.fontsize)

    fy_scale = max(0.05, props.scale_y / 100.0)
    fx_scale = max(0.05, props.scale_x / 100.0)
    line_height_ass = props.fontsize * fy_scale
    ascent_ass = ascent_px * fy_scale
    n_lines = max(1, len(props.raw_lines))
    total_block_h = n_lines * line_height_ass

    # Supersampling factor for clean 1px skeletons even on small fonts
    ss = 2 if (props.fontsize * fy_scale) < 100 else 1

    # Top of the multi-line block in ASS screen coordinates
    row = (props.alignment - 1) // 3  # 0=bottom, 1=middle, 2=top
    col = (props.alignment - 1) % 3   # 0=left, 1=center, 2=right
    if row == 2:  # \an7,8,9
        block_top_y = props.pos_y
    elif row == 1:  # \an4,5,6
        block_top_y = props.pos_y - total_block_h / 2.0
    else:  # \an1,2,3
        block_top_y = props.pos_y - total_block_h

    all_segments: List[StrokeSegment] = []
    rendered_lines: List[Tuple[Image.Image, float, float]] = []  # (rgba, ass_x0, ass_y0)

    eff_radius = max(1.0, float(config.brush_radius) + min(max(0.0, props.bord), 3.0))
    fs_eff_ass = props.fontsize * fy_scale
    territory_pad_ass = max(props.bord, 0.0) + max(props.shad, 0.0) * 0.4 + 2.0

    for li, raw_line in enumerate(props.raw_lines):
        if not raw_line.strip():
            continue
        alpha, rgba, origin_x, baseline_y, adv_w = _render_single_line_mask(
            raw_line,
            resolved,
            em_px,
            ss,
            direction,
            scale_x=props.scale_x,
            scale_y=props.scale_y,
            spacing=props.spacing,
        )

        # Horizontal line origin in ASS coords
        adv_w_ass = adv_w / ss
        if col == 0:  # left
            line_start_x = props.pos_x
        elif col == 1:  # center
            line_start_x = props.pos_x - adv_w_ass / 2.0
        else:  # right
            line_start_x = props.pos_x - adv_w_ass

        line_baseline_y = block_top_y + li * line_height_ass + ascent_ass
        canvas_x0_ass = line_start_x - origin_x / ss
        canvas_y0_ass = line_baseline_y - baseline_y / ss
        rendered_lines.append((rgba, canvas_x0_ass, canvas_y0_ass))

        # Connected-component separation + exclusive Voronoi territory + skeletonization
        classified, labels = _classify_components(alpha, fs_eff_ass * ss)
        comp_ids = [item[0] for item in classified]
        territories = _build_component_territories(
            labels=labels,
            comp_ids=comp_ids,
            pad_px=territory_pad_ass * ss,
            canvas_x0_ass=canvas_x0_ass,
            canvas_y0_ass=canvas_y0_ass,
            ss=ss,
            frz=props.frz,
            pos_x=props.pos_x,
            pos_y=props.pos_y,
        )
        stroke_comps: List[StrokeComponent] = []
        for cid, sub_mask, (bx, by, bw, bh), area, (cx, cy), is_floating in classified:
            skel_pts = _skeletonize_component(sub_mask, bx, by)
            polylines_canvas = _order_skeleton_points(
                skel_pts,
                direction=direction,
                is_floating=is_floating,
                pen_lift_dist=max(3.5, 3.0 * ss),
            )
            # Convert canvas coords -> ASS coords & decimate slightly
            polylines_ass: List[List[Tuple[float, float]]] = []
            for poly in polylines_canvas:
                conv = [
                    (canvas_x0_ass + px / ss, canvas_y0_ass + py / ss)
                    for (px, py) in poly
                ]
                conv = _decimate_polyline(conv, min_step=1.15)
                if conv:
                    polylines_ass.append(conv)

            stroke_comps.append(
                StrokeComponent(
                    comp_id=cid,
                    bbox=(bx, by, bw, bh),
                    area=area,
                    centroid=(cx, cy),
                    is_floating=is_floating,
                    polylines=polylines_ass,
                    territory=territories.get(cid),
                )
            )

        line_segments = _schedule_components_into_segments(
            stroke_comps, direction=direction, fs_eff=fs_eff_ass, line_index=li
        )
        all_segments.extend(line_segments)

    # Apply \frz rotation around (pos_x, pos_y) if specified
    if abs(props.frz) > 1e-4:
        for seg in all_segments:
            seg.points = [
                _rotate_point(px, py, props.pos_x, props.pos_y, props.frz)
                for (px, py) in seg.points
            ]

    # Composite rendered preview RGBA image
    if rendered_lines:
        min_ax = min(x0 for _im, x0, _y0 in rendered_lines)
        min_ay = min(y0 for _im, _x0, y0 in rendered_lines)
        max_ax = max(x0 + im.width / ss for im, x0, _y0 in rendered_lines)
        max_ay = max(y0 + im.height / ss for im, _x0, y0 in rendered_lines)
        comp_w = max(1, int(math.ceil((max_ax - min_ax) * ss)))
        comp_h = max(1, int(math.ceil((max_ay - min_ay) * ss)))
        composite = Image.new("RGBA", (comp_w, comp_h), (0, 0, 0, 0))
        for im, x0, y0 in rendered_lines:
            ox = int(round((x0 - min_ax) * ss))
            oy = int(round((y0 - min_ay) * ss))
            composite.alpha_composite(im, (ox, oy))
        bbox_ass = (min_ax, min_ay, max_ax, max_ay)
        origin_ass = (min_ax, min_ay)
    else:
        composite = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
        bbox_ass = (props.pos_x, props.pos_y, props.pos_x + 32, props.pos_y + 32)
        origin_ass = (props.pos_x, props.pos_y)

    return RevealPreviewData(
        direction=direction,
        play_res_x=play_res_x,
        play_res_y=play_res_y,
        effective_radius=eff_radius,
        segments=all_segments,
        text_image_rgba=composite,
        canvas_origin_ass=origin_ass,
        canvas_ss=ss,
        bbox_ass=bbox_ass,
        resolved_font=resolved.family,
        resolved_font_path=resolved.path,
    )


# =============================================================================
# Shapely Incremental \clip Compilation & Pen-Tip Vector Builder
# =============================================================================


def _iter_polygons(geom: Any) -> Iterable[Polygon]:
    if geom is None or geom.is_empty:
        return
    if isinstance(geom, Polygon):
        if geom.area > 0.05:
            yield geom
    elif isinstance(geom, (MultiPolygon, GeometryCollection)):
        for part in geom.geoms:
            yield from _iter_polygons(part)


def geometry_to_ass_clip(
    geom: Any,
    simplify_tolerance: float = DEFAULT_SIMPLIFY_TOLERANCE,
    play_res_y: int = 1080,
) -> str:
    """
    Convert a Shapely geometry to an ASS \\clip(...) tag.
    Enforces consistent polygon orientation (exterior CCW, holes CW) via shapely.orient
    so libass non-zero winding renders loop interiors cleanly.
    """
    if geom is None or geom.is_empty:
        return r"\clip(0,0,0,0)"

    if not geom.is_valid:
        geom = geom.buffer(0)
    if simplify_tolerance > 0:
        simplified = geom.simplify(simplify_tolerance, preserve_topology=True)
        if not simplified.is_empty:
            geom = simplified

    # Subpixel scale=2 for low-resolution scripts (PlayResY < 720)
    scale = 2 if play_res_y < 720 else 1
    factor = 1 << (scale - 1)  # scale=1 -> 1, scale=2 -> 2

    parts: List[str] = []
    for poly in _iter_polygons(geom):
        oriented = shapely_orient(poly, sign=1.0)
        for ring in [oriented.exterior, *oriented.interiors]:
            coords = list(ring.coords)
            if len(coords) < 4:
                continue
            # Remove closing duplicate vertex for ASS polygon drawing
            pts = [(int(round(x * factor)), int(round(y * factor))) for (x, y) in coords[:-1]]
            # Collapse consecutive duplicate integer points
            dedup: List[Tuple[int, int]] = []
            for p in pts:
                if not dedup or p != dedup[-1]:
                    dedup.append(p)
            if len(dedup) >= 2 and dedup[-1] == dedup[0]:
                dedup.pop()
            if len(dedup) < 3:
                continue
            seg_str = f"m {dedup[0][0]} {dedup[0][1]} l " + " ".join(f"{x} {y}" for x, y in dedup[1:])
            parts.append(seg_str)

    if not parts:
        return r"\clip(0,0,0,0)"
    drawing = " ".join(parts)
    if scale > 1:
        return f"\\clip({scale},{drawing})"
    return f"\\clip({drawing})"


def _build_arc_table(
    segments: Sequence[StrokeSegment],
    pen_lift_weight: float = 8.0,
) -> Tuple[List[Tuple[float, float, Tuple[float, float], Tuple[float, float], Optional[Any]]], float]:
    """
    Build a flat table of micro-steps: (d_start, d_end, p0, p1, territory).
    Single-point segments become zero-length dot steps with small virtual weight.
    """
    table: List[Tuple[float, float, Tuple[float, float], Tuple[float, float], Optional[Any]]] = []
    cursor = 0.0
    for si, seg in enumerate(segments):
        pts = seg.points
        if not pts:
            continue
        if si > 0:
            cursor += pen_lift_weight
        if len(pts) == 1:
            w = max(2.0, pen_lift_weight * 0.5)
            table.append((cursor, cursor + w, pts[0], pts[0], seg.territory))
            cursor += w
        else:
            for i in range(len(pts) - 1):
                p0, p1 = pts[i], pts[i + 1]
                d = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
                if d < 1e-4:
                    continue
                table.append((cursor, cursor + d, p0, p1, seg.territory))
                cursor += d
    return table, cursor


def _collect_slice_capsules(
    table: Sequence[Tuple[float, float, Tuple[float, float], Tuple[float, float], Optional[Any]]],
    start_idx: int,
    d_start: float,
    d_end: float,
    radius: float,
) -> Tuple[List[Any], int, Optional[Tuple[float, float]]]:
    """
    Collect Shapely rounded capsules covering arc-length interval [d_start, d_end],
    strictly masked to each component's exclusive Voronoi territory when available.
    Returns (new_capsules, next_table_idx, active_tip_xy).
    """
    capsules: List[Any] = []
    active_tip: Optional[Tuple[float, float]] = None
    idx = start_idx
    n = len(table)

    while idx < n:
        s0, s1, p0, p1, territory = table[idx]
        if s0 >= d_end:
            break
        if s1 <= d_start:
            idx += 1
            continue

        span = max(1e-6, s1 - s0)
        t0 = max(0.0, min(1.0, (d_start - s0) / span))
        t1 = max(0.0, min(1.0, (d_end - s0) / span))
        q0 = (p0[0] + (p1[0] - p0[0]) * t0, p0[1] + (p1[1] - p0[1]) * t0)
        q1 = (p0[0] + (p1[0] - p0[0]) * t1, p0[1] + (p1[1] - p0[1]) * t1)
        active_tip = q1

        if math.hypot(q1[0] - q0[0], q1[1] - q0[1]) < 0.05:
            cap = Point(q1).buffer(radius, quad_segs=6)
        else:
            cap = LineString([q0, q1]).buffer(radius, quad_segs=6)

        if territory is not None and not territory.is_empty:
            try:
                clipped = cap.intersection(territory)
                if not clipped.is_empty:
                    cap = clipped
            except Exception:
                pass
        capsules.append(cap)

        if s1 <= d_end:
            idx += 1
        else:
            break

    return capsules, idx, active_tip


def _make_circle_p1_path(radius: float) -> str:
    """
    Return a smooth 4-arc cubic Bezier circle in non-negative [0, 2r] x [0, 2r]
    ASS \\p1 coords centered at (r, r).

    Using non-negative coordinates ensures ASS \\an5\\pos(x, y) aligns the exact
    geometric center of the halo & core onto (x, y) in both libass and VSFilter
    (negative coordinates in [-r, +r] shift up-left by (-r, -r) under \\an5!).
    """
    r = max(1, int(round(radius)))
    d = 2 * r
    k = int(round(r * 0.55228475))
    return (
        f"m {d} {r} "
        f"b {d} {r + k} {r + k} {d} {r} {d} "
        f"b {r - k} {d} 0 {r + k} 0 {r} "
        f"b 0 {r - k} {r - k} 0 {r} 0 "
        f"b {r + k} 0 {d} {r - k} {d} {r}"
    )


def _emit_pen_tip_events(
    tip_xy: Tuple[float, float],
    frame: FrameInterval,
    base_layer: int,
    style_name: str,
    config: RevealConfig,
) -> List[AssEvent]:
    x, y = tip_xy
    color_bgr = hex_to_ass_bgr(config.pen_tip_color)
    glow = max(1.0, float(config.pen_tip_glow_size))
    style_choice = (config.pen_tip_style or "").lower()

    if "single" in style_choice:
        r = max(2.0, glow * 0.55)
        blur = max(1.5, glow * 0.45)
        path = _make_circle_p1_path(r)
        text = (
            f"{{\\an5\\pos({x:.1f},{y:.1f})\\bord0\\shad0"
            f"\\1c{color_bgr}\\blur{blur:.1f}\\p1}}{path}{{\\p0}}"
        )
        return [
            AssEvent(
                event_type="Dialogue",
                layer=base_layer + 1,
                start_ms=frame.start_ms,
                end_ms=frame.end_ms,
                style=style_name,
                name="InkFlowTip",
                margin_l=0,
                margin_r=0,
                margin_v=0,
                effect="",
                text=text,
            )
        ]

    # 2-Layer Glow (Halo on Layer + 1, bright Core on Layer + 2)
    halo_r = max(3.5, glow * 1.15)
    halo_blur = max(2.5, glow * 0.9)
    core_r = max(1.5, glow * 0.38)
    core_blur = max(0.8, glow * 0.25)

    halo_path = _make_circle_p1_path(halo_r)
    core_path = _make_circle_p1_path(core_r)

    halo_text = (
        f"{{\\an5\\pos({x:.1f},{y:.1f})\\bord0\\shad0"
        f"\\1c{color_bgr}\\alpha&H60&\\blur{halo_blur:.1f}\\p1}}{halo_path}{{\\p0}}"
    )
    core_text = (
        f"{{\\an5\\pos({x:.1f},{y:.1f})\\bord0\\shad0"
        f"\\1c&HFFFFFF&\\blur{core_blur:.1f}\\p1}}{core_path}{{\\p0}}"
    )

    return [
        AssEvent(
            event_type="Dialogue",
            layer=base_layer + 1,
            start_ms=frame.start_ms,
            end_ms=frame.end_ms,
            style=style_name,
            name="InkFlowHalo",
            margin_l=0,
            margin_r=0,
            margin_v=0,
            effect="",
            text=halo_text,
        ),
        AssEvent(
            event_type="Dialogue",
            layer=base_layer + 2,
            start_ms=frame.start_ms,
            end_ms=frame.end_ms,
            style=style_name,
            name="InkFlowCore",
            margin_l=0,
            margin_r=0,
            margin_v=0,
            effect="",
            text=core_text,
        ),
    ]


def compile_line_events(
    job: LineJob,
    config: RevealConfig,
    play_res_x: int = 1920,
    play_res_y: int = 1080,
) -> Tuple[List[AssEvent], RevealPreviewData]:
    """Generate frame-by-frame ASS Dialogue events (and optional pen-tip) for one LineJob."""
    props = parse_line_properties(
        job.text,
        job.style,
        play_res_x=play_res_x,
        play_res_y=play_res_y,
        margin_l=job.margin_l,
        margin_r=job.margin_r,
        margin_v=job.margin_v,
    )
    preview = extract_reveal_geometry(props, config, play_res_x=play_res_x, play_res_y=play_res_y)
    frames = generate_frame_intervals(
        job.start_ms,
        job.end_ms,
        fps=config.fallback_fps,
        explicit_frames=job.frames,
    )

    base_text = strip_clip_tags(job.text)
    if not props.has_pos:
        # Ensure explicit \pos so reveal alignment stays locked across renderers
        pos_tag = f"\\pos({props.pos_x:.1f},{props.pos_y:.1f})"
        base_text = inject_clip_tag(base_text, pos_tag)

    # Empty or whitespace-only line -> pass through unclipped
    if not preview.segments or not frames:
        return [
            AssEvent(
                event_type="Dialogue",
                layer=job.layer,
                start_ms=job.start_ms,
                end_ms=job.end_ms,
                style=job.style_name,
                name=job.actor,
                margin_l=job.margin_l,
                margin_r=job.margin_r,
                margin_v=job.margin_v,
                effect=job.effect,
                text=base_text,
            )
        ], preview

    total_frames = len(frames)
    if config.end_hold_pct > 0 and total_frames > 1:
        hold_count = int(round(total_frames * (config.end_hold_pct / 100.0)))
        hold_count = max(1, min(total_frames - 1, hold_count))
        reveal_frames = frames[:-hold_count]
        hold_start_ms = frames[-hold_count].start_ms
    else:
        reveal_frames = frames
        hold_start_ms = None

    table, total_arc = _build_arc_table(
        preview.segments,
        pen_lift_weight=max(6.0, preview.effective_radius * 0.8),
    )

    events: List[AssEvent] = []
    acc_geom: Any = None
    prev_dist = 0.0
    table_idx = 0
    last_tip: Optional[Tuple[float, float]] = None

    for fi, frame in enumerate(reveal_frames):
        u = (fi + 1) / float(len(reveal_frames))
        eased = apply_easing(u, config.easing)
        target_dist = total_arc if fi == len(reveal_frames) - 1 else eased * total_arc

        new_caps, table_idx, active_tip = _collect_slice_capsules(
            table,
            start_idx=table_idx,
            d_start=prev_dist,
            d_end=target_dist,
            radius=preview.effective_radius,
        )
        prev_dist = max(prev_dist, target_dist)
        if active_tip is not None:
            last_tip = active_tip

        if new_caps:
            to_union = [acc_geom, *new_caps] if (acc_geom is not None and not acc_geom.is_empty) else new_caps
            acc_geom = unary_union(to_union)
            if not acc_geom.is_valid:
                acc_geom = acc_geom.buffer(0)
            if config.simplify_tolerance > 0:
                simp = acc_geom.simplify(config.simplify_tolerance, preserve_topology=True)
                if not simp.is_empty:
                    acc_geom = simp

        clip_tag = geometry_to_ass_clip(
            acc_geom,
            simplify_tolerance=config.simplify_tolerance,
            play_res_y=play_res_y,
        )
        events.append(
            AssEvent(
                event_type="Dialogue",
                layer=job.layer,
                start_ms=frame.start_ms,
                end_ms=frame.end_ms,
                style=job.style_name,
                name=job.actor,
                margin_l=job.margin_l,
                margin_r=job.margin_r,
                margin_v=job.margin_v,
                effect=job.effect,
                text=inject_clip_tag(base_text, clip_tag),
            )
        )

        if config.pen_tip_enabled and last_tip is not None:
            events.extend(_emit_pen_tip_events(last_tip, frame, job.layer, job.style_name, config))

    # End Hold: single clean unclipped event
    if hold_start_ms is not None and job.end_ms > hold_start_ms:
        events.append(
            AssEvent(
                event_type="Dialogue",
                layer=job.layer,
                start_ms=hold_start_ms,
                end_ms=job.end_ms,
                style=job.style_name,
                name=job.actor,
                margin_l=job.margin_l,
                margin_r=job.margin_r,
                margin_v=job.margin_v,
                effect=job.effect,
                text=base_text,
            )
        )

    return events, preview


# =============================================================================
# CLI Handlers: Aegisub Job JSON, Single-Line, Batch .ass
# =============================================================================


def run_job_json(job_path: str, out_path: str) -> int:
    """Process an Aegisub UTF-8 JSON job file and write a UTF-8 JSON result file."""
    try:
        job_data = json.loads(Path(job_path).read_text(encoding="utf-8"))
        config = RevealConfig.from_dict(job_data.get("config"))
        play_res_x = int(job_data.get("play_res_x", 1920))
        play_res_y = int(job_data.get("play_res_y", 1080))

        results: List[Dict[str, Any]] = []
        for raw_line in job_data.get("lines", []):
            style = StyleSpec.from_dict(raw_line.get("style", {}))
            frames_raw = raw_line.get("frames")
            frames = (
                [FrameInterval(int(f["start_ms"]), int(f["end_ms"])) for f in frames_raw]
                if isinstance(frames_raw, list) and frames_raw
                else None
            )
            line_job = LineJob(
                layer=int(raw_line.get("layer", 0)),
                start_ms=int(raw_line.get("start_ms", 0)),
                end_ms=int(raw_line.get("end_ms", 2000)),
                style_name=str(raw_line.get("style_name", style.name)),
                text=str(raw_line.get("text", "")),
                style=style,
                actor=str(raw_line.get("actor", "")),
                margin_l=int(raw_line.get("margin_l", 0)),
                margin_r=int(raw_line.get("margin_r", 0)),
                margin_v=int(raw_line.get("margin_v", 0)),
                effect=str(raw_line.get("effect", "")),
                frames=frames,
            )
            events, preview = compile_line_events(line_job, config, play_res_x=play_res_x, play_res_y=play_res_y)
            results.append(
                {
                    "index": raw_line.get("index"),
                    "direction": preview.direction,
                    "resolved_font": preview.resolved_font,
                    "events": [ev.to_dict() for ev in events],
                }
            )

        payload = {
            "ok": True,
            "raqm": bool(pil_features.check("raqm")),
            "results": results,
        }
        Path(out_path).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return 0
    except Exception as exc:
        err_payload = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
        try:
            Path(out_path).write_text(json.dumps(err_payload, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
        _log_warn(f"[inkflow] Error: {err_payload['error']}")
        return 1


def run_batch_ass(
    input_path: str,
    output_path: str,
    config: RevealConfig,
    style_filter: Optional[str] = None,
    progress_cb: Optional[Callable[[int, int], None]] = None,
) -> int:
    header_lines, script_info, styles, events = parse_ass_file(input_path)
    play_res_x = int(script_info.get("PlayResX", 1920))
    play_res_y = int(script_info.get("PlayResY", 1080))
    filter_set = {s.strip().lower() for s in style_filter.split(",") if s.strip()} if style_filter else None

    out_events: List[AssEvent] = []
    targets = [
        ev for ev in events
        if ev.event_type == "Dialogue" and (not filter_set or ev.style.lower() in filter_set)
    ]
    total = max(1, len(targets))
    done = 0

    for ev in events:
        if ev.event_type != "Dialogue" or (filter_set and ev.style.lower() not in filter_set):
            out_events.append(ev)
            continue

        style = styles.get(ev.style, styles.get("Default", StyleSpec()))
        job = LineJob(
            layer=ev.layer,
            start_ms=ev.start_ms,
            end_ms=ev.end_ms,
            style_name=ev.style,
            text=ev.text,
            style=style,
            actor=ev.name,
            margin_l=ev.margin_l,
            margin_r=ev.margin_r,
            margin_v=ev.margin_v,
            effect=ev.effect,
        )
        gen_events, _preview = compile_line_events(job, config, play_res_x=play_res_x, play_res_y=play_res_y)
        out_events.extend(gen_events)
        # Comment out the original guide line
        commented = dataclasses.replace(ev, event_type="Comment")
        out_events.append(commented)
        done += 1
        if progress_cb:
            progress_cb(done, total)

    lines = list(header_lines)
    if lines and lines[-1].strip() != "":
        lines.append("")
    lines.append("[Events]")
    lines.append("Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text")
    for ev in out_events:
        lines.append(ev.to_ass_line())
    Path(output_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0


def run_single_line_cli(args: argparse.Namespace) -> int:
    config = RevealConfig(
        direction=args.direction,
        brush_radius=args.radius,
        easing=args.easing,
        end_hold_pct=args.end_hold,
        pen_tip_enabled=not args.no_pen_tip,
        pen_tip_style=args.pen_tip_style,
        pen_tip_color=args.pen_tip_color,
        pen_tip_glow_size=args.pen_tip_glow_size,
        simplify_tolerance=args.simplify,
        fallback_fps=args.fps,
    )
    style = StyleSpec(
        name="InkFlow",
        fontname=args.font,
        fontsize=args.fontsize,
        outline=args.bord,
        alignment=args.an,
        bold=-1 if args.bold else 0,
        italic=-1 if args.italic else 0,
    )
    pos_x = args.pos_x if args.pos_x is not None else args.play_res_x / 2.0
    pos_y = args.pos_y if args.pos_y is not None else args.play_res_y / 2.0
    text = f"{{\\an{args.an}\\pos({pos_x:.1f},{pos_y:.1f})}}{args.text}"
    job = LineJob(
        layer=0,
        start_ms=0,
        end_ms=int(round(args.duration * 1000)),
        style_name=style.name,
        text=text,
        style=style,
    )
    gen_events, _preview = compile_line_events(
        job,
        config,
        play_res_x=args.play_res_x,
        play_res_y=args.play_res_y,
    )
    # Include original guide line as commented reference
    gen_events.append(
        AssEvent(
            event_type="Comment",
            layer=0,
            start_ms=0,
            end_ms=job.end_ms,
            style=style.name,
            name="InkFlowGuide",
            margin_l=0,
            margin_r=0,
            margin_v=0,
            effect="",
            text=text,
        )
    )
    doc = build_default_ass_document(args.play_res_x, args.play_res_y, [style], gen_events)
    if args.output:
        Path(args.output).write_text(doc, encoding="utf-8")
    else:
        sys.stdout.write(doc)
    return 0


# =============================================================================
# Standalone Tkinter GUI (Single-Line, Batch .ass, Live Stroke Preview Canvas)
# =============================================================================


def launch_gui() -> int:
    import tkinter as tk
    from tkinter import colorchooser, filedialog, messagebox, ttk

    from PIL import ImageTk

    class InkFlowApp(tk.Tk):
        def __init__(self) -> None:
            super().__init__()
            self.title("aegisub-inkflow — Handwriting Reveal Studio")
            self.geometry("1020x740")
            self.minsize(880, 620)

            self._preview_data: Optional[RevealPreviewData] = None
            self._preview_photo: Optional[Any] = None

            # Shared config variables
            self.var_direction = tk.StringVar(value=DEFAULT_DIRECTION)
            self.var_radius = tk.DoubleVar(value=DEFAULT_BRUSH_RADIUS)
            self.var_easing = tk.StringVar(value=DEFAULT_EASING)
            self.var_end_hold = tk.DoubleVar(value=DEFAULT_END_HOLD_PCT)
            self.var_pen_enabled = tk.BooleanVar(value=DEFAULT_PEN_TIP_ENABLED)
            self.var_pen_style = tk.StringVar(value=DEFAULT_PEN_TIP_STYLE)
            self.var_pen_color = tk.StringVar(value=DEFAULT_PEN_TIP_COLOR)
            self.var_pen_glow = tk.DoubleVar(value=DEFAULT_PEN_TIP_GLOW_SIZE)
            self.var_fps = tk.DoubleVar(value=DEFAULT_FALLBACK_FPS)

            # Single-line vars
            self.var_text = tk.StringVar(value="بسم الله الرحمن الرحيم")
            self.var_font = tk.StringVar(value="Amiri")
            self.var_fontsize = tk.DoubleVar(value=120.0)
            self.var_duration = tk.DoubleVar(value=3.0)
            self.var_res_x = tk.IntVar(value=1920)
            self.var_res_y = tk.IntVar(value=1080)
            self.var_bord = tk.DoubleVar(value=2.0)

            # Batch vars
            self.var_batch_in = tk.StringVar(value="")
            self.var_batch_out = tk.StringVar(value="")
            self.var_batch_styles = tk.StringVar(value="")

            # Preview slider
            self.var_progress = tk.DoubleVar(value=60.0)

            self._build_ui()

        def _current_config(self) -> RevealConfig:
            return RevealConfig(
                direction=self.var_direction.get(),
                brush_radius=float(self.var_radius.get()),
                easing=self.var_easing.get(),
                end_hold_pct=float(self.var_end_hold.get()),
                pen_tip_enabled=bool(self.var_pen_enabled.get()),
                pen_tip_style=self.var_pen_style.get(),
                pen_tip_color=self.var_pen_color.get(),
                pen_tip_glow_size=float(self.var_pen_glow.get()),
                fallback_fps=float(self.var_fps.get()),
            )

        def _build_ui(self) -> None:
            nb = ttk.Notebook(self)
            nb.pack(fill="both", expand=True, padx=10, pady=(10, 6))

            # Tab 1: Single-Line Generator
            tab_single = ttk.Frame(nb, padding=10)
            nb.add(tab_single, text="Single-Line Generator")

            row_t = ttk.Frame(tab_single)
            row_t.pack(fill="x", pady=3)
            ttk.Label(row_t, text="Text (use \\N for newline):", width=24).pack(side="left")
            ttk.Entry(row_t, textvariable=self.var_text).pack(side="left", fill="x", expand=True)

            row_f = ttk.Frame(tab_single)
            row_f.pack(fill="x", pady=3)
            ttk.Label(row_f, text="Font Name:", width=12).pack(side="left")
            ttk.Entry(row_f, textvariable=self.var_font, width=22).pack(side="left", padx=(0, 12))
            ttk.Label(row_f, text="Size:").pack(side="left")
            ttk.Spinbox(row_f, from_=12, to=400, textvariable=self.var_fontsize, width=7).pack(side="left", padx=(4, 12))
            ttk.Label(row_f, text="Border:").pack(side="left")
            ttk.Spinbox(row_f, from_=0, to=20, increment=0.5, textvariable=self.var_bord, width=6).pack(side="left", padx=(4, 12))
            ttk.Label(row_f, text="Duration (s):").pack(side="left")
            ttk.Spinbox(row_f, from_=0.2, to=60.0, increment=0.2, textvariable=self.var_duration, width=7).pack(side="left", padx=(4, 12))
            ttk.Label(row_f, text="FPS:").pack(side="left")
            ttk.Spinbox(row_f, from_=10, to=120, increment=0.1, textvariable=self.var_fps, width=7).pack(side="left", padx=(4, 0))

            row_b = ttk.Frame(tab_single)
            row_b.pack(fill="x", pady=(6, 4))
            ttk.Button(row_b, text="Preview Strokes", command=self._refresh_preview).pack(side="left", padx=(0, 8))
            ttk.Button(row_b, text="Export .ass...", command=self._export_single_ass).pack(side="left")

            # Live preview canvas
            canvas_frame = ttk.LabelFrame(tab_single, text="Stroke & Frame Preview", padding=6)
            canvas_frame.pack(fill="both", expand=True, pady=(6, 0))
            self.canvas = tk.Canvas(canvas_frame, bg="#181A20", highlightthickness=0)
            self.canvas.pack(fill="both", expand=True)

            scrub_row = ttk.Frame(canvas_frame)
            scrub_row.pack(fill="x", pady=(6, 0))
            ttk.Label(scrub_row, text="Reveal Progress:").pack(side="left")
            ttk.Scale(
                scrub_row,
                from_=0.0,
                to=100.0,
                orient="horizontal",
                variable=self.var_progress,
                command=lambda _v: self._draw_preview_canvas(),
            ).pack(side="left", fill="x", expand=True, padx=8)
            self.lbl_info = ttk.Label(scrub_row, text="Ready")
            self.lbl_info.pack(side="right")

            # Tab 2: Batch .ass Processor
            tab_batch = ttk.Frame(nb, padding=14)
            nb.add(tab_batch, text="Batch .ass Processor")

            def _file_row(parent: tk.Widget, label: str, var: tk.StringVar, save: bool) -> None:
                r = ttk.Frame(parent)
                r.pack(fill="x", pady=6)
                ttk.Label(r, text=label, width=18).pack(side="left")
                ttk.Entry(r, textvariable=var).pack(side="left", fill="x", expand=True, padx=(0, 8))

                def _browse() -> None:
                    if save:
                        p = filedialog.asksaveasfilename(defaultextension=".ass", filetypes=[("ASS Subtitles", "*.ass")])
                    else:
                        p = filedialog.askopenfilename(filetypes=[("ASS Subtitles", "*.ass"), ("All files", "*.*")])
                    if p:
                        var.set(p)

                ttk.Button(r, text="Browse...", command=_browse).pack(side="left")

            _file_row(tab_batch, "Input .ass File:", self.var_batch_in, False)
            _file_row(tab_batch, "Output .ass File:", self.var_batch_out, True)

            rs = ttk.Frame(tab_batch)
            rs.pack(fill="x", pady=6)
            ttk.Label(rs, text="Style Filter (opt.):", width=18).pack(side="left")
            ttk.Entry(rs, textvariable=self.var_batch_styles).pack(side="left", fill="x", expand=True)

            ttk.Button(tab_batch, text="Process Batch .ass", command=self._run_batch).pack(anchor="w", pady=12)

            # Shared Settings Panel
            settings = ttk.LabelFrame(self, text="Reveal & Pen-Tip Settings", padding=8)
            settings.pack(fill="x", padx=10, pady=(0, 10))

            g1 = ttk.Frame(settings)
            g1.pack(fill="x", pady=2)
            ttk.Label(g1, text="Direction:").pack(side="left")
            ttk.Combobox(g1, textvariable=self.var_direction, values=DIRECTION_CHOICES, state="readonly", width=22).pack(side="left", padx=(4, 14))
            ttk.Label(g1, text="Brush Radius (px):").pack(side="left")
            ttk.Spinbox(g1, from_=1.0, to=40.0, increment=0.5, textvariable=self.var_radius, width=7).pack(side="left", padx=(4, 14))
            ttk.Label(g1, text="Easing:").pack(side="left")
            ttk.Combobox(g1, textvariable=self.var_easing, values=EASING_CHOICES, state="readonly", width=14).pack(side="left", padx=(4, 14))
            ttk.Label(g1, text="End Hold (%):").pack(side="left")
            ttk.Spinbox(g1, from_=0.0, to=80.0, increment=1.0, textvariable=self.var_end_hold, width=6).pack(side="left", padx=(4, 0))

            g2 = ttk.Frame(settings)
            g2.pack(fill="x", pady=(6, 2))
            ttk.Checkbutton(g2, text="Glowing Pen-Tip", variable=self.var_pen_enabled).pack(side="left", padx=(0, 14))
            ttk.Label(g2, text="Style:").pack(side="left")
            ttk.Combobox(g2, textvariable=self.var_pen_style, values=PEN_TIP_STYLES, state="readonly", width=26).pack(side="left", padx=(4, 14))
            ttk.Label(g2, text="Color:").pack(side="left")
            ttk.Entry(g2, textvariable=self.var_pen_color, width=10).pack(side="left", padx=(4, 4))
            ttk.Button(g2, text="Pick...", command=self._pick_color).pack(side="left", padx=(0, 14))
            ttk.Label(g2, text="Glow (px):").pack(side="left")
            ttk.Spinbox(g2, from_=1.0, to=40.0, increment=0.5, textvariable=self.var_pen_glow, width=6).pack(side="left", padx=(4, 0))

        def _pick_color(self) -> None:
            rgb, hex_c = colorchooser.askcolor(initialcolor=self.var_pen_color.get())
            if hex_c:
                self.var_pen_color.set(hex_c.upper())

        def _refresh_preview(self) -> None:
            try:
                cfg = self._current_config()
                style = StyleSpec(
                    name="InkFlow",
                    fontname=self.var_font.get(),
                    fontsize=float(self.var_fontsize.get()),
                    outline=float(self.var_bord.get()),
                    alignment=5,
                )
                rx, ry = int(self.var_res_x.get()), int(self.var_res_y.get())
                props = parse_line_properties(
                    f"{{\\an5\\pos({rx/2:.1f},{ry/2:.1f})}}{self.var_text.get()}",
                    style,
                    play_res_x=rx,
                    play_res_y=ry,
                )
                self._preview_data = extract_reveal_geometry(props, cfg, rx, ry)
                self._draw_preview_canvas()
            except Exception as exc:
                messagebox.showerror("Preview Error", str(exc))

        def _draw_preview_canvas(self) -> None:
            self.canvas.delete("all")
            pd = self._preview_data
            if pd is None:
                return
            cw = max(100, self.canvas.winfo_width())
            ch = max(100, self.canvas.winfo_height())
            x0, y0, x1, y1 = pd.bbox_ass
            bw = max(1.0, x1 - x0)
            bh = max(1.0, y1 - y0)
            pad = 28.0
            scale = min((cw - 2 * pad) / bw, (ch - 2 * pad) / bh)
            ox = (cw - bw * scale) / 2.0 - x0 * scale
            oy = (ch - bh * scale) / 2.0 - y0 * scale

            # Dimmed background glyph preview
            im = pd.text_image_rgba
            disp_w = max(1, int(round((im.width / pd.canvas_ss) * scale)))
            disp_h = max(1, int(round((im.height / pd.canvas_ss) * scale)))
            resized = im.resize((disp_w, disp_h), Image.Resampling.BILINEAR)
            alpha = resized.getchannel("A").point(lambda a: int(a * 0.28))
            dim = Image.new("RGBA", resized.size, (190, 205, 225, 0))
            dim.putalpha(alpha)
            self._preview_photo = ImageTk.PhotoImage(dim)
            px = pd.canvas_origin_ass[0] * scale + ox
            py = pd.canvas_origin_ass[1] * scale + oy
            self.canvas.create_image(px, py, anchor="nw", image=self._preview_photo)

            # Stroke order path up to scrubbed progress
            pct = max(0.0, min(100.0, float(self.var_progress.get()))) / 100.0
            table, total_arc = _build_arc_table(pd.segments)
            target = total_arc * apply_easing(pct, self.var_easing.get())
            last_pt: Optional[Tuple[float, float]] = None

            for s0, s1, p0, p1, _terr in table:
                if s0 >= target:
                    break
                frac = 1.0 if s1 <= target else max(0.0, min(1.0, (target - s0) / max(1e-6, s1 - s0)))
                qx = p0[0] + (p1[0] - p0[0]) * frac
                qy = p0[1] + (p1[1] - p0[1]) * frac
                t = s0 / max(1e-6, total_arc)
                # Cyan -> amber progression color
                r = int(60 + 195 * t)
                g = int(210 - 30 * t)
                b = int(255 - 165 * t)
                color = f"#{r:02x}{g:02x}{b:02x}"
                self.canvas.create_line(
                    p0[0] * scale + ox,
                    p0[1] * scale + oy,
                    qx * scale + ox,
                    qy * scale + oy,
                    fill=color,
                    width=max(2, int(round(pd.effective_radius * scale * 0.6))),
                    capstyle="round",
                )
                last_pt = (qx, qy)

            if last_pt is not None and self.var_pen_enabled.get():
                tx = last_pt[0] * scale + ox
                ty = last_pt[1] * scale + oy
                rad = max(4.0, float(self.var_pen_glow.get()) * scale * 0.7)
                self.canvas.create_oval(tx - rad, ty - rad, tx + rad, ty + rad, outline=self.var_pen_color.get(), width=2)
                self.canvas.create_oval(tx - 3, ty - 3, tx + 3, ty + 3, fill="#FFFFFF", outline="")

            self.lbl_info.config(text=f"{pd.direction.upper()} | {len(pd.segments)} strokes | {int(pct * 100)}%")

        def _export_single_ass(self) -> None:
            out = filedialog.asksaveasfilename(defaultextension=".ass", filetypes=[("ASS Subtitles", "*.ass")])
            if not out:
                return
            try:
                ns = argparse.Namespace(
                    text=self.var_text.get(),
                    output=out,
                    font=self.var_font.get(),
                    fontsize=float(self.var_fontsize.get()),
                    bord=float(self.var_bord.get()),
                    an=5,
                    bold=False,
                    italic=False,
                    pos_x=None,
                    pos_y=None,
                    play_res_x=int(self.var_res_x.get()),
                    play_res_y=int(self.var_res_y.get()),
                    duration=float(self.var_duration.get()),
                    fps=float(self.var_fps.get()),
                    direction=self.var_direction.get(),
                    radius=float(self.var_radius.get()),
                    easing=self.var_easing.get(),
                    end_hold=float(self.var_end_hold.get()),
                    no_pen_tip=not bool(self.var_pen_enabled.get()),
                    pen_tip_style=self.var_pen_style.get(),
                    pen_tip_color=self.var_pen_color.get(),
                    pen_tip_glow_size=float(self.var_pen_glow.get()),
                    simplify=DEFAULT_SIMPLIFY_TOLERANCE,
                )
                run_single_line_cli(ns)
                messagebox.showinfo("Export Complete", f"Saved ASS reveal to:\n{out}")
            except Exception as exc:
                messagebox.showerror("Export Error", str(exc))

        def _run_batch(self) -> None:
            inp = self.var_batch_in.get().strip()
            out = self.var_batch_out.get().strip()
            if not inp or not out:
                messagebox.showwarning("Missing Paths", "Please choose both input and output .ass files.")
                return
            try:
                run_batch_ass(inp, out, self._current_config(), style_filter=self.var_batch_styles.get().strip() or None)
                messagebox.showinfo("Batch Complete", f"Saved processed ASS to:\n{out}")
            except Exception as exc:
                messagebox.showerror("Batch Error", str(exc))

    app = InkFlowApp()
    app.mainloop()
    return 0


# =============================================================================
# CLI Entry Point
# =============================================================================


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ass_handwriting_reveal.py",
        description="Generate realistic frame-by-frame ASS handwriting/calligraphy reveal effects "
        "for Arabic (RTL cursive) and Latin (LTR) text.",
    )
    parser.add_argument("--gui", action="store_true", help="Launch standalone Tkinter GUI.")
    parser.add_argument("--job-json", help="Input UTF-8 job JSON file (Aegisub worker mode).")
    parser.add_argument("--out-json", help="Output UTF-8 result JSON file (Aegisub worker mode).")
    parser.add_argument("-i", "--input", help="Input .ass file for batch processing.")
    parser.add_argument("-o", "--output", help="Output .ass file path.")
    parser.add_argument("--style", help="Comma-separated style names to process in batch mode.")
    parser.add_argument("--text", help="Single-line UTF-8 text to generate reveal for.")
    parser.add_argument("--font", default="DejaVu Sans", help="Font family name (default: DejaVu Sans).")
    parser.add_argument("--fontsize", type=float, default=96.0, help="Font size in ASS units (default: 96).")
    parser.add_argument("--bord", type=float, default=2.0, help="Outline border width (default: 2.0).")
    parser.add_argument("--an", type=int, default=5, choices=range(1, 10), help="ASS alignment 1-9 (default: 5).")
    parser.add_argument("--bold", action="store_true", help="Use bold font variant.")
    parser.add_argument("--italic", action="store_true", help="Use italic font variant.")
    parser.add_argument("--pos-x", type=float, default=None, help="Explicit \\pos X coordinate.")
    parser.add_argument("--pos-y", type=float, default=None, help="Explicit \\pos Y coordinate.")
    parser.add_argument("--play-res-x", type=int, default=1920, help="PlayResX (default: 1920).")
    parser.add_argument("--play-res-y", type=int, default=1080, help="PlayResY (default: 1080).")
    parser.add_argument("--duration", type=float, default=3.0, help="Duration in seconds for --text mode.")
    parser.add_argument("--fps", type=float, default=DEFAULT_FALLBACK_FPS, help="FPS (default: 23.976).")
    parser.add_argument("--direction", default=DEFAULT_DIRECTION, help="Auto-Detect / Arabic (RTL Cursive) / Latin (LTR).")
    parser.add_argument("--radius", type=float, default=DEFAULT_BRUSH_RADIUS, help="Brush tip radius in px (default: 6.0).")
    parser.add_argument("--easing", default=DEFAULT_EASING, help="Linear / Ease-In-Out / Ease-Out.")
    parser.add_argument("--end-hold", type=float, default=DEFAULT_END_HOLD_PCT, help="End hold percentage (default: 15.0).")
    parser.add_argument("--no-pen-tip", action="store_true", help="Disable glowing pen-tip \\p1 marker.")
    parser.add_argument("--pen-tip-style", default=DEFAULT_PEN_TIP_STYLE, help="2-Layer Glow (Halo + Core) / Single Dot.")
    parser.add_argument("--pen-tip-color", default=DEFAULT_PEN_TIP_COLOR, help="Pen-tip hex color (default: #FFF8DC).")
    parser.add_argument("--pen-tip-glow-size", type=float, default=DEFAULT_PEN_TIP_GLOW_SIZE, help="Pen-tip glow size in px.")
    parser.add_argument("--simplify", type=float, default=DEFAULT_SIMPLIFY_TOLERANCE, help="Shapely simplify tolerance (default: 0.8).")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    effective_argv = list(sys.argv[1:]) if argv is None else list(argv)
    parser = build_arg_parser()
    args = parser.parse_args(effective_argv)

    # No CLI args -> launch GUI
    if len(effective_argv) == 0 or args.gui:
        return launch_gui()

    if args.job_json:
        if not args.out_json:
            parser.error("--job-json requires --out-json")
        return run_job_json(args.job_json, args.out_json)

    if args.text is not None:
        return run_single_line_cli(args)

    if args.input:
        if not args.output:
            parser.error("--input requires --output")
        cfg = RevealConfig(
            direction=args.direction,
            brush_radius=args.radius,
            easing=args.easing,
            end_hold_pct=args.end_hold,
            pen_tip_enabled=not args.no_pen_tip,
            pen_tip_style=args.pen_tip_style,
            pen_tip_color=args.pen_tip_color,
            pen_tip_glow_size=args.pen_tip_glow_size,
            simplify_tolerance=args.simplify,
            fallback_fps=args.fps,
        )
        return run_batch_ass(args.input, args.output, cfg, style_filter=args.style)

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
