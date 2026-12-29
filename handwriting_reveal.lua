--[[
aegisub-inkflow: handwriting_reveal.lua
---------------------------------------
Aegisub Automation 4 Lua macro wrapping ass_handwriting_reveal.py to generate
realistic frame-by-frame handwriting / calligraphy reveal effects in ASS format
for both Arabic (RTL cursive) and Latin (LTR) text.

Features:
- Self-contained RFC-8259 UTF-8 JSON codec (zero external Lua dependencies)
- Cross-platform config persistence:
    Windows:     %APPDATA%\aegisub\config\aegisub-inkflow.json
    Linux/macOS: ~/.config/aegisub/config/aegisub-inkflow.json
- Native Aegisub dialog with Script Path + "Browse..." (*.py), Direction,
  Brush Radius, Easing Curve, End Hold %, and 1-layer / 2-layer glowing Pen-Tip
- Batches all selected lines using exact VFR-aware frame intervals
  (aegisub.frame_from_ms / aegisub.ms_from_frame) with 23.976 FPS fallback
- UTF-8 temp JSON IPC to avoid Windows codepage and shell-quoting bugs
- Inserts generated frame lines directly above each original line and comments
  out the original guide line
]]

script_name = "InkFlow: Handwriting Reveal"
script_description = "Generate frame-by-frame handwriting/calligraphy \\clip reveal for Arabic (RTL) and Latin (LTR) text"
script_author = "aegisub-inkflow"
script_version = "1.0.0"

-- =============================================================================
-- Platform Helpers
-- =============================================================================

local IS_WINDOWS = (package.config:sub(1, 1) == "\\")
local PATH_SEP = IS_WINDOWS and "\\" or "/"

local DEFAULT_CONFIG = {
    script_path = "",
    python_exe = "",
    direction = "Auto-Detect",
    brush_radius = 6.0,
    pen_tip_enabled = true,
    pen_tip_style = "2-Layer Glow (Halo + Core)",
    pen_tip_color = "#FFF8DC",
    pen_tip_glow_size = 8.0,
    easing = "Ease-In-Out",
    end_hold_pct = 15.0,
    fallback_fps = 23.976,
}

local DIRECTION_ITEMS = {
    "Auto-Detect",
    "Arabic (RTL Cursive)",
    "Latin (LTR)",
}

local EASING_ITEMS = {
    "Linear",
    "Ease-In-Out",
    "Ease-Out",
}

local PEN_TIP_STYLE_ITEMS = {
    "2-Layer Glow (Halo + Core)",
    "Single Dot",
}

local function deepcopy_defaults()
    local copy = {}
    for k, v in pairs(DEFAULT_CONFIG) do
        copy[k] = v
    end
    return copy
end

local function file_exists(path)
    if not path or path == "" then return false end
    local f = io.open(path, "rb")
    if f then
        f:close()
        return true
    end
    return false
end

local function dirname(path)
    if not path or path == "" then return "" end
    local norm = path:gsub("\\", "/")
    local dir = norm:match("^(.*)/[^/]+$")
    if not dir then return "" end
    if IS_WINDOWS then
        return dir:gsub("/", "\\")
    end
    return dir
end

local function join_path(a, b)
    if not a or a == "" then return b end
    if not b or b == "" then return a end
    local last = a:sub(-1)
    if last == "/" or last == "\\" then
        return a .. b
    end
    return a .. PATH_SEP .. b
end

local function shell_quote(s)
    s = tostring(s or "")
    if IS_WINDOWS then
        return '"' .. s:gsub('"', '""') .. '"'
    else
        return "'" .. s:gsub("'", "'\\''") .. "'"
    end
end

local function get_config_dir(override_os)
    local is_win = IS_WINDOWS
    if override_os ~= nil then
        is_win = (override_os == "windows")
    end
    if is_win then
        local appdata = os.getenv("APPDATA")
        if not appdata or appdata == "" then
            appdata = os.getenv("USERPROFILE") or "."
            return appdata .. "\\AppData\\Roaming\\aegisub\\config"
        end
        return appdata .. "\\aegisub\\config"
    else
        local xdg = os.getenv("XDG_CONFIG_HOME")
        if xdg and xdg ~= "" then
            return xdg .. "/aegisub/config"
        end
        local home = os.getenv("HOME") or "."
        return home .. "/.config/aegisub/config"
    end
