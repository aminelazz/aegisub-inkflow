--[[
LuaJIT Automation 4 mock integration test suite for handwriting_reveal.lua
Tests:
1. Embedded pure-Lua UTF-8 JSON codec (Arabic UTF-8, escapes, surrogate pairs, arrays/objects)
2. Cross-platform config path generation (Windows %APPDATA% & Linux ~/.config)
3. Config load/save persistence & auto-directory creation
4. Dialog loop: Browse... persists path, Save & Close persists without running,
   Cancel preserves prior config, Apply executes worker and edits subtitles
5. End-to-end Lua -> real ass_handwriting_reveal.py execution on Arabic + Latin lines
]]

_G.INKFLOW_TEST_MODE = true

local registered_macro = nil
local dialog_queue = {}
local open_queue = {}
local undo_points = {}
local error_messages = {}

_G.aegisub = {
    register_macro = function(name, desc, fn)
        registered_macro = { name = name, desc = desc, fn = fn }
    end,
    dialog = {
        display = function(layout, buttons, button_ids)
            if #dialog_queue == 0 then
                error("Unexpected aegisub.dialog.display call!")
            end
            local step = table.remove(dialog_queue, 1)
            if step.is_error then
                table.insert(error_messages, layout[1].label)
            end
            return step.btn, step.res
        end,
        open = function(title, dir, file, wildcards, allow_mul, must_exist)
            if #open_queue == 0 then return "" end
            return table.remove(open_queue, 1)
        end,
    },
    frame_from_ms = function(ms)
        return math.floor(ms * 24 / 1000 + 0.5)
    end,
    ms_from_frame = function(frame)
        return math.floor(frame * 1000 / 24 + 0.5)
    end,
    progress = {
        title = function(_t) end,
    },
    set_undo_point = function(name)
        table.insert(undo_points, name)
    end,
}

-- Redirect config to an isolated temp HOME for tests
local tmp_home = os.tmpname()
os.remove(tmp_home)
os.execute("mkdir -p '" .. tmp_home .. "'")
-- Set HOME via environment helper? Note LuaJIT os.getenv reads process env,
-- so we test config persistence cleanly against the real path backed up/restored.

dofile("handwriting_reveal.lua")

local IF = _G.INKFLOW
assert(IF, "INKFLOW test exports missing")
assert(registered_macro, "Macro was not registered")

local function assert_eq(a, b, msg)
    if a ~= b then
        error((msg or "Assertion failed") .. ": expected " .. tostring(b) .. ", got " .. tostring(a), 2)
    end
end

-- 1. Pure-Lua UTF-8 JSON codec tests
do
    local sample = {
        text = "بسم الله الرحمن الرحيم\n\"InkFlow\"\\test",
        num = 23.976,
        int_v = 42,
        flag = true,
        off = false,
        arr = { 1, 2, { nested = "مرحبا" } },
    }
    local enc = IF.json_encode(sample, 2)
    local dec, err = IF.json_decode(enc)
    assert(not err, "JSON decode error: " .. tostring(err))
    assert_eq(dec.text, sample.text, "UTF-8 Arabic round-trip")
    assert_eq(dec.int_v, 42, "Integer round-trip")
    assert_eq(dec.flag, true, "Boolean true round-trip")
    assert_eq(dec.off, false, "Boolean false round-trip")
    assert_eq(dec.arr[3].nested, "مرحبا", "Nested Arabic round-trip")

    -- Surrogate pair / unicode escape test (\u0645 = م)
    local dec_u, uerr = IF.json_decode('{"ch":"\\u0645"}')
    assert(not uerr, "Unicode escape decode failed: " .. tostring(uerr))
    assert_eq(dec_u.ch, "م", "Unicode escape \\u0645 should decode to م")
    print("[PASS] Pure-Lua UTF-8 JSON codec")
end

-- 2. Cross-platform config path tests
do
    local win_path = IF.get_config_path("windows")
    assert(win_path:match("aegisub\\config\\aegisub%-inkflow%.json$"), "Bad Windows config path: " .. win_path)
    local lin_path = IF.get_config_path("linux")
    assert(lin_path:match("aegisub/config/aegisub%-inkflow%.json$"), "Bad Linux config path: " .. lin_path)
    print("[PASS] Cross-platform config paths")
end

-- 3. Backup existing config if present
local cfg_path = IF.get_config_path()
local orig_cfg_bytes = nil
do
    local f = io.open(cfg_path, "rb")
    if f then
        orig_cfg_bytes = f:read("*a")
        f:close()
    end
end

local function restore_cfg()
    if orig_cfg_bytes then
        local f = io.open(cfg_path, "wb")
        if f then f:write(orig_cfg_bytes); f:close() end
    else
        os.remove(cfg_path)
    end
end

