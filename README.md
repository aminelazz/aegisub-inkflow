# aegisub-inkflow

Realistic frame-by-frame handwriting and calligraphy reveal effect generator in ASS format for both **Arabic (RTL cursive + harakat)** and **Latin (LTR)** text.

Includes:
- **`ass_handwriting_reveal.py`** — Single self-contained Python CLI, Aegisub worker, and standalone Tkinter GUI.
- **`handwriting_reveal.lua`** — Self-contained Aegisub Automation 4 Lua wrapper with cross-platform JSON config persistence (`aegisub-inkflow.json`) and native GUI dialog.

---

## Features

- **libass/VSFilter Metric Calibration**: Reads `OS/2` (`usWinAscent` / `usWinDescent`) and `head.unitsPerEm` via `fontTools` so Pillow's rendering aligns accurately with Aegisub/libass.
- **Accurate Arabic & Latin Shaping**: Uses Pillow + `libraqm`/HarfBuzz for proper Arabic cursive ligatures and diacritics, with automatic fallback to `arabic-reshaper` + `python-bidi` when `libraqm` is unavailable.
- **Connected-Component Separation & Topological Skeletons**: Uses OpenCV (`cv2.connectedComponentsWithStats`) to separate main cursive word bodies from floating dots/diacritics (`nuqat`, `hamza`, `tashkeel`, Latin `i`/`j` dots) and `scikit-image` (`skeletonize`) to extract 1-px stroke centerlines.
- **Directional Momentum-Walk Ordering**:
  - **Arabic (RTL)**: Right-to-left body sorting, starting from the rightmost tip, curving smoothly around loops (`م`, `ه`, `ع`, `و`), and scheduling `nuqat`/harakat right after the host stroke passes their X-coordinate.
  - **Latin (LTR)**: Left-to-right body sorting, top-to-bottom / left-to-right momentum walk, scheduling `i`/`j` dots and accents right after their host stem.
- **Smooth Incremental `\clip` Compilation**: Uses incremental Shapely rounded capsule unions with `simplify(0.8)` and consistent polygon orientation (`orient(poly, sign=1.0)`) so loop interiors render accurately in libass. Auto-expands clip radius by `min(bord, 4.0)` so outlines are not clipped mid-stroke.
- **Optional Glowing Pen-Tip (`\p1`)**: Supports both **2-Layer Glow (Halo + Core)** (`Layer + 1` / `Layer + 2`) and **Single Dot** (`Layer + 1`) tracking the active stroke nib.
- **End Hold**: Emits a single crisp unclipped Dialogue line for the final hold window (default `15%`).
- **Cross-Platform UTF-8 IPC**: Lua and Python communicate via temporary UTF-8 JSON files to avoid Windows codepage and shell-quoting bugs with Arabic text.

---

## Installation

### Option A: Prebuilt Release (No Python Required)

1. Download the archive for your platform from **GitHub Releases**:
   - **Windows (x64):** `aegisub-inkflow-vX.X.X-windows-x64.zip` (`ass_handwriting_reveal.exe`, `handwriting_reveal.lua`, `README.md`)
   - **Linux (x64):** `aegisub-inkflow-vX.X.X-linux-x64.zip` (`ass_handwriting_reveal`, `handwriting_reveal.lua`, `README.md`)
2. Copy `handwriting_reveal.lua` into Aegisub's `automation/autoload/` directory (see paths below).
3. Extract `ass_handwriting_reveal.exe` (Windows) or `ass_handwriting_reveal` (Linux; run `chmod +x ass_handwriting_reveal` if needed) anywhere on your machine.
4. Launch **Automation → InkFlow: Handwriting Reveal**, click **Browse...**, and select the executable. `handwriting_reveal.lua` detects compiled binaries automatically and runs them directly without Python.

### Option B: Run from Python Source

Python 3.10+ is recommended.

```bash
pip install -r requirements.txt
```

> **Note on `libraqm` (Arabic cursive shaping):**
> - **Linux (Debian/Ubuntu):** `sudo apt-get install libraqm0 libharfbuzz0b libfribidi0` (usually already bundled with Pillow wheels).
> - **Windows/macOS:** Official Pillow wheels typically include `libraqm`; verify with:
>   ```bash
>   python3 -c "from PIL import features; print('raqm:', features.check('raqm'))"
>   ```
>   If `raqm` is `False`, `aegisub-inkflow` automatically falls back to `arabic-reshaper` + `python-bidi`.

### Aegisub Automation 4 Autoload Folder