end

local function get_config_path(override_os)
    local dir = get_config_dir(override_os)
    local sep = (override_os == "windows" or (override_os == nil and IS_WINDOWS)) and "\\" or "/"
    return dir .. sep .. "aegisub-inkflow.json"
end

local function ensure_dir(dir)
    if not dir or dir == "" then return end
    if IS_WINDOWS then
        os.execute('mkdir "' .. dir:gsub('"', '') .. '" 2>NUL')
    else
        os.execute("mkdir -p " .. shell_quote(dir) .. " >/dev/null 2>&1")
    end
end

-- =============================================================================
-- Embedded Pure-Lua RFC-8259 UTF-8 JSON Codec
-- =============================================================================

local function utf8_from_codepoint(cp)
    if cp <= 0x7F then
        return string.char(cp)
    elseif cp <= 0x7FF then
        return string.char(
            0xC0 + math.floor(cp / 0x40),
            0x80 + (cp % 0x40)
        )
    elseif cp <= 0xFFFF then
        return string.char(
            0xE0 + math.floor(cp / 0x1000),
            0x80 + (math.floor(cp / 0x40) % 0x40),
            0x80 + (cp % 0x40)
        )
    elseif cp <= 0x10FFFF then
        return string.char(
            0xF0 + math.floor(cp / 0x40000),
            0x80 + (math.floor(cp / 0x1000) % 0x40),
            0x80 + (math.floor(cp / 0x40) % 0x40),
            0x80 + (cp % 0x40)
        )
    end
    return "?"
end

local function json_escape_string(s)
    s = tostring(s)
    s = s:gsub("\\", "\\\\")
    s = s:gsub('"', '\\"')
    s = s:gsub("\b", "\\b")
    s = s:gsub("\f", "\\f")
    s = s:gsub("\n", "\\n")
    s = s:gsub("\r", "\\r")
    s = s:gsub("\t", "\\t")
    s = s:gsub("[%z\1-\31]", function(c)
        return string.format("\\u%04x", string.byte(c))
    end)
    return '"' .. s .. '"'
end

local function is_json_array(t)
    local count = 0
    local max_idx = 0
    for k, _ in pairs(t) do
        if type(k) ~= "number" or k < 1 or math.floor(k) ~= k then
            return false, 0
        end
        count = count + 1
        if k > max_idx then max_idx = k end
    end
    if count == 0 then
        return false, 0
    end
    return max_idx == count, max_idx
end

local function json_encode(val, indent, depth)
    depth = depth or 0
    local tv = type(val)
    if val == nil then
        return "null"
    elseif tv == "boolean" then
        return val and "true" or "false"
    elseif tv == "number" then
        if val ~= val or val == math.huge or val == -math.huge then
            return "0"
        end
        if math.floor(val) == val and math.abs(val) < 2^52 then
            return string.format("%d", val)
        end
        return string.format("%.6g", val)
    elseif tv == "string" then
        return json_escape_string(val)
    elseif tv == "table" then
        local is_arr, arr_len = is_json_array(val)
        local pad_in = indent and string.rep(" ", (depth + 1) * indent) or ""
        local pad_out = indent and string.rep(" ", depth * indent) or ""
        local nl = indent and "\n" or ""
        local sep = indent and ": " or ":"

        if is_arr then
            local parts = {}
            for i = 1, arr_len do
                parts[i] = pad_in .. json_encode(val[i], indent, depth + 1)
            end
            return "[" .. nl .. table.concat(parts, "," .. nl) .. nl .. pad_out .. "]"
        else
            local keys = {}
            for k in pairs(val) do
                table.insert(keys, tostring(k))
            end
            table.sort(keys)
            if #keys == 0 then return "{}" end
            local parts = {}
            for _, k in ipairs(keys) do
                local raw_v = val[k]
                if raw_v ~= nil then
                    table.insert(parts, pad_in .. json_escape_string(k) .. sep .. json_encode(raw_v, indent, depth + 1))
                end
            end
            return "{" .. nl .. table.concat(parts, "," .. nl) .. nl .. pad_out .. "}"
        end
    end
    return "null"