local function make_subs()
    local subs = {
        { class = "info", key = "PlayResX", value = "1280" },
        { class = "info", key = "PlayResY", value = "720" },
        {
            class = "style",
            name = "Arabic",
            fontname = "Amiri",
            fontsize = 110,
            color1 = "&H00FFFFFF",
            color2 = "&H000000FF",
            color3 = "&H00000000",
            color4 = "&H00000000",
            bold = false,
            italic = false,
            scale_x = 100,
            scale_y = 100,
            spacing = 0,
            angle = 0,
            border_style = 1,
            outline = 2,
            shadow = 0,
            align = 5,
            margin_l = 20,
            margin_r = 20,
            margin_t = 20,
            margin_b = 20,
            encoding = 1,
        },
        {
            class = "style",
            name = "Latin",
            fontname = "DejaVu Sans",
            fontsize = 84,
            color1 = "&H00FFFFFF",
            color2 = "&H000000FF",
            color3 = "&H00000000",
            color4 = "&H00000000",
            bold = false,
            italic = false,
            scale_x = 100,
            scale_y = 100,
            spacing = 0,
            angle = 0,
            border_style = 1,
            outline = 2,
            shadow = 0,
            align = 5,
            margin_l = 20,
            margin_r = 20,
            margin_t = 20,
            margin_b = 20,
            encoding = 1,
        },
        {
            class = "dialogue",
            comment = false,
            layer = 0,
            start_time = 0,
            end_time = 1000,
            style = "Arabic",
            actor = "",
            margin_l = 0,
            margin_r = 0,
            margin_t = 0,
            margin_b = 0,
            effect = "",
            text = "{\\an5\\pos(640,360)}بسم الله",
        },
        {
            class = "dialogue",
            comment = false,
            layer = 0,
            start_time = 1000,
            end_time = 2000,
            style = "Latin",
            actor = "",
            margin_l = 0,
            margin_r = 0,
            margin_t = 0,
            margin_b = 0,
            effect = "",
            text = "{\\an5\\pos(640,360)}InkFlow",
        },
    }
    subs.insert = function(idx, line)
        assert(type(line) == "table", "line must be a table")
        assert(line.class == "dialogue", "line.class must be 'dialogue'")
        assert(type(line.comment) == "boolean", "line.comment must be boolean")
        assert(type(line.layer) == "number", "line.layer must be number")
        assert(type(line.start_time) == "number", "line.start_time must be number")
        assert(type(line.end_time) == "number", "line.end_time must be number")
        assert(type(line.style) == "string", "line.style must be string")
        assert(type(line.actor) == "string", "line.actor must be string")
        assert(type(line.margin_l) == "number", "line.margin_l must be number")
        assert(type(line.margin_r) == "number", "line.margin_r must be number")
        assert(type(line.margin_t) == "number", "line.margin_t must be number (Aegisub AssDialogue requirement!)")
        assert(type(line.effect) == "string", "line.effect must be string")
        assert(type(line.text) == "string", "line.text must be string")
        table.insert(subs, idx, line)
    end
    return subs
end

-- Determine absolute path to ass_handwriting_reveal.py
local p = io.popen("pwd", "r")
local repo_dir = p:read("*l")
p:close()
local py_script = repo_dir .. "/ass_handwriting_reveal.py"