Copy `handwriting_reveal.lua` into Aegisub's `automation/autoload/` directory:
- **Windows:** `%APPDATA%\Aegisub\automation\autoload\handwriting_reveal.lua`
- **Linux:** `~/.aegisub/automation/autoload/handwriting_reveal.lua`
- **macOS:** `~/Library/Application Support/Aegisub/automation/autoload/handwriting_reveal.lua`

Restart Aegisub (or use **Automation → Automation... → Rescan Autoload Dir**).

---

## Using in Aegisub

1. Select one or more dialogue lines in Aegisub.
2. Run **Automation → InkFlow: Handwriting Reveal**.
3. On first run, click **Browse...** to locate `ass_handwriting_reveal(.exe)` or `ass_handwriting_reveal.py`. The path is persisted automatically.
4. Configure the dialog options:
   - **Script / Binary**: Path to compiled `ass_handwriting_reveal(.exe)` or `ass_handwriting_reveal.py` (with **Browse...** button).
   - **Script Direction**: `Auto-Detect` / `Arabic (RTL Cursive)` / `Latin (LTR)`.
   - **Brush Radius (px)**: Default `6.0` (auto-expanded by `min(bord, 4.0)` for outlines).
   - **Easing Curve**: `Linear` / `Ease-In-Out` / `Ease-Out`.
   - **End Hold (%)**: Default `15.0%` (holds full unclipped text).
   - **Add glowing pen-tip marker at active stroke coordinate**: Toggle `\p1` active nib.
   - **Pen-Tip Style**: `2-Layer Glow (Halo + Core)` / `Single Dot`.
   - **Pen-Tip Color**: Native color picker (default `#FFF8DC`).
   - **Glow Size (px)**: Default `8.0`.
5. Buttons:
   - **Apply**: Saves config, runs the worker (binary directly or `.py` via Python), inserts generated frame lines directly above each selected line, and comments out each original guide line.
   - **Browse...**: Opens native file picker (`*.exe` / `*.py` on Windows, all files / `*.py` on Linux/macOS), persists selection, and returns to the dialog.
   - **Save & Close**: Persists current settings without running.
   - **Cancel**: Closes dialog without overwriting saved settings.

### Automated GitHub Releases

Pushing a tag matching `vX.X.X` or `X.X.X` triggers `.github/workflows/release.yml`, which runs tests, builds single-file Windows (`--noconsole`) and Linux (`ubuntu-22.04`) binaries via PyInstaller, smoke-tests both, and publishes **`Aegisub InkFlow v{VERSION}`** with both platform `.zip` archives:

```bash
git tag v1.0.0
git push origin v1.0.0
```

### Cross-Platform Config File (`aegisub-inkflow.json`)

- **Windows:** `%APPDATA%\aegisub\config\aegisub-inkflow.json`
- **Linux / macOS:** `~/.config/aegisub/config/aegisub-inkflow.json`

```json
{
  "script_path": "/path/to/ass_handwriting_reveal.py",
  "python_exe": "",
  "direction": "Auto-Detect",
  "brush_radius": 6.0,
  "pen_tip_enabled": true,
  "pen_tip_style": "2-Layer Glow (Halo + Core)",
  "pen_tip_color": "#FFF8DC",
  "pen_tip_glow_size": 8.0,
  "easing": "Ease-In-Out",
  "end_hold_pct": 15.0,
  "fallback_fps": 23.976
}
```

Set `python_exe` manually in `aegisub-inkflow.json` if you want to override automatic Python detection (`python_exe` → sibling `.venv`/`venv` next to `ass_handwriting_reveal.py` → `python3`/`python`).

---

## Standalone CLI & GUI Usage

### Launch Tkinter GUI (Single-Line Generator + Batch `.ass` + Live Stroke Preview)
```bash
python3 ass_handwriting_reveal.py --gui
# or simply:
python3 ass_handwriting_reveal.py
```

### Quick Single-Line CLI
```bash
# Arabic (RTL cursive)
python3 ass_handwriting_reveal.py \
  --text "بسم الله الرحمن الرحيم" \
  --font "Amiri" --fontsize 120 --duration 3.0 \
  --output arabic_reveal.ass

# Latin (LTR)
python3 ass_handwriting_reveal.py \
  --text "InkFlow Calligraphy" \
  --font "DejaVu Sans" --fontsize 110 --duration 2.5 \
  --output latin_reveal.ass
```

### Batch `.ass` CLI
```bash
python3 ass_handwriting_reveal.py --input subs.ass --output subs_inkflow.ass --style Default
```

---

## Verification & Tests

```bash
# Python unit, integration & ffmpeg/libass visual rendering tests
pytest -v tests/test_inkflow.py

# LuaJIT Automation 4 mock integration tests
luajit tests/test_lua_wrapper.lua
```