end

local function json_decode(str)
    if type(str) ~= "string" then
        return nil, "JSON input must be a string"
    end
    local pos = 1
    local len = #str

    local function skip_ws()
        while pos <= len do
            local b = str:byte(pos)
            if b == 32 or b == 9 or b == 10 or b == 13 then
                pos = pos + 1
            else
                break
            end
        end
    end

    local parse_value

    local function parse_string()
        if str:byte(pos) ~= 34 then return nil, "Expected '\"' at " .. pos end
        pos = pos + 1
        local out = {}
        while pos <= len do
            local b = str:byte(pos)
            if b == 34 then
                pos = pos + 1
                return table.concat(out)
            elseif b == 92 then
                pos = pos + 1
                if pos > len then return nil, "Unterminated escape" end
                local esc = str:sub(pos, pos)
                pos = pos + 1
                if esc == '"' or esc == "\\" or esc == "/" then
                    table.insert(out, esc)
                elseif esc == "b" then
                    table.insert(out, "\b")
                elseif esc == "f" then
                    table.insert(out, "\f")
                elseif esc == "n" then
                    table.insert(out, "\n")
                elseif esc == "r" then
                    table.insert(out, "\r")
                elseif esc == "t" then
                    table.insert(out, "\t")
                elseif esc == "u" then
                    local hex = str:sub(pos, pos + 3)
                    local cp = tonumber(hex, 16)
                    if not cp then return nil, "Invalid \\u escape at " .. pos end
                    pos = pos + 4
                    -- Handle UTF-16 surrogate pairs
                    if cp >= 0xD800 and cp <= 0xDBFF and str:sub(pos, pos + 1) == "\\u" then
                        local hex2 = str:sub(pos + 2, pos + 5)
                        local low = tonumber(hex2, 16)
                        if low and low >= 0xDC00 and low <= 0xDFFF then
                            cp = 0x10000 + (cp - 0xD800) * 0x400 + (low - 0xDC00)
                            pos = pos + 6
                        end
                    end
                    table.insert(out, utf8_from_codepoint(cp))
                else
                    table.insert(out, esc)
                end
            else
                local next_special = str:find('["\\]', pos)
                if next_special then
                    table.insert(out, str:sub(pos, next_special - 1))
                    pos = next_special
                else
                    return nil, "Unterminated string"
                end
            end
        end
        return nil, "Unterminated string"
    end

    local function parse_number()
        local start = pos
        local m = str:match("^-?%d+%.?%d*[eE]?[+-]?%d*", pos)
        if not m or #m == 0 then
            return nil, "Invalid number at " .. pos
        end
        local n = tonumber(m)
        if not n then return nil, "Bad number at " .. start end
        pos = pos + #m
        return n
    end

    local function parse_array()
        pos = pos + 1
        local arr = {}
        skip_ws()
        if str:sub(pos, pos) == "]" then
            pos = pos + 1
            return arr
        end
        local idx = 1
        while pos <= len do
            local v, err = parse_value()
            if err then return nil, err end
            arr[idx] = v
            idx = idx + 1
            skip_ws()
            local c = str:sub(pos, pos)
            if c == "]" then
                pos = pos + 1
                return arr
            elseif c == "," then
                pos = pos + 1
            else
                return nil, "Expected ',' or ']' at " .. pos
            end
        end
        return nil, "Unterminated array"
    end

    local function parse_object()
        pos = pos + 1
        local obj = {}
        skip_ws()
        if str:sub(pos, pos) == "}" then
            pos = pos + 1
            return obj
        end
        while pos <= len do
            skip_ws()
            local k, kerr = parse_string()
            if kerr then return nil, kerr end
            skip_ws()
            if str:sub(pos, pos) ~= ":" then
                return nil, "Expected ':' at " .. pos
            end
            pos = pos + 1
            local v, verr = parse_value()
            if verr then return nil, verr end
            obj[k] = v
            skip_ws()
            local c = str:sub(pos, pos)
            if c == "}" then
                pos = pos + 1
                return obj
            elseif c == "," then
                pos = pos + 1
            else
                return nil, "Expected ',' or '}' at " .. pos
            end
        end
        return nil, "Unterminated object"
    end

    parse_value = function()
        skip_ws()
        if pos > len then return nil, "Unexpected EOF" end
        local c = str:sub(pos, pos)
        if c == '"' then
            return parse_string()
        elseif c == "{" then
            return parse_object()
        elseif c == "[" then
            return parse_array()
        elseif c == "t" and str:sub(pos, pos + 3) == "true" then
            pos = pos + 4
            return true
        elseif c == "f" and str:sub(pos, pos + 4) == "false" then
            pos = pos + 5
            return false
        elseif c == "n" and str:sub(pos, pos + 3) == "null" then
            pos = pos + 4
            return nil
        else
            return parse_number()
        end
    end

    -- Strip UTF-8 BOM if present
    if str:sub(1, 3) == "\239\187\191" then
        pos = 4
    end
    local res, err = parse_value()
    if err then return nil, err end
    return res, nil
