-- Lua 5.3 本地模拟测试：A02 Fast v3 驱动转换/刷新、fromlove 开关与回退、旧服务端模式。
-- 用法： lua5.3 test_fast_refresh.lua <firmware_dir> <driver|fast_on|fast_default|fast_luac|fast_lua_fallback|fast_fallback|fast_off|legacy>
local firmware_dir = arg[1] or "../firmware"
local scenario = arg[2] or "driver"
local real_loadfile = loadfile
package.path = firmware_dir .. "/?.lua;" .. firmware_dir .. "/libs/?.lua;" .. package.path

local FRAME_BYTES = 172800
local state = {
    logs = {},
    spi_events = {},
    spi_setup_count = 0,
    device_closed = 0,
    fail_first_spi_setup = scenario == "fast_fallback",
    dc_level = 0,
    busy_force_low_once = false,
    busy_stuck_high = false,
    gpio_vals = {},
    fskv_store = {},
    files = {},
    http_requests = {},
    full_draw_bin = nil,
    full_refresh_count = 0,
    loadfile_paths = {},
}

local ticks = 1000
local sentinel = {}

sys = {
    taskInit = function(fn) _G.__task_fn = fn end,
    wait = function(ms) ticks = ticks + (ms or 0); return true end,
    waitUntil = function() error(sentinel) end,
    publish = function() end,
}
package.loaded["sys"] = sys

mcu = { ticks = function() return ticks end, hz = function() return 1000 end }

local function read_busy()
    if state.busy_stuck_high then return 1 end
    if state.busy_force_low_once then
        state.busy_force_low_once = false
        return 0
    end
    return 1
end

gpio = {
    PWR_KEY = 50,
    WAKEUP1 = 51,
    PULLUP = 1,
    PULLDOWN = 2,
    BOTH = 3,
    PWR = 22,
    DC = 10,
    RST = 2,
    BUSY = 1,
}
function gpio.setup(pin, setup_value)
    if pin == gpio.BUSY and setup_value == nil then
        return read_busy
    end
    if type(setup_value) == "function" then
        return nil
    end
    if setup_value == nil then
        return nil
    end
    state.gpio_vals[pin] = setup_value
    return function(level)
        if level ~= nil then
            state.gpio_vals[pin] = level
            if pin == gpio.DC then state.dc_level = level end
        end
    end
end
function gpio.set(pin, level) state.gpio_vals[pin] = level end
function gpio.get(pin) return state.gpio_vals[pin] or 1 end
function gpio.debounce() end

local function make_device()
    return {
        send = function(self, data)
            if state.dc_level == 0 and #data == 1 and data:byte(1) == 0x12 then
                state.busy_force_low_once = true
            end
            state.spi_events[#state.spi_events + 1] = {
                level = state.dc_level,
                data = data,
            }
            return #data
        end,
        close = function(self)
            state.device_closed = state.device_closed + 1
        end,
    }
end

spi = {
    MSB = 1,
    deviceSetup = function()
        state.spi_setup_count = state.spi_setup_count + 1
        if state.fail_first_spi_setup and state.spi_setup_count == 1 then
            return nil, "mock spi setup failure"
        end
        return make_device()
    end,
}

local epd_panel = {}
function epd_panel:init() return true end
function epd_panel:info()
    return { width = 720, height = 480, stride = 360 }
end
function epd_panel:drawIndex4(x, y, w, h, bin)
    assert(x == 0 and y == 0 and w == 720 and h == 480)
    state.full_draw_bin = bin
    return true
end
function epd_panel:refresh(mode)
    state.full_refresh_count = state.full_refresh_count + 1
    return { wait = function() return true end }
end
function epd_panel:sleep() return true end
function epd_panel:close() end
epd = {
    MODEL_JD7601 = 1,
    FULL = 0,
    SLEEP_DEEP = 0,
    open = function() return epd_panel end,
}