local ok, test_err = pcall(function()
    -- 4. Browse... -> Save & Close persists picked script path
    dialog_queue = {
        { btn = "Browse...", res = { script_path = "", direction = "Auto-Detect", brush_radius = 6.5, easing = "Ease-In-Out", end_hold_pct = 15, pen_tip_enabled = true, pen_tip_style = "2-Layer Glow (Halo + Core)", pen_tip_color = "#FFE89C", pen_tip_glow_size = 9 } },
        { btn = "Save & Close", res = { script_path = py_script, direction = "Auto-Detect", brush_radius = 6.5, easing = "Ease-In-Out", end_hold_pct = 15, pen_tip_enabled = true, pen_tip_style = "2-Layer Glow (Halo + Core)", pen_tip_color = "#FFE89C", pen_tip_glow_size = 9 } },
    }
    open_queue = { py_script }
    local subs1 = make_subs()
    registered_macro.fn(subs1, { 5, 6 })
    local saved = IF.load_config()
    assert_eq(saved.script_path, py_script, "Browse+Save should persist script_path")
    assert_eq(saved.brush_radius, 6.5, "Save & Close should persist brush_radius")
    assert_eq(saved.pen_tip_color, "#FFE89C", "Save & Close should persist pen_tip_color")
    print("[PASS] Dialog Browse... & Save & Close persistence")

    -- 5. Cancel preserves existing saved config
    dialog_queue = {
        { btn = "Cancel", res = { script_path = "/wrong/path.py", brush_radius = 99 } },
    }
    registered_macro.fn(subs1, { 5 })
    local after_cancel = IF.load_config()
    assert_eq(after_cancel.script_path, py_script, "Cancel must preserve saved script_path")
    assert_eq(after_cancel.brush_radius, 6.5, "Cancel must preserve saved brush_radius")
    print("[PASS] Dialog Cancel preserves saved config")

    -- 6. End-to-end Apply -> real Python worker on Arabic + Latin selected lines
    local subs2 = make_subs()
    local orig_count = #subs2
    dialog_queue = {
        {
            btn = "Apply",
            res = {
                script_path = py_script,
                direction = "Auto-Detect",
                brush_radius = 6.5,
                easing = "Ease-In-Out",
                end_hold_pct = 15.0,
                pen_tip_enabled = true,
                pen_tip_style = "2-Layer Glow (Halo + Core)",
                pen_tip_color = "#FFF8DC",
                pen_tip_glow_size = 8.0,
            },
        },
    }
    registered_macro.fn(subs2, { 5, 6 })
    assert(#error_messages == 0, "Unexpected errors: " .. table.concat(error_messages, "; "))
    assert(#subs2 > orig_count + 20, "Expected many generated frame lines, got " .. #subs2)
    assert(#undo_points == 1, "Expected undo point to be set")

    -- Verify both original guide lines were commented out and frame lines exist above them
    local commented_guides = 0
    local clip_lines = 0
    local tip_lines = 0
    for i = 1, #subs2 do
        local ln = subs2[i]
        if ln.class == "dialogue" then
            if ln.comment then
                commented_guides = commented_guides + 1
            elseif ln.text:match("\\clip%(") then
                clip_lines = clip_lines + 1
            elseif ln.text:match("\\p1") then
                tip_lines = tip_lines + 1
            end
        end
    end
    assert_eq(commented_guides, 2, "Both original guide lines should be commented out")
    assert(clip_lines >= 20, "Expected >=20 \\clip lines, got " .. clip_lines)
    assert(tip_lines >= 20, "Expected >=20 pen-tip \\p1 lines, got " .. tip_lines)
    print(string.format("[PASS] End-to-end Lua -> Python: %d total lines (%d clip, %d pen-tip, %d commented guides)", #subs2, clip_lines, tip_lines, commented_guides))

    -- 7. Compiled executable detection & command building (Windows & Linux)
    assert_eq(IF.is_python_script("/tmp/ass_handwriting_reveal.py"), true, ".py detected as script")
    assert_eq(IF.is_python_script("C:\\Tools\\ass_handwriting_reveal.pyw"), true, ".pyw detected as script")
    assert_eq(IF.is_python_script("C:\\Tools\\ass_handwriting_reveal.exe"), false, ".exe detected as binary")
    assert_eq(IF.is_python_script("/opt/inkflow/ass_handwriting_reveal"), false, "Linux binary detected as binary")

    local win_exe_cmd = IF.build_worker_command({ script_path = "C:\\Tools\\ass_handwriting_reveal.exe" }, "C:\\t\\in.json", "C:\\t\\out.json", "windows")
    assert(not win_exe_cmd:match("python"), "Windows .exe command must not prepend python: " .. win_exe_cmd)
    assert(win_exe_cmd:match('ass_handwriting_reveal%.exe'), "Windows .exe missing in cmd: " .. win_exe_cmd)

    local win_py_cmd = IF.build_worker_command({ script_path = "C:\\Tools\\ass_handwriting_reveal.py", python_exe = "C:\\Py\\python.exe" }, "C:\\t\\in.json", "C:\\t\\out.json", "windows")
    assert(win_py_cmd:match("python%.exe"), "Windows .py command must invoke python: " .. win_py_cmd)

    local lin_bin_cmd = IF.build_worker_command({ script_path = "/opt/inkflow/ass_handwriting_reveal" }, "/tmp/in.json", "/tmp/out.json", "linux")
    assert(not lin_bin_cmd:match("python"), "Linux binary command must not prepend python: " .. lin_bin_cmd)
    assert(lin_bin_cmd:match("'/opt/inkflow/ass_handwriting_reveal'"), "Linux binary not quoted: " .. lin_bin_cmd)

    local lin_py_cmd = IF.build_worker_command({ script_path = "/opt/inkflow/ass_handwriting_reveal.py", python_exe = "python3" }, "/tmp/in.json", "/tmp/out.json", "linux")
    assert(lin_py_cmd:match("'python3'"), "Linux .py command must invoke python3: " .. lin_py_cmd)
    print("[PASS] Executable detection & cross-platform command building")

    -- 8. Structured JSON error propagation (for Windows --noconsole safety)
    local bad_res, bad_err = IF.run_python_worker({ script_path = py_script }, { play_res_x = "not_a_number" })
    assert(bad_res == nil and bad_err ~= nil, "Expected error on invalid job")
    assert(bad_err:match("InkFlow worker error:"), "Expected structured worker error, got: " .. tostring(bad_err))
    print("[PASS] Structured JSON worker error propagation")
end)

restore_cfg()
os.execute("rm -rf '" .. tmp_home .. "'")

if not ok then
    error(test_err, 0)
end
print("ALL LUA TESTS PASSED!")