end

-- =============================================================================
-- Config Load / Save
-- =============================================================================

local function load_config()
    local cfg = deepcopy_defaults()
    local path = get_config_path()
    local f = io.open(path, "rb")
    if not f then
        return cfg
    end
    local content = f:read("*a")
    f:close()
    if content and content ~= "" then
        local decoded, err = json_decode(content)
        if not err and type(decoded) == "table" then
            for k, v in pairs(decoded) do
                if DEFAULT_CONFIG[k] ~= nil then
                    cfg[k] = v
                end
            end
        end
    end
    return cfg
end

local function save_config(cfg)
    local dir = get_config_dir()
    ensure_dir(dir)
    local path = get_config_path()
    local f, err = io.open(path, "wb")
    if not f then
        return false, "Could not write config file " .. path .. ": " .. tostring(err)
    end
    f:write(json_encode(cfg, 2) .. "\n")
    f:close()
    return true, path
end

-- =============================================================================
-- Color & Subtitle Metadata Helpers
-- =============================================================================

local function normalize_hex_color(c)
    if type(c) ~= "string" then return "#FFF8DC" end
    local s = c:gsub("^%s+", ""):gsub("%s+$", "")
    if s:match("^#[0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f]$") then
        return s:upper()
    end
    -- Aegisub color control may return "#RRGGBB" or "&HBBGGRR&"
    local bgr = s:match("^&[Hh]%x?%x?(%x%x%x%x%x%x)&?$")
    if bgr then
        local b = bgr:sub(1, 2)
        local g = bgr:sub(3, 4)
        local r = bgr:sub(5, 6)
        return ("#" .. r .. g .. b):upper()
    end
    return "#FFF8DC"
end

local function extract_script_info(subs)
    local play_res_x = 1920
    local play_res_y = 1080
    local styles = {}
    for i = 1, #subs do
        local line = subs[i]
        if line.class == "info" then
            if line.key == "PlayResX" then
                play_res_x = tonumber(line.value) or play_res_x
            elseif line.key == "PlayResY" then
                play_res_y = tonumber(line.value) or play_res_y
            end
        elseif line.class == "style" then
            styles[line.name] = {
                name = line.name,
                fontname = line.fontname or "DejaVu Sans",
                fontsize = tonumber(line.fontsize) or 72,
                primary_colour = line.color1 or "&H00FFFFFF",
                secondary_colour = line.color2 or "&H000000FF",
                outline_colour = line.color3 or "&H00000000",
                back_colour = line.color4 or "&H00000000",
                bold = line.bold and -1 or 0,
                italic = line.italic and -1 or 0,
                underline = line.underline and -1 or 0,
                strikeout = line.strikeout and -1 or 0,
                scale_x = tonumber(line.scale_x) or 100,
                scale_y = tonumber(line.scale_y) or 100,
                spacing = tonumber(line.spacing) or 0,
                angle = tonumber(line.angle) or 0,
                border_style = tonumber(line.border_style) or 1,
                outline = tonumber(line.outline) or 2,
                shadow = tonumber(line.shadow) or 1,
                alignment = tonumber(line.align) or 2,
                margin_l = tonumber(line.margin_l) or 10,
                margin_r = tonumber(line.margin_r) or 10,
                margin_v = tonumber(line.margin_t or line.margin_v) or 10,
                encoding = tonumber(line.encoding) or 1,
            }
        end
    end
    return play_res_x, play_res_y, styles