pm = {
    WORK_MODE = 0,
    lastReson = function() return "poweron", 0, "reset", {} end,
    power = function() return true end,
    dtimerStart = function() return true end,
    dtimerCheck = function() return true, 24 * 3600 * 1000 end,
    dtimerWkId = function() return 2 end,
}
fskv = {
    init = function() return true end,
    get = function(k) return state.fskv_store[k] end,
    set = function(k, v) state.fskv_store[k] = v; return true end,
}
log = {
    info = function(_, ...)
        local parts = {}
        for i = 1, select("#", ...) do parts[#parts + 1] = tostring(select(i, ...)) end
        state.logs[#state.logs + 1] = table.concat(parts, " ")
    end,
    warn = function(_, ...)
        local parts = {}
        for i = 1, select("#", ...) do parts[#parts + 1] = tostring(select(i, ...)) end
        state.logs[#state.logs + 1] = table.concat(parts, " ")
    end,
    error = function(_, ...)
        local parts = {}
        for i = 1, select("#", ...) do parts[#parts + 1] = tostring(select(i, ...)) end
        state.logs[#state.logs + 1] = table.concat(parts, " ")
    end,
}
socket = { LWIP_GP = 0, adapter = function() return true end }
mobile = { flymode = function() end }
hmeta = { devid = function() return "860000000000001" end }
rtos = { reboot = function() end }
json = {
    decode = function(s)
        if s == "NEXT" then
            return { message_id = "msg_abc", image_url = "/api/v1/images/msg_abc.bin" }
        end
        if s == "MANIFEST" then return state.manifest end
        return {}
    end,
    encode = function() return "{}" end,
}
io = {
    exists = function(path) return state.files[path] ~= nil end,
    fileSize = function(path) return state.files[path] and #state.files[path] or 0 end,
    open = function(path, mode)
        local data = state.files[path]
        if not data then return nil, "no file" end
        local pos = 1
        return {
            read = function(self, n)
                if pos > #data then return nil end
                local chunk = data:sub(pos, pos + n - 1)
                pos = pos + #chunk
                return chunk
            end,
            close = function() end,
        }
    end,
}
os.remove = function(path) state.files[path] = nil; return true end

http = {
    request = function(method, url, headers, payload, opts)
        local request_info = {
            method = method,
            url = url,
            headers = headers or {},
            opts = opts,
        }
        state.http_requests[#state.http_requests + 1] = request_info
        return {
            wait = function()
                if scenario == "legacy" then
                    if method == "GET" and url:match("/next$") then
                        return 200, {}, "NEXT"
                    end
                    if method == "GET" and url:find("/images/msg_abc.bin$") then
                        if opts and opts.dst then state.files[opts.dst] = state.frame end
                        return 200, {}, ""
                    end
                    if method == "POST" and url:find("/ack$") then
                        return 200, {}, "{}"
                    end
                    return 404, {}, ""
                end
                if method == "GET" and url == state.manifest_url then
                    return 200, {}, "MANIFEST"
                end
                if method == "GET" and url == "https://bucket.example/page1.bin" then
                    if opts and opts.dst then state.files[opts.dst] = state.frame end
                    return 200, {}, ""
                end
                return 404, {}, ""
            end,
        }
    end,
}

local function build_valid_frame()
    local valid = { 0, 1, 2, 3, 5, 6 }
    local bytes = {}
    for _, hi in ipairs(valid) do
        for _, lo in ipairs(valid) do
            bytes[#bytes + 1] = string.char((hi << 4) | lo)
        end
    end
    local pattern = table.concat(bytes)
    return (pattern:rep(math.ceil(FRAME_BYTES / #pattern))):sub(1, FRAME_BYTES)
end

local function extract_fast_phases(events)
    local phases = {}
    local i = 1
    while i <= #events do
        local ev = events[i]
        if ev.level == 0 and ev.data == "\x10" then
            local chunks = {}
            local j = i + 1
            while #chunks < 60 and j <= #events do
                local e2 = events[j]
                if e2.level ~= 1 then break end
                chunks[#chunks + 1] = e2.data
                j = j + 1
            end
            phases[#phases + 1] = table.concat(chunks)
            i = j
        else
            i = i + 1
        end
    end
    return phases
end

local function reset_hardware()
    state.spi_events = {}
    state.spi_setup_count = 0
    state.device_closed = 0
    state.full_draw_bin = nil
    state.full_refresh_count = 0
    state.gpio_vals = {}
    state.dc_level = 0
    state.busy_force_low_once = false
    state.busy_stuck_high = false
end

local function assert_driver()
    local driver = require("a02fast_ist7601")
    state.frame = build_valid_frame()
    assert(#state.frame == FRAME_BYTES)
    local phase_a, phase_b = driver.from_native(state.frame)
    assert(type(phase_a) == "string" and #phase_a == FRAME_BYTES)
    assert(type(phase_b) == "string" and #phase_b == FRAME_BYTES)
    local CODE = { [0] = 0, [1] = 23, [2] = 44, [3] = 62, [5] = 32, [6] = 53 }
    for i = 1, FRAME_BYTES do
        local b = state.frame:byte(i)
        local hi, lo = b >> 4, b & 0x0F
        local ca, cb = CODE[hi], CODE[lo]
        assert(ca and cb, "test frame invalid")
        local expect_a = ((ca >> 3) << 4) | (cb >> 3)
        local expect_b = ((ca & 7) << 4) | (cb & 7)
        assert(phase_a:byte(i) == expect_a, "phase A mismatch at " .. i)
        assert(phase_b:byte(i) == expect_b, "phase B mismatch at " .. i)
    end

    -- 非法长度/非法颜色半字节必须拒绝
    local ok_bad_len = pcall(driver.from_native, string.rep("\x11", FRAME_BYTES - 1))
    assert(not ok_bad_len, "wrong frame size not rejected")
    for _, bad in ipairs({ "\x44", "\x0F", "\xF0", "\x14", "\x77" }) do
        local bad_frame = bad .. string.rep("\x11", FRAME_BYTES - 1)
        local ok_bad = pcall(driver.from_native, bad_frame)
        assert(not ok_bad, "invalid color byte not rejected")
    end

    -- 方向/字节序选项（仅做变换校验，不改变默认转换）
    local sample = string.char(0x01) .. string.char(0x23) .. string.rep("\x11", FRAME_BYTES - 2)
    local def_a, def_b = driver.from_native(sample)
    local swap_a = driver.from_native(sample, { swap_nibbles = true })
    assert(swap_a ~= def_a)
    local rev_a = driver.from_native(sample, { reverse_bytes = true })
    local expect_rev_a = driver.from_native(sample:reverse())
    assert(rev_a == expect_rev_a, "reverse_bytes option mismatch")
    local rot_a = driver.from_native(sample, { rotate_180 = true })
    local swapped = sample:reverse():gsub(".", function(ch)
        local b = ch:byte(1)
        return string.char(((b & 0x0F) << 4) | (b >> 4))
    end)
    assert(rot_a == driver.from_native(swapped), "rotate_180 option mismatch")

    -- refresh_frame 硬件时序/数据块/A、B 相
    reset_hardware()
    local ok, total_ms = driver.refresh_frame(state.frame)
    assert(ok == true and type(total_ms) == "number" and total_ms >= 0, tostring(total_ms))
    local phases = extract_fast_phases(state.spi_events)
    assert(#phases == 3, "expected 3 fast phases, got " .. #phases)
    assert(phases[1] == string.rep("\0", FRAME_BYTES), "clear phase mismatch")
    assert(phases[2] == phase_a, "A phase SPI mismatch")
    assert(phases[3] == phase_b, "B phase SPI mismatch")
    assert(state.device_closed >= 1, "fast device not closed")
    assert(state.gpio_vals[22] == 0, "panel power not off after fast refresh")
    local saw_drf, saw_pon = 0, 0
    for _, ev in ipairs(state.spi_events) do
        if ev.level == 0 and ev.data == "\x12" then saw_drf = saw_drf + 1 end
        if ev.level == 0 and ev.data == "\x04" then saw_pon = saw_pon + 1 end
    end
    assert(saw_drf >= 3, "expected clear/A/B DRF commands")
    assert(saw_pon >= 2, "expected PON commands")

    -- 快刷失败必须返回 nil, err 并清理
    reset_hardware()
    state.fail_first_spi_setup = true
    local fail_ok, fail_err = driver.refresh_frame(state.frame)
    assert(fail_ok == nil and type(fail_err) == "string", "driver failure not returned")
    assert(state.gpio_vals[22] == 0, "panel power not off after failure")

    -- BUSY 超时也必须返回错误并清理，供 fromlove 回退全刷
    reset_hardware()
    state.fail_first_spi_setup = false
    state.busy_stuck_high = true
    local timeout_ok, timeout_err = driver.refresh_frame(state.frame)
    assert(
        timeout_ok == nil and tostring(timeout_err):find("BUSY timeout", 1, true),
        "BUSY timeout not returned: " .. tostring(timeout_err)
    )
    assert(state.gpio_vals[22] == 0, "panel power not off after BUSY timeout")
    print("ok driver")
end

local function assert_fromlove()
    local configs = {
        fast_on = {
            MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
            FAST_REFRESH = true,
        },
        fast_default = {
            MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
        },
        fast_luac = {
            MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
            FAST_REFRESH = true,
        },
        fast_lua_fallback = {
            MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
            FAST_REFRESH = true,
        },
        fast_fallback = {
            MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
            FAST_REFRESH = true,
        },
        fast_off = {
            MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
            FAST_REFRESH = false,
        },
        legacy = {
            MANIFEST_URL = "",
            BASE_URL = "http://127.0.0.1:5000",
            DEVICE_TOKEN = "dev_test_token",
            FAST_REFRESH = true,
        },
    }
    local cfg = assert(configs[scenario], "unknown scenario " .. tostring(scenario))
    package.preload["config"] = function() return cfg end

    if scenario == "fast_luac" or scenario == "fast_lua_fallback" then
        -- 模拟 Luatools/luatos-cli 只有编译后的 .luac、require 找不到驱动的场景。
        package.preload["a02fast_ist7601"] = function()
            error("mock require miss a02fast_ist7601")
        end
        package.preload["libs.a02fast_ist7601"] = function()
            error("mock require miss libs.a02fast_ist7601")
        end
        loadfile = function(path)
            state.loadfile_paths[#state.loadfile_paths + 1] = path
            if scenario == "fast_luac" and path == "/luadb/libs/a02fast_ist7601.luac" then
                return real_loadfile(firmware_dir .. "/libs/a02fast_ist7601.lua")
            end
            if scenario == "fast_lua_fallback" and path == "/luadb/libs/a02fast_ist7601.lua" then
                return real_loadfile(firmware_dir .. "/libs/a02fast_ist7601.lua")
            end
            return nil, "mock file not found: " .. path
        end
    end

    state.frame = build_valid_frame()
    state.manifest_url = "https://bucket.example/manifest.json?sig=1"
    state.manifest = {
        version = 1,
        device_id = "860000000000001",
        generated_at = "2026-12-23T12:00:00Z",
        loop = {},
        inbox = {
            {
                seq = 1,
                id = "msg_test",
                title = "测试新信",
                from_label = "家人",
                page_no = 1,
                page_count = 1,
                url = "https://bucket.example/page1.bin",
            },
        },
    }
    reset_hardware()
    require("fromlove")
    assert(type(_G.__task_fn) == "function", "fromlove task not registered")
    local ok, err = pcall(_G.__task_fn)
    assert(not ok, "task should exit via sentinel, got ok")
    assert(state.fskv_store.love_oss_last_seq == 1 or scenario == "legacy", "cursor not advanced")

    local function log_has(needle)
        for _, line in ipairs(state.logs) do
            if line:find(needle, 1, true) then return true end
        end
        return false
    end

    if scenario == "fast_on" or scenario == "fast_default" then
        assert(state.full_draw_bin == nil, scenario .. " unexpectedly used full draw")
        assert(state.full_refresh_count == 0, scenario .. " unexpectedly used full refresh")
        local driver = require("a02fast_ist7601")
        local expected_a, expected_b = driver.from_native(state.frame)
        local phases = extract_fast_phases(state.spi_events)
        assert(#phases == 3, scenario .. " expected 3 phases")
        assert(phases[2] == expected_a and phases[3] == expected_b, scenario .. " phase data mismatch")
        assert(log_has("displayed fast oss page"), scenario .. " missing fast display log")
        for _, req in ipairs(state.http_requests) do
            assert(not req.headers.Authorization, "OSS fast request should not carry Authorization")
        end
        print("ok " .. scenario)
    elseif scenario == "fast_luac" or scenario == "fast_lua_fallback" then
        assert(state.full_draw_bin == nil, scenario .. " unexpectedly used full draw")
        assert(state.full_refresh_count == 0, scenario .. " unexpectedly used full refresh")
        assert(#state.spi_events > 0, scenario .. " did not use fast SPI")
        assert(log_has("A02 Fast v3 driver loaded"), scenario .. " missing driver loaded log")
        assert(log_has("displayed fast oss page"), scenario .. " missing fast display log")
        local driver = assert(real_loadfile(firmware_dir .. "/libs/a02fast_ist7601.lua"))()
        local expected_a, expected_b = driver.from_native(state.frame)
        local phases = extract_fast_phases(state.spi_events)
        assert(#phases == 3, scenario .. " expected 3 phases")
        assert(phases[2] == expected_a and phases[3] == expected_b, scenario .. " phase data mismatch")
        if scenario == "fast_luac" then
            assert(#state.loadfile_paths == 1, "fast_luac should stop at first .luac path")
            assert(state.loadfile_paths[1] == "/luadb/libs/a02fast_ist7601.luac",
                "fast_luac wrong path order: " .. tostring(state.loadfile_paths[1]))
            assert(log_has("/luadb/libs/a02fast_ist7601.luac"), "fast_luac log missing path")
        else
            assert(#state.loadfile_paths == 3, "fast_lua_fallback should try both .luac then libs .lua")
            assert(state.loadfile_paths[1] == "/luadb/libs/a02fast_ist7601.luac")
            assert(state.loadfile_paths[2] == "/luadb/a02fast_ist7601.luac")
            assert(state.loadfile_paths[3] == "/luadb/libs/a02fast_ist7601.lua")
            assert(log_has("/luadb/libs/a02fast_ist7601.lua"), "fast_lua_fallback log missing path")
        end
        print("ok " .. scenario)
    elseif scenario == "fast_fallback" then
        assert(state.full_draw_bin == state.frame, "fallback full draw missing original frame")
        assert(state.full_refresh_count == 1, "fallback full refresh not called once")
        assert(log_has("fallback to full refresh"), "fallback warning log missing")
        assert(state.fskv_store.love_oss_last_seq == 1, "fallback success should advance cursor")
        print("ok fast_fallback")
    elseif scenario == "fast_off" then
        assert(state.full_draw_bin == state.frame, "fast_off did not use full draw")
        assert(state.full_refresh_count == 1, "fast_off full refresh count wrong")
        assert(package.loaded["a02fast_ist7601"] == nil, "fast_off loaded fast driver")
        assert(#state.spi_events == 0, "fast_off should not touch fast SPI")
        print("ok fast_off")
    elseif scenario == "legacy" then
        assert(state.full_draw_bin == state.frame, "legacy did not use full draw")
        assert(state.full_refresh_count == 1, "legacy full refresh count wrong")
        assert(package.loaded["a02fast_ist7601"] == nil, "legacy mode should not load fast driver")
        local saw_next, saw_image, saw_ack = false, false, false
        for _, req in ipairs(state.http_requests) do
            assert(req.headers.Authorization == "Bearer dev_test_token", "legacy missing bearer auth")
            if req.method == "GET" and req.url:match("/next$") then saw_next = true end
            if req.method == "GET" and req.url:find("/images/msg_abc.bin$") then saw_image = true end
            if req.method == "POST" and req.url:find("/ack$") then saw_ack = true end
        end
        assert(saw_next and saw_image and saw_ack, "legacy next/image/ack flow incomplete")
        print("ok legacy")
    else
        error("unknown fromlove scenario " .. scenario)
    end
end

if scenario == "driver" then
    assert_driver()
else
    assert_fromlove()
end
