"""
Automated unit, integration, and real ffmpeg/libass visual rendering tests
for aegisub-inkflow (ass_handwriting_reveal.py).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import numpy as np
from PIL import Image, features as pil_features
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import ass_handwriting_reveal as inkflow  # noqa: E402


# -----------------------------------------------------------------------------
# Basic Helpers, Color, Direction & ASS Tag Parsing
# -----------------------------------------------------------------------------


def test_raqm_available():
    assert pil_features.check("raqm") is True


def test_direction_detection():
    assert inkflow.detect_direction("بسم الله الرحمن الرحيم") == "rtl"
    assert inkflow.detect_direction("InkFlow Handwriting") == "ltr"
    assert inkflow.detect_direction("Hello", "Arabic (RTL Cursive)") == "rtl"
    assert inkflow.detect_direction("مرحبا", "Latin (LTR)") == "ltr"


def test_color_and_time_helpers():
    assert inkflow.hex_to_ass_bgr("#FFF8DC") == "&HDCF8FF&"
    assert inkflow.hex_to_ass_bgr("#112233") == "&H332211&"
    assert inkflow.ms_to_ass_time(0) == "0:00:00.00"
    assert inkflow.ms_to_ass_time(65430) == "0:01:05.43"
    assert inkflow.ass_time_to_ms("0:01:05.43") == 65430


def test_parse_line_properties_and_pos_fallback():
    style = inkflow.StyleSpec(
        name="Arabic",
        fontname="Amiri",
        fontsize=96,
        alignment=2,
        margin_l=40,
        margin_r=40,
        margin_v=60,
        outline=3.0,
    )
    # No \pos -> falls back to PlayRes + margins + \an2
    p = inkflow.parse_line_properties("{\\b1\\fsp2}مرحبا", style, play_res_x=1920, play_res_y=1080)
    assert not p.has_pos
    assert p.pos_x == pytest.approx(960.0)
    assert p.pos_y == pytest.approx(1020.0)
    assert p.bold is True
    assert p.spacing == pytest.approx(2.0)

    # Explicit \pos + \fn + \fs + \an5 + \bord
    p2 = inkflow.parse_line_properties(
        "{\\an5\\pos(640,360)\\fnDejaVu Sans\\fs80\\bord5\\fscx110\\fscy90}Line1\\NLine2",
        style,
        play_res_x=1280,
        play_res_y=720,
    )
    assert p2.has_pos
    assert (p2.pos_x, p2.pos_y) == (640.0, 360.0)
    assert p2.alignment == 5
    assert p2.fontname == "DejaVu Sans"
    assert p2.fontsize == 80.0
    assert p2.bord == 5.0
    assert p2.scale_x == 110.0 and p2.scale_y == 90.0
    assert p2.raw_lines == ["Line1", "Line2"]


def test_inject_and_strip_clip():
    src = r"{\an5\pos(960,540)\b1}Hello"
    injected = inkflow.inject_clip_tag(src, r"\clip(m 0 0 l 10 0 10 10)")
    assert r"\an5\pos(960,540)\b1" in injected
    assert r"\clip(m 0 0 l 10 0 10 10)" in injected
    assert injected.endswith("Hello")
    assert inkflow.strip_clip_tags(injected) == src


# -----------------------------------------------------------------------------
# Font Lookup & libass Metric Calibration
# -----------------------------------------------------------------------------


def test_font_resolution_and_libass_metrics():
    amiri = inkflow.resolve_font("Amiri")
    assert "amiri" in amiri.path.lower() or "amiri" in amiri.family.lower()
    em, asc, desc = amiri.metrics_for_fontsize(120.0)
    assert em > 0
    assert (asc + desc) == pytest.approx(120.0, rel=1e-4)

    dejavu = inkflow.resolve_font("DejaVu Sans")
    assert os.path.isfile(dejavu.path)
    em2, asc2, desc2 = dejavu.metrics_for_fontsize(96.0)
    assert em2 > 0
    assert (asc2 + desc2) == pytest.approx(96.0, rel=1e-4)


# -----------------------------------------------------------------------------
# Connected Components, Skeletons & Directional Ordering (RTL & LTR)
# -----------------------------------------------------------------------------


def test_arabic_rtl_ordering_and_floating_dots():
    style = inkflow.StyleSpec(name="Ar", fontname="Amiri", fontsize=120, alignment=5, outline=2.0)
    props = inkflow.parse_line_properties(r"{\an5\pos(960,540)}شمس وقمر", style)
    cfg = inkflow.RevealConfig(direction="Auto-Detect", brush_radius=6.0)
    pd = inkflow.extract_reveal_geometry(props, cfg, 1920, 1080)

    assert pd.direction == "rtl"
    assert len(pd.segments) > 0
    main_segs = [s for s in pd.segments if not s.is_floating]
    float_segs = [s for s in pd.segments if s.is_floating]
    assert len(main_segs) >= 2
    assert len(float_segs) >= 1, "Expected floating nuqat on شمس وقمر"

    # First main stroke should be clearly to the right of the last main stroke (RTL)
    first_x = main_segs[0].points[0][0]
    last_x = main_segs[-1].points[-1][0]
    assert first_x > last_x


def test_arabic_loop_word_produces_smooth_skeleton():
    style = inkflow.StyleSpec(name="Ar", fontname="Amiri", fontsize=130, alignment=5)
    props = inkflow.parse_line_properties(r"{\an5\pos(960,540)}مهموم", style)
    cfg = inkflow.RevealConfig(direction="Arabic (RTL Cursive)", brush_radius=6.0)
    pd = inkflow.extract_reveal_geometry(props, cfg, 1920, 1080)
    assert pd.direction == "rtl"
    assert sum(len(s.points) for s in pd.segments) >= 20


def test_latin_ltr_ordering_and_dots():
    style = inkflow.StyleSpec(name="Lat", fontname="DejaVu Sans", fontsize=100, alignment=5)
    props = inkflow.parse_line_properties(r"{\an5\pos(960,540)}InkFlow i j t!", style)
    cfg = inkflow.RevealConfig(direction="Auto-Detect", brush_radius=6.0)
    pd = inkflow.extract_reveal_geometry(props, cfg, 1920, 1080)

    assert pd.direction == "ltr"
    main_segs = [s for s in pd.segments if not s.is_floating]
    float_segs = [s for s in pd.segments if s.is_floating]
    assert len(main_segs) >= 4
    assert len(float_segs) >= 2, "Expected floating dots on i, j, !"

    # First main stroke should be clearly left of last main stroke (LTR)
    assert main_segs[0].points[0][0] < main_segs[-1].points[-1][0]


# -----------------------------------------------------------------------------
# Clip Compilation, End Hold, \bord Expansion & Pen-Tip Layers
# -----------------------------------------------------------------------------


def test_compile_line_events_2layer_glow_and_end_hold():
    style = inkflow.StyleSpec(name="Lat", fontname="DejaVu Sans", fontsize=96, alignment=5, outline=3.0)
    job = inkflow.LineJob(
        layer=0,
        start_ms=0,
        end_ms=2000,
        style_name="Lat",
        text=r"{\an5\pos(960,540)}InkFlow",
        style=style,
    )
    cfg = inkflow.RevealConfig(
        direction="Latin (LTR)",
        brush_radius=6.0,
        easing="Ease-In-Out",
        end_hold_pct=15.0,
        pen_tip_enabled=True,
        pen_tip_style="2-Layer Glow (Halo + Core)",
        pen_tip_color="#FFF8DC",
        pen_tip_glow_size=8.0,
    )
    events, pd = inkflow.compile_line_events(job, cfg, 1920, 1080)
    assert pd.effective_radius == pytest.approx(9.0)  # 6.0 + min(3.0, 4.0)

    layer0 = [e for e in events if e.layer == 0]
    layer1 = [e for e in events if e.layer == 1]
    layer2 = [e for e in events if e.layer == 2]

    assert len(layer0) >= 10
    assert len(layer1) == len(layer0) - 1  # halo on reveal frames only
    assert len(layer2) == len(layer0) - 1  # core on reveal frames only
    # Last event on layer 0 should be unclipped End Hold
    assert r"\clip(" not in layer0[-1].text
    # Earlier events should contain \clip(m ...)
    assert r"\clip(m " in layer0[0].text
    # Pen-tip uses \p1 vector drawing
    assert r"\p1" in layer1[0].text and r"\p0" in layer1[0].text
    assert r"\p1" in layer2[0].text and r"\1c&HFFFFFF&" in layer2[0].text


def test_compile_line_events_single_dot_and_low_res_scale():
    style = inkflow.StyleSpec(name="Low", fontname="DejaVu Sans", fontsize=56, alignment=5, outline=1.0)
    job = inkflow.LineJob(
        layer=0,
        start_ms=0,
        end_ms=1000,
        style_name="Low",
        text=r"{\an5\pos(320,180)}Hi",
        style=style,
    )
    cfg = inkflow.RevealConfig(
        pen_tip_enabled=True,
        pen_tip_style="Single Dot",
        end_hold_pct=10.0,
    )
    events, _pd = inkflow.compile_line_events(job, cfg, 640, 360)
    layer0 = [e for e in events if e.layer == 0]
    layer1 = [e for e in events if e.layer == 1]
    layer2 = [e for e in events if e.layer == 2]
    assert len(layer1) == len(layer0) - 1
    assert len(layer2) == 0
    # PlayResY < 720 -> subpixel \clip(2,m ...)
    assert r"\clip(2,m " in layer0[0].text


# -----------------------------------------------------------------------------
# CLI Modes: --text, --input/--output, --job-json/--out-json
# -----------------------------------------------------------------------------


def test_cli_single_batch_and_job_json(tmp_path: Path):
    script = str(REPO_ROOT / "ass_handwriting_reveal.py")

    # 1. --text single-line
    single_out = tmp_path / "single.ass"
    proc = subprocess.run(
        [sys.executable, script, "--text", "InkFlow", "--font", "DejaVu Sans", "--duration", "1.0", "-o", str(single_out)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0
    txt = single_out.read_text(encoding="utf-8")
    assert "Dialogue:" in txt and "Comment:" in txt and r"\clip(m " in txt

    # 2. --input/--output batch
    batch_in = tmp_path / "in.ass"
    batch_out = tmp_path / "out.ass"
    batch_in.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1280\nPlayResY: 720\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,DejaVu Sans,72,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,5,10,10,10,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,{\\an5\\pos(640,360)}Test\n",
        encoding="utf-8",
    )
    subprocess.run(
        [sys.executable, script, "--input", str(batch_in), "--output", str(batch_out)],
        check=True,
    )
    bout = batch_out.read_text(encoding="utf-8")
    assert "Dialogue:" in bout and "Comment: 0,0:00:00.00,0:00:01.00,Default" in bout

    # 3. --job-json / --out-json worker mode (Arabic UTF-8)
    job_p = tmp_path / "job.json"
    out_p = tmp_path / "out.json"
    job_p.write_text(
        json.dumps(
            {
                "play_res_x": 1280,
                "play_res_y": 720,
                "config": {"direction": "Auto-Detect", "brush_radius": 6.0, "pen_tip_enabled": True},
                "lines": [
                    {
                        "index": 1,
                        "layer": 0,
                        "start_ms": 0,
                        "end_ms": 1200,
                        "style_name": "Ar",
                        "text": r"{\an5\pos(640,360)}بسم الله",
                        "style": {"name": "Ar", "fontname": "Amiri", "fontsize": 96, "alignment": 5, "outline": 2},
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    subprocess.run([sys.executable, script, "--job-json", str(job_p), "--out-json", str(out_p)], check=True)
    res = json.loads(out_p.read_text(encoding="utf-8"))
    assert res["ok"] is True
    assert res["results"][0]["direction"] == "rtl"
    assert len(res["results"][0]["events"]) > 10


# -----------------------------------------------------------------------------
# Real ffmpeg + libass Visual Frame Rendering Verification
# -----------------------------------------------------------------------------


def _render_ass_frame_png(ass_path: Path, timestamp_s: float, width: int, height: int, out_png: Path) -> np.ndarray:
    escaped = str(ass_path).replace("\\", "/").replace(":", r"\:")
    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=c=#111318:s={width}x{height}:d=4.0:r=24",
        "-vf",
        f"ass={escaped}",
        "-ss",
        f"{timestamp_s:.3f}",
        "-frames:v",
        "1",
        str(out_png),
    ]
    subprocess.run(cmd, check=True)
    arr = np.array(Image.open(out_png).convert("RGB"))
    # Return foreground brightness mask relative to dark #111318 background
    return arr


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_ffmpeg_libass_visual_progression_arabic_and_latin(tmp_path: Path):
    artifact_dir = Path("/tmp/inkflow_verify")
    artifact_dir.mkdir(parents=True, exist_ok=True)

    for label, text, font, fs, direction in [
        ("arabic", "بسم الله الرحمن الرحيم", "Amiri", 120, "rtl"),
        ("latin", "InkFlow Calligraphy", "DejaVu Sans", 92, "ltr"),
    ]:
        ass_path = tmp_path / f"{label}.ass"
        style = inkflow.StyleSpec(
            name="InkFlow",
            fontname=font,
            fontsize=fs,
            primary_colour="&H00FFFFFF",
            outline_colour="&H00000000",
            outline=2.0,
            shadow=0.0,
            alignment=5,
        )
        cfg = inkflow.RevealConfig(
            direction="Auto-Detect",
            brush_radius=7.0,
            easing="Linear",
            end_hold_pct=15.0,
            pen_tip_enabled=True,
            pen_tip_style="2-Layer Glow (Halo + Core)",
            pen_tip_color="#FFE89C",
            pen_tip_glow_size=10.0,
            fallback_fps=24.0,
        )
        job = inkflow.LineJob(
            layer=0,
            start_ms=0,
            end_ms=2500,
            style_name="InkFlow",
            text=rf"{{\an5\pos(640,360)}}{text}",
            style=style,
        )
        events, _pd = inkflow.compile_line_events(job, cfg, 1280, 720)
        doc = inkflow.build_default_ass_document(1280, 720, [style], events)
        ass_path.write_text(doc, encoding="utf-8")

        # Also render unclipped reference
        ref_ass = tmp_path / f"{label}_ref.ass"
        ref_doc = inkflow.build_default_ass_document(
            1280,
            720,
            [style],
            [inkflow.AssEvent("Dialogue", 0, 0, 2500, "InkFlow", "", 0, 0, 0, "", job.text)],
        )
        ref_ass.write_text(ref_doc, encoding="utf-8")

        times = [0.42, 1.05, 1.70, 2.35]  # ~20%, 50%, 80% of reveal + End Hold 100%
        counts = []
        mean_xs = []
        for pct, ts in zip([20, 50, 80, 100], times):
            png = artifact_dir / f"{label}_{pct:03d}.png"
            rgb = _render_ass_frame_png(ass_path, ts, 1280, 720, png)
            fg = rgb.max(axis=2) > 90
            ys, xs = np.nonzero(fg)
            counts.append(int(fg.sum()))
            mean_xs.append(float(xs.mean()) if len(xs) else 640.0)

        # Monotonic pixel growth across 20% -> 50% -> 80% -> 100%
        assert counts[0] > 50, f"{label} 20% frame unexpectedly empty: {counts}"
        assert counts[1] > counts[0], f"{label} did not grow 20%->50%: {counts}"
        assert counts[2] > counts[1], f"{label} did not grow 50%->80%: {counts}"
        assert counts[3] >= counts[2] * 0.90, f"{label} 100% dropped unexpectedly: {counts}"

        # Directional progression check on centroid X
        if direction == "rtl":
            assert mean_xs[0] > mean_xs[3], f"Arabic should start right-of-center: {mean_xs}"
        else:
            assert mean_xs[0] < mean_xs[3], f"Latin should start left-of-center: {mean_xs}"

        # Compare 80% reveal frame coverage against unclipped reference to verify alignment
        ref_png = artifact_dir / f"{label}_ref.png"
        ref_rgb = _render_ass_frame_png(ref_ass, 1.0, 1280, 720, ref_png)
        ref_fg = ref_rgb.max(axis=2) > 90
        rgb_100 = np.array(Image.open(artifact_dir / f"{label}_100.png").convert("RGB"))
        fg_100 = rgb_100.max(axis=2) > 90
        overlap = int((ref_fg & fg_100).sum())
        assert overlap == int(ref_fg.sum()), f"{label} 100% End Hold must match unclipped reference"

        # Verify 80% frame covers the majority of the unclipped reference glyphs (tight clip alignment!)
        rgb_80 = np.array(Image.open(artifact_dir / f"{label}_080.png").convert("RGB"))
        fg_80 = rgb_80.max(axis=2) > 90
        cov_80 = int((ref_fg & fg_80).sum()) / max(1, int(ref_fg.sum()))
        assert cov_80 >= 0.65, f"{label} 80% clip alignment coverage too low: {cov_80:.2f}"


# -----------------------------------------------------------------------------
# Frozen / Windows --noconsole Safety Tests
# -----------------------------------------------------------------------------


def test_log_warn_handles_none_stderr(monkeypatch):
    monkeypatch.setattr(sys, "stderr", None)
    # Must not raise under Windows --noconsole where sys.stderr is None
    inkflow._log_warn("test warning message")


def test_run_job_json_writes_structured_error(tmp_path: Path):
    bad_job = tmp_path / "bad_job.json"
    out_p = tmp_path / "err_out.json"
    bad_job.write_text("{not valid json", encoding="utf-8")

    rc = inkflow.run_job_json(str(bad_job), str(out_p))
    assert rc == 1
    payload = json.loads(out_p.read_text(encoding="utf-8"))
    assert payload["ok"] is False
    assert "JSONDecodeError" in payload["error"]


def test_main_no_args_routes_to_gui(monkeypatch):
    called = []
    monkeypatch.setattr(inkflow, "launch_gui", lambda: (called.append(True) or 0))
    assert inkflow.main([]) == 0
    assert called == [True]


# -----------------------------------------------------------------------------
# Pen-Tip Centering & Exclusive Voronoi Territory Regression Tests
# -----------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_p1_pen_tip_centered_in_libass(tmp_path: Path):
    st = inkflow.StyleSpec(name="S", fontname="DejaVu Sans", fontsize=72, outline=0, shadow=0, alignment=5)
    for radius in (4, 12):
        path_str = inkflow._make_circle_p1_path(radius)
        ass_p = tmp_path / f"tip_r{radius}.ass"
        png_p = tmp_path / f"tip_r{radius}.png"
        ev = inkflow.AssEvent(
            "Dialogue", 0, 0, 1000, "S", "", 0, 0, 0, "",
            rf"{{\an5\pos(640,360)\bord0\shad0\1c&HFFFFFF&\p1}}{path_str}{{\p0}}",
        )
        ass_p.write_text(inkflow.build_default_ass_document(1280, 720, [st], [ev]), encoding="utf-8")
        rgb = _render_ass_frame_png(ass_p, 0.5, 1280, 720, png_p)
        ys, xs = np.nonzero(rgb.max(axis=2) > 128)
        assert len(xs) > 0
        assert abs(float(xs.mean()) - 640.0) <= 1.0, f"r={radius} x-center drifted: {xs.mean():.2f}"
        assert abs(float(ys.mean()) - 360.0) <= 1.0, f"r={radius} y-center drifted: {ys.mean():.2f}"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_voronoi_mask_prevents_neighbour_syllable_bleed(tmp_path: Path):
    style = inkflow.StyleSpec(name="Ar", fontname="Amiri", fontsize=120, outline=2.0, shadow=0.0, alignment=5)
    # Deliberately wide brush_radius=14.0 that would bleed into adjacent glyphs without Voronoi masking
    cfg = inkflow.RevealConfig(
        direction="Arabic (RTL Cursive)",
        brush_radius=14.0,
        easing="Linear",
        end_hold_pct=0.0,
        pen_tip_enabled=False,
        fallback_fps=24.0,
    )
    job = inkflow.LineJob(
        layer=0,
        start_ms=0,
        end_ms=1000,
        style_name="Ar",
        text=r"{\an5\pos(640,360)}بسم الله",
        style=style,
    )
    events, pd = inkflow.compile_line_events(job, cfg, 1280, 720)
    assert len(events) >= 10
    # At the very first frame (only rightmost tip of بسم started), leftmost word (الله) must have ZERO revealed pixels
    first_ass = tmp_path / "first_frame.ass"
    ref_ass = tmp_path / "ref_frame.ass"
    first_ass.write_text(inkflow.build_default_ass_document(1280, 720, [style], [events[0]]), encoding="utf-8")
    ref_ass.write_text(
        inkflow.build_default_ass_document(
            1280, 720, [style],
            [inkflow.AssEvent("Dialogue", 0, 0, 1000, "Ar", "", 0, 0, 0, "", job.text)],
        ),
        encoding="utf-8",
    )
    rgb_first = _render_ass_frame_png(first_ass, 0.01, 1280, 720, tmp_path / "first.png")
    rgb_ref = _render_ass_frame_png(ref_ass, 0.5, 1280, 720, tmp_path / "ref.png")
    fg_first = rgb_first.max(axis=2) > 90
    fg_ref = rgb_ref.max(axis=2) > 90
    ys_r, xs_r = np.nonzero(fg_ref)
    mid_x = int(round((xs_r.min() + xs_r.max()) / 2.0))
    # Left half (الله) must have zero pixels revealed at frame 0
    assert int(fg_first[:, :mid_x].sum()) == 0, "Early RTL frame bled into neighbouring left word!"
    # Right half (بسم) must have pixels revealed at frame 0
    assert int(fg_first[:, mid_x:].sum()) > 0

    # Also verify every segment carries an exclusive non-empty Voronoi territory
    assert all(seg.territory is not None and not seg.territory.is_empty for seg in pd.segments)


# -----------------------------------------------------------------------------
# Multi-Name Font Extraction, Scoring & Resolved Font Diagnostics
# -----------------------------------------------------------------------------


def test_read_font_metrics_and_names_returns_variants():
    amiri = inkflow.resolve_font("Amiri")
    fam, all_names, upem, asc, desc, _b, _it = inkflow._read_font_metrics_and_names(amiri.path, amiri.index)
    assert "amiri" in fam.lower()
    assert upem > 0 and (asc + desc) > 0
    norms = {inkflow._normalize_family(n) for n in all_names}
    assert "amiri" in norms
    assert len(all_names) >= 2


def test_score_font_candidate_accuracy():
    t_bold = inkflow._normalize_family("Amiri Bold")
    s_exact = inkflow._score_font_candidate(t_bold, ["Amiri", "Amiri Bold"], True, False, True, False, 700)
    s_reg = inkflow._score_font_candidate(t_bold, ["Amiri", "Amiri Regular"], False, False, True, False, 400)
    s_bad = inkflow._score_font_candidate(t_bold, ["Arial", "Arial Bold"], True, False, True, False, 700)
    assert s_exact > s_reg
    assert s_bad < 0

    # Regular weight preference when bold is not requested
    t_fam = inkflow._normalize_family("Amiri")
    s_reg_pref = inkflow._score_font_candidate(t_fam, ["Amiri"], False, False, False, False, 400)
    s_bold_non = inkflow._score_font_candidate(t_fam, ["Amiri"], True, False, False, False, 700)
    assert s_reg_pref > s_bold_non

    # Arabic Unicode font name match
    t_ar = inkflow._normalize_family("خط عربي")
    assert inkflow._score_font_candidate(t_ar, ["خط عربي"], False, False, False, False, 400) >= 100


def test_run_job_json_reports_resolved_font(tmp_path: Path):
    job_p = tmp_path / "job.json"
    out_p = tmp_path / "out.json"
    job_p.write_text(
        json.dumps(
            {
                "play_res_x": 1280,
                "play_res_y": 720,
                "config": {"direction": "Auto-Detect", "brush_radius": 6.0, "pen_tip_enabled": False},
                "lines": [
                    {
                        "index": 1,
                        "layer": 0,
                        "start_ms": 0,
                        "end_ms": 500,
                        "style_name": "Ar",
                        "text": r"{\an5\pos(640,360)}بسم الله",
                        "style": {"name": "Ar", "fontname": "Amiri", "fontsize": 96, "alignment": 5, "outline": 2},
                    },
                    {
                        "index": 2,
                        "layer": 0,
                        "start_ms": 500,
                        "end_ms": 1000,
                        "style_name": "Lat",
                        "text": r"{\an5\pos(640,360)}InkFlow",
                        "style": {"name": "Lat", "fontname": "DejaVu Sans", "fontsize": 84, "alignment": 5, "outline": 2},
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert inkflow.run_job_json(str(job_p), str(out_p)) == 0
    res = json.loads(out_p.read_text(encoding="utf-8"))
    assert res["ok"] is True
    assert "amiri" in res["results"][0]["resolved_font"].lower()
    assert "dejavu" in res["results"][1]["resolved_font"].lower()