end

local function get_frame_intervals(start_ms, end_ms, fallback_fps)
    local frames = {}
    if aegisub.frame_from_ms and aegisub.ms_from_frame then
        local f0 = aegisub.frame_from_ms(start_ms)
        local f1 = aegisub.frame_from_ms(end_ms)
        if f0 and f1 and f1 > f0 then
            for f = f0, f1 - 1 do
                local fs = aegisub.ms_from_frame(f)
                local fe = aegisub.ms_from_frame(f + 1)
                if fs and fe then
                    local cs = math.max(start_ms, math.floor(fs + 0.5))
                    local ce = math.min(end_ms, math.floor(fe + 0.5))
                    if ce > cs then
                        table.insert(frames, { start_ms = cs, end_ms = ce })
                    end
                end
            end
        end
    end

    if #frames == 0 then
        local fps = tonumber(fallback_fps) or 23.976
        if fps < 1 then fps = 23.976 end
        local dur = math.max(1, end_ms - start_ms)
        local frame_dur = 1000.0 / fps
        local n = math.max(1, math.ceil(dur / frame_dur))
        for i = 0, n - 1 do
            local cs = start_ms + math.floor(i * frame_dur + 0.5)
            local ce = (i == n - 1) and end_ms or math.min(end_ms, start_ms + math.floor((i + 1) * frame_dur + 0.5))
            if ce > cs then
                table.insert(frames, { start_ms = cs, end_ms = ce })
            end
        end
    end
    return frames
end

-- =============================================================================
-- Python Interpreter Detection & Worker Execution
-- =============================================================================

local function resolve_python_exe(cfg)
    if cfg.python_exe and cfg.python_exe ~= "" then
        return cfg.python_exe
    end
    local script_dir = dirname(cfg.script_path)
    if script_dir ~= "" then
        local candidates
        if IS_WINDOWS then
            candidates = {
                join_path(script_dir, ".venv\\Scripts\\python.exe"),
                join_path(script_dir, "venv\\Scripts\\python.exe"),
            }
        else
            candidates = {
                join_path(script_dir, ".venv/bin/python"),
                join_path(script_dir, "venv/bin/python"),
            }
        end
        for _, cand in ipairs(candidates) do
            if file_exists(cand) then
                return cand
            end
        end
    end
    return IS_WINDOWS and "python" or "python3"
end

local _tmp_counter = 0

local function make_temp_path(suffix)
    _tmp_counter = _tmp_counter + 1
    local stamp = tostring(os.time()) .. "_" .. tostring(_tmp_counter) .. "_" .. tostring(math.random(100000, 999999))
    if IS_WINDOWS then
        local tmpdir = os.getenv("TEMP") or os.getenv("TMP") or "."
        tmpdir = tmpdir:gsub("[/\\]+$", "")
        return tmpdir .. "\\inkflow_" .. stamp .. tostring(suffix or "")
    end
    local tmpdir = os.getenv("TMPDIR") or "/tmp"
    tmpdir = tmpdir:gsub("/+$", "")
    return tmpdir .. "/inkflow_" .. stamp .. tostring(suffix or "")
end

local function is_python_script(path)
    if not path or path == "" then return false end
    return path:lower():match("%.pyw?$") ~= nil
end

local function build_worker_command(cfg, job_path, out_path, override_os)
    local is_win = IS_WINDOWS
    if override_os ~= nil then
        is_win = (override_os == "windows")
    end
    local function q(s)
        s = tostring(s or "")
        if is_win then
            return '"' .. s:gsub('"', '""') .. '"'
        else
            return "'" .. s:gsub("'", "'\\''") .. "'"
        end
    end

    local use_python = is_python_script(cfg.script_path)
    if is_win then
        if use_python then
            local py_exe = resolve_python_exe(cfg)
            return '""' .. tostring(py_exe):gsub('"', '""') .. '" '
                .. q(cfg.script_path)
                .. ' --job-json ' .. q(job_path)
                .. ' --out-json ' .. q(out_path)
                .. ' 2>&1"'
        else
            return '""' .. tostring(cfg.script_path):gsub('"', '""') .. '" '
                .. '--job-json ' .. q(job_path)
                .. ' --out-json ' .. q(out_path)
                .. ' 2>&1"'
        end
    else
        if use_python then
            local py_exe = resolve_python_exe(cfg)
            return q(py_exe) .. " "
                .. q(cfg.script_path)
                .. " --job-json " .. q(job_path)
                .. " --out-json " .. q(out_path)
                .. " 2>&1"
        else
            return q(cfg.script_path)
                .. " --job-json " .. q(job_path)
                .. " --out-json " .. q(out_path)
                .. " 2>&1"
        end
    end
end

local function run_python_worker(cfg, job_table)
    local job_path = make_temp_path("_inkflow_job.json")
    local out_path = make_temp_path("_inkflow_out.json")

    local jf, jerr = io.open(job_path, "wb")
    if not jf then
        return nil, "Failed to create temp job JSON: " .. tostring(jerr)
    end
    jf:write(json_encode(job_table))
    jf:close()

    local cmd = build_worker_command(cfg, job_path, out_path)

    local pipe = io.popen(cmd, "r")
    local stdout_text = ""
    if pipe then
        stdout_text = pipe:read("*a") or ""
        pipe:close()
    end

    local out_file = io.open(out_path, "rb")
    local out_json = nil
    if out_file then
        out_json = out_file:read("*a")
        out_file:close()
    end

    os.remove(job_path)
    os.remove(out_path)

    if not out_json or out_json == "" then
        return nil, "InkFlow worker failed to produce output.\nCommand: " .. cmd .. "\nOutput:\n" .. stdout_text
    end

    local decoded, derr = json_decode(out_json)
    if derr or type(decoded) ~= "table" then
        return nil, "Failed to parse InkFlow worker JSON: " .. tostring(derr) .. "\nOutput:\n" .. stdout_text
    end
    if not decoded.ok then
        local msg = tostring(decoded.error or "Unknown worker error")
        return nil, "InkFlow worker error: " .. msg
    end

    return decoded, nil
end

-- =============================================================================
-- Dialog Builder & Main Macro Loop
-- =============================================================================

local function build_dialog_layout(cfg)
    return {
        { class = "label", x = 0, y = 0, width = 1, height = 1, label = "Script / Binary:" },
        { class = "edit", name = "script_path", x = 1, y = 0, width = 4, height = 1, value = cfg.script_path or "" },

        { class = "label", x = 0, y = 1, width = 1, height = 1, label = "Script Direction:" },
        { class = "dropdown", name = "direction", x = 1, y = 1, width = 2, height = 1, items = DIRECTION_ITEMS, value = cfg.direction or "Auto-Detect" },
        { class = "label", x = 3, y = 1, width = 1, height = 1, label = "Brush Radius (px):" },
        { class = "floatedit", name = "brush_radius", x = 4, y = 1, width = 1, height = 1, min = 0.5, max = 50.0, value = tonumber(cfg.brush_radius) or 6.0 },

        { class = "label", x = 0, y = 2, width = 1, height = 1, label = "Easing Curve:" },
        { class = "dropdown", name = "easing", x = 1, y = 2, width = 2, height = 1, items = EASING_ITEMS, value = cfg.easing or "Ease-In-Out" },
        { class = "label", x = 3, y = 2, width = 1, height = 1, label = "End Hold (%):" },
        { class = "floatedit", name = "end_hold_pct", x = 4, y = 2, width = 1, height = 1, min = 0.0, max = 90.0, value = tonumber(cfg.end_hold_pct) or 15.0 },

        { class = "checkbox", name = "pen_tip_enabled", x = 0, y = 3, width = 5, height = 1, label = "Add glowing pen-tip marker at active stroke coordinate", value = (cfg.pen_tip_enabled ~= false) },

        { class = "label", x = 0, y = 4, width = 1, height = 1, label = "Pen-Tip Style:" },
        { class = "dropdown", name = "pen_tip_style", x = 1, y = 4, width = 2, height = 1, items = PEN_TIP_STYLE_ITEMS, value = cfg.pen_tip_style or "2-Layer Glow (Halo + Core)" },
        { class = "label", x = 3, y = 4, width = 1, height = 1, label = "Glow Size (px):" },
        { class = "floatedit", name = "pen_tip_glow_size", x = 4, y = 4, width = 1, height = 1, min = 1.0, max = 50.0, value = tonumber(cfg.pen_tip_glow_size) or 8.0 },

        { class = "label", x = 0, y = 5, width = 1, height = 1, label = "Pen-Tip Color:" },
        { class = "color", name = "pen_tip_color", x = 1, y = 5, width = 1, height = 1, value = normalize_hex_color(cfg.pen_tip_color or "#FFF8DC") },
    }
end

local function apply_result_to_cfg(cfg, res)
    if type(res) ~= "table" then return cfg end
    cfg.script_path = tostring(res.script_path or cfg.script_path or "")
    cfg.direction = tostring(res.direction or cfg.direction)
    cfg.brush_radius = tonumber(res.brush_radius) or cfg.brush_radius
    cfg.easing = tostring(res.easing or cfg.easing)
    cfg.end_hold_pct = tonumber(res.end_hold_pct) or cfg.end_hold_pct
    cfg.pen_tip_enabled = (res.pen_tip_enabled == true)
    cfg.pen_tip_style = tostring(res.pen_tip_style or cfg.pen_tip_style)
    cfg.pen_tip_color = normalize_hex_color(res.pen_tip_color or cfg.pen_tip_color)
    cfg.pen_tip_glow_size = tonumber(res.pen_tip_glow_size) or cfg.pen_tip_glow_size
    return cfg
end

local function show_error(msg)
    local text = tostring(msg or "Unknown error")
    if aegisub.log then
        aegisub.log("[InkFlow] %s\n", text)
    end
    aegisub.dialog.display(
        { { class = "textbox", name = "err_msg", x = 0, y = 0, width = 50, height = 8, text = text } },
        { "OK" }
    )
end

local function inkflow_macro(subs, sel)
    local cfg = load_config()
    local buttons = { "Apply", "Browse...", "Save & Close", "Cancel" }

    while true do
        local btn, res = aegisub.dialog.display(build_dialog_layout(cfg), buttons, { ok = "Apply", cancel = "Cancel" })

        if not btn or btn == "Cancel" then
            -- Preserve previously saved config on Cancel
            return
        end

        apply_result_to_cfg(cfg, res)

        if btn == "Browse..." then
            local start_dir = (cfg.script_path ~= "" and dirname(cfg.script_path)) or ""
            local filter = IS_WINDOWS
                and "InkFlow Binary / Python (*.exe;*.py)|*.exe;*.py|Executables (*.exe)|*.exe|Python scripts (*.py)|*.py|All files (*.*)|*.*"
                or "All files (*)|*|Python scripts (*.py)|*.py"
            local picked = aegisub.dialog.open(
                "Select ass_handwriting_reveal binary or ass_handwriting_reveal.py",
                start_dir,
                "",
                filter,
                false,
                true
            )
            if picked and picked ~= "" then
                cfg.script_path = picked
            end
            save_config(cfg)
            -- Loop back to re-open dialog with updated path
        elseif btn == "Save & Close" then
            save_config(cfg)
            return
        elseif btn == "Apply" then
            save_config(cfg)
            if not cfg.script_path or cfg.script_path == "" or not file_exists(cfg.script_path) then
                show_error("Please select a valid path to the ass_handwriting_reveal binary or ass_handwriting_reveal.py using Browse...")
                -- Return to dialog so user can pick the file
            else
                break
            end
        end
    end

    -- Collect valid selected dialogue lines
    local play_res_x, play_res_y, styles = extract_script_info(subs)
    local job_lines = {}
    for _, idx in ipairs(sel) do
        local line = subs[idx]
        if line and line.class == "dialogue" and not line.comment then
            local st = styles[line.style] or styles["Default"] or {
                name = line.style or "Default",
                fontname = "DejaVu Sans",
                fontsize = 72,
                primary_colour = "&H00FFFFFF",
                outline_colour = "&H00000000",
                bold = 0,
                italic = 0,
                scale_x = 100,
                scale_y = 100,
                spacing = 0,
                angle = 0,
                outline = 2,
                shadow = 1,
                alignment = 2,
                margin_l = 10,
                margin_r = 10,
                margin_v = 10,
            }
            table.insert(job_lines, {
                index = idx,
                layer = line.layer or 0,
                start_ms = line.start_time or 0,
                end_ms = line.end_time or 2000,
                style_name = line.style or "Default",
                actor = line.actor or "",
                margin_l = line.margin_l or 0,
                margin_r = line.margin_r or 0,
                margin_v = line.margin_t or line.margin_v or 0,
                effect = line.effect or "",
                text = line.text or "",
                style = st,
                frames = get_frame_intervals(line.start_time or 0, line.end_time or 2000, cfg.fallback_fps),
            })
        end
    end

    if #job_lines == 0 then
        show_error("No active (uncommented) dialogue lines selected.")
        return
    end

    if aegisub.progress and aegisub.progress.title then
        aegisub.progress.title("InkFlow: Generating handwriting reveal...")
    end

    local job_table = {
        play_res_x = play_res_x,
        play_res_y = play_res_y,
        config = cfg,
        lines = job_lines,
    }

    local payload, err = run_python_worker(cfg, job_table)
    if err then
        show_error(err)
        return
    end

    -- Group generated events by original line index and insert in reverse index order
    table.sort(payload.results, function(a, b)
        return (tonumber(a.index) or 0) > (tonumber(b.index) or 0)
    end)

    for _, item in ipairs(payload.results) do
        local orig_idx = math.floor(tonumber(item.index) or 0)
        local orig_line = orig_idx > 0 and subs[orig_idx] or nil
        if orig_line then
            -- Comment out original guide line
            orig_line.comment = true
            subs[orig_idx] = orig_line

            -- Insert generated events directly above original line (preserving order)
            local evs = item.events or {}
            for k = #evs, 1, -1 do
                local ev = evs[k]
                local new_line = {}
                for fk, fv in pairs(orig_line) do
                    if fk == "raw" then
                        -- Skip raw so Aegisub regenerates it from structured fields
                    elseif fk == "extra" and type(fv) == "table" then
                        local ec = {}
                        for ek, e_v in pairs(fv) do ec[ek] = e_v end
                        new_line[fk] = ec
                    else
                        new_line[fk] = fv
                    end
                end
                local st_ms = math.max(0, math.floor(tonumber(ev.start_ms) or orig_line.start_time or 0))
                local en_ms = math.max(st_ms, math.floor(tonumber(ev.end_ms) or orig_line.end_time or 0))
                local mv = math.max(0, math.floor(tonumber(ev.margin_v) or 0))
                new_line.class = "dialogue"
                new_line.section = "[Events]"
                new_line.comment = (ev.event_type == "Comment")
                new_line.layer = math.max(0, math.floor(tonumber(ev.layer) or orig_line.layer or 0))
                new_line.start_time = st_ms
                new_line.end_time = en_ms
                new_line.style = tostring(ev.style or orig_line.style or "Default")
                new_line.actor = tostring(ev.name or orig_line.actor or "")
                new_line.margin_l = math.max(0, math.floor(tonumber(ev.margin_l) or 0))
                new_line.margin_r = math.max(0, math.floor(tonumber(ev.margin_r) or 0))
                new_line.margin_t = mv
                new_line.margin_b = mv
                new_line.effect = tostring(ev.effect or "")
                new_line.text = tostring(ev.text or "")
                subs.insert(orig_idx, new_line)
            end
        end
    end

    if aegisub.set_undo_point then
        aegisub.set_undo_point(script_name)
    end
end

aegisub.register_macro(script_name, script_description, inkflow_macro)

-- Export internals for automated LuaJIT unit/integration tests
if _G.INKFLOW_TEST_MODE then
    _G.INKFLOW = {
        json_encode = json_encode,
        json_decode = json_decode,
        get_config_dir = get_config_dir,
        get_config_path = get_config_path,
        load_config = load_config,
        save_config = save_config,
        normalize_hex_color = normalize_hex_color,
        extract_script_info = extract_script_info,
        get_frame_intervals = get_frame_intervals,
        resolve_python_exe = resolve_python_exe,
        is_python_script = is_python_script,
        build_worker_command = build_worker_command,
        run_python_worker = run_python_worker,
        build_dialog_layout = build_dialog_layout,
        inkflow_macro = inkflow_macro,
    }
end
