-- Lua 5.3 本地模拟测试：最近 10 封新信环形队列（手动侧键循环、新信优先、裁剪回绕、自动轮询只推新信）。
-- 用法： lua5.3 test_ring_queue.lua <firmware_dir> <cycle3|cycle_multipage|priority_new|trim10|legacy_cursor|auto_poll>
local firmware_dir = arg[1] or "../firmware"
local scenario = arg[2] or "cycle3"
package.path = firmware_dir .. "/?.lua;" .. firmware_dir .. "/libs/?.lua;" .. package.path

local FRAME_BYTES = 172800
local ticks = 0
local sentinel = {}
local events = {}
local stop_tick = math.huge

local state = {
    logs = {},
    http_requests = {},
    wait_calls = {},
    spi_events = {},
    spi_setup_count = 0,
    device_closed = 0,
    full_draw_bin = nil,
    full_refresh_count = 0,
    gpio_vals = {},
    key_cb = nil,
    vbus_cb = nil,
    fskv_store = {},
    files = {},
    rebooted = false,
    flymode_calls = {},
    power_calls = {},
    dtimer_starts = 0,
    manifest_calls = 0,
    manifest_sequence = {},
    downloaded_seqs = {},
    downloads = {},
    page_urls = {},
    frame = nil,
    busy_force_low_once = false,
    busy_stuck_high = false,
    dc_level = 0,
}

local dtimer = { active = false, deadline = 0 }

sys = {
    taskInit = function(fn) _G.__task_fn = fn end,
    wait = function(ms)
        ticks = ticks + (ms or 0)
        return true
    end,
    waitUntil = function(_, timeout)
        local wait_ms = timeout or 0
        if wait_ms < 0 then wait_ms = 0 end
        state.wait_calls[#state.wait_calls + 1] = {
            tick = ticks,
            timeout = wait_ms,
        }
        local limit = ticks + wait_ms
        local best_idx, best_tick = nil, nil
        for i, ev in ipairs(events) do
            if not ev.done and ev.tick <= limit then
                if not best_tick or ev.tick < best_tick then
                    best_idx, best_tick = i, ev.tick
                end
            end
        end
        if best_idx then
            local ev = events[best_idx]
            ev.done = true
            if ev.tick > ticks then ticks = ev.tick end
            ev.fn()
            return true
        end
        if stop_tick <= limit then
            ticks = stop_tick
            error(sentinel)
        end
        ticks = limit
        return false
    end,
    publish = function() end,
}
package.loaded["sys"] = sys

local function schedule_event(at_tick, fn)
    events[#events + 1] = { tick = at_tick, fn = fn, done = false }
end

local function schedule_press(at_tick)
    schedule_event(at_tick, function()
        state.gpio_vals[gpio.PWR_KEY] = 0
        state.key_cb()
        ticks = ticks + 100
        state.gpio_vals[gpio.PWR_KEY] = 1
        state.key_cb()
    end)
end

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
}
function gpio.setup(pin, setup_value)
    if pin == 1 and setup_value == nil then
        return read_busy
    end
    if type(setup_value) == "function" then
        if pin == gpio.PWR_KEY then
            state.key_cb = setup_value
        elseif pin == gpio.WAKEUP1 then
            state.vbus_cb = setup_value
        end
        return nil
    end
    if setup_value == nil then return nil end
    state.gpio_vals[pin] = setup_value
    return function(level)
        if level ~= nil then
            state.gpio_vals[pin] = level
            if pin == 10 then state.dc_level = level end
        end
    end
end
function gpio.set(pin, level) state.gpio_vals[pin] = level end
function gpio.get(pin) return state.gpio_vals[pin] end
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
function epd_panel:refresh()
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
    power = function(mode, value)
        state.power_calls[#state.power_calls + 1] = {
            mode = mode,
            value = value,
            tick = ticks,
        }
        return true
    end,
    dtimerStart = function(_, ms)
        dtimer.active = true
        dtimer.deadline = ticks + ms
        state.dtimer_starts = state.dtimer_starts + 1
        return true
    end,
    dtimerCheck = function()
        if not dtimer.active then return false, 0 end
        local remaining = dtimer.deadline - ticks
        if remaining > 0 then return true, remaining end
        dtimer.active = false
        return false, 0
    end,
    dtimerWkId = function() return 2 end,
}

fskv = {
    init = function() return true end,
    get = function(k) return state.fskv_store[k] end,
    set = function(k, v) state.fskv_store[k] = v; return true end,
}

local function log_line(...)
    local parts = {}
    for i = 1, select("#", ...) do parts[#parts + 1] = tostring(select(i, ...)) end
    state.logs[#state.logs + 1] = table.concat(parts, " ")
end
log = {
    info = function(_, ...) log_line(...) end,
    warn = function(_, ...) log_line(...) end,
    error = function(_, ...) log_line(...) end,
}

socket = { LWIP_GP = 0, adapter = function() return true end }
mobile = {
    flymode = function(mode, on)
        state.flymode_calls[#state.flymode_calls + 1] = { mode = mode, on = on, tick = ticks }
    end,
}
hmeta = { devid = function() return "860000000000001" end }
rtos = {
    reboot = function()
        state.rebooted = true
        state.reboot_tick = ticks
    end,
}
json = {
    decode = function(s)
        local idx = tonumber(tostring(s):match("^MANIFEST_(%d+)$"))
        if idx then
            return state.manifest_sequence[idx]
                or state.manifest_sequence[#state.manifest_sequence]
                or { version = 1, device_id = "860000000000001", loop = {}, inbox = {} }
        end
        return {}
    end,
    encode = function() return "{}" end,
}
io = {
    exists = function(path) return state.files[path] ~= nil end,
    fileSize = function(path) return state.files[path] and #state.files[path] or 0 end,
    open = function(path)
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
        state.http_requests[#state.http_requests + 1] = {
            method = method,
            url = url,
            headers = headers or {},
            payload = payload,
            opts = opts,
            tick = ticks,
        }
        return {
            wait = function()
                if method == "GET" and url == state.manifest_url then
                    state.manifest_calls = state.manifest_calls + 1
                    return 200, {}, "MANIFEST_" .. state.manifest_calls
                end
                if method == "GET" and state.page_urls[url] then
                    local seq = tonumber(url:match("/p(%d+)%.bin$"))
                    if seq then
                        state.downloaded_seqs[#state.downloaded_seqs + 1] = seq
                    end
                    state.downloads[#state.downloads + 1] = { url = url, tick = ticks }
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

local function log_has(needle)
    for _, line in ipairs(state.logs) do
        if line:find(needle, 1, true) then return true end
    end
    return false
end

local function log_count(needle)
    local count = 0
    for _, line in ipairs(state.logs) do
        if line:find(needle, 1, true) then count = count + 1 end
    end
    return count
end

local function make_page(seq, title, page_no, page_count)
    return {
        seq = seq,
        id = "msg_" .. seq,
        title = title or ("第 " .. seq .. " 封"),
        from_label = "家人",
        page_no = page_no or 1,
        page_count = page_count or 1,
        url = "https://bucket.example/p" .. seq .. ".bin",
    }
end

local function make_letter(seq_start, page_count, title)
    local pages = {}
    for i = 1, page_count do
        pages[#pages + 1] = make_page(seq_start + i - 1, title, i, page_count)
    end
    return pages
end

local function append_pages(target, pages)
    for _, page in ipairs(pages) do target[#target + 1] = page end
    return target
end

local function make_manifest(pages)
    return {
        version = 1,
        device_id = "860000000000001",
        loop = {},
        inbox = pages,
    }
end

local function seq_sequence(from_seq, to_seq)
    local pages = {}
    for seq = from_seq, to_seq do
        pages[#pages + 1] = make_page(seq)
    end
    return pages
end

local configs = {
    cycle3 = {
        MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
        AUTO_POLL_SECONDS = 0,
    },
    cycle_multipage = {
        MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
        AUTO_POLL_SECONDS = 0,
    },
    priority_new = {
        MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
        AUTO_POLL_SECONDS = 0,
    },
    trim10 = {
        MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
        AUTO_POLL_SECONDS = 0,
    },
    legacy_cursor = {
        MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
        AUTO_POLL_SECONDS = 0,
    },
    auto_poll = {
        MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
        AUTO_POLL_SECONDS = 300,
    },
}
local cfg = assert(configs[scenario], "unknown ring queue scenario " .. tostring(scenario))
package.preload["config"] = function() return cfg end

state.manifest_url = "https://bucket.example/manifest.json?sig=1"
state.frame = build_valid_frame()
for seq = 1, 30 do
    state.page_urls["https://bucket.example/p" .. seq .. ".bin"] = true
end
state.gpio_vals[gpio.PWR_KEY] = 1
state.gpio_vals[gpio.WAKEUP1] = 1

local empty_manifest = make_manifest({})
local expected_seqs = {}
local presses = 0
local expected_last_seq = nil
local expected_max_seq = nil

if scenario == "cycle3" then
    -- 3 封单页信 seq 1,2,3：手动侧键 1,2,3,1,2,3,1 循环稳定
    local base = make_manifest(seq_sequence(1, 3))
    state.manifest_sequence = { empty_manifest }
    for _ = 1, 7 do state.manifest_sequence[#state.manifest_sequence + 1] = base end
    expected_seqs = { 1, 2, 3, 1, 2, 3, 1 }
    presses = 7
    expected_last_seq = 1
    expected_max_seq = 3
    stop_tick = 1000000
elseif scenario == "cycle_multipage" then
    -- 3 封新信（第一封 2 页、第二/三封各 1 页）：seq 1,2,3,4 循环
    local pages = append_pages({}, make_letter(1, 2, "多页信"))
    append_pages(pages, make_letter(3, 1, "第二封"))
    append_pages(pages, make_letter(4, 1, "第三封"))
    local base = make_manifest(pages)
    state.manifest_sequence = { empty_manifest }
    for _ = 1, 8 do state.manifest_sequence[#state.manifest_sequence + 1] = base end
    expected_seqs = { 1, 2, 3, 4, 1, 2, 3, 4 }
    presses = 8
    expected_last_seq = 4
    expected_max_seq = 4
    stop_tick = 1000000
elseif scenario == "priority_new" then
    -- 设备已经看过旧队列 seq 1,2,3，并循环到 seq 2 时新信 seq 4,5（多页）到达：
    -- 下一次手动优先显示 4（而不是旧队列下一封 3），再 5，再继续环形队列。
    local base1 = make_manifest(seq_sequence(1, 3))
    local new_pages = append_pages({}, base1.inbox)
    append_pages(new_pages, make_letter(4, 2, "新到的多页信"))
    local base2 = make_manifest(new_pages)
    local plus6 = append_pages({}, new_pages)
    append_pages(plus6, make_letter(6, 1, "再来的新信"))
    local plus6_manifest = make_manifest(plus6)
    state.manifest_sequence = {
        empty_manifest,
        base1,      -- press 1 -> seq1
        base1,      -- press 2 -> seq2
        base1,      -- press 3 -> seq3
        base1,      -- press 4 -> 回到 seq1
        base1,      -- press 5 -> seq2（当前循环位置；新信 seq4,5 此时到达）
        base2,      -- press 6 -> seq4（优先新信，跳过旧队尾 3）
        base2,      -- press 7 -> seq5（新信下一页）
        base2,      -- press 8 -> 回到 seq1
        base2,      -- press 9 -> seq2
        plus6_manifest, -- press 10 -> seq6（当前位置 seq2，仍优先新信）
        plus6_manifest, -- press 11 -> 回到 seq1
        plus6_manifest, -- press 12 -> seq2
    }
    expected_seqs = { 1, 2, 3, 1, 2, 4, 5, 1, 2, 6, 1, 2 }
    presses = 12
    expected_last_seq = 2
    expected_max_seq = 6
    stop_tick = 1000000
elseif scenario == "trim10" then
    -- last_seq 指向已被裁剪的旧页(5)，max_seen_seq=20，manifest 只剩 seq 11..20：
    -- 手动侧键回到现存第一页 11 并继续 12..20，队尾再回 11、12。
    state.fskv_store.love_oss_last_seq = 5
    state.fskv_store.love_oss_max_seq = 20
    local base = make_manifest(seq_sequence(11, 20))
    state.manifest_sequence = { empty_manifest }
    for _ = 1, 12 do state.manifest_sequence[#state.manifest_sequence + 1] = base end
    expected_seqs = { 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 11, 12 }
    presses = 12
    expected_last_seq = 12
    expected_max_seq = 20
    stop_tick = 2000000
elseif scenario == "legacy_cursor" then
    -- 旧固件只存 love_oss_last_seq=3：max_seen_seq 初始化为 3，手动先显示 seq4/5 再回绕
    state.fskv_store.love_oss_last_seq = 3
    local base = make_manifest(seq_sequence(1, 5))
    state.manifest_sequence = { empty_manifest }
    for _ = 1, 6 do state.manifest_sequence[#state.manifest_sequence + 1] = base end
    expected_seqs = { 4, 5, 1, 2, 3, 4 }
    presses = 6
    expected_last_seq = 4
    expected_max_seq = 5
    stop_tick = 1000000
elseif scenario == "auto_poll" then
    -- 队列里全是看过的旧信(seq1..3, last_seq=1, max_seen_seq=3)：
    -- 自动轮询只 GET manifest 不下载不刷屏；新信 seq4 到来后只显示 seq4。
    state.fskv_store.love_oss_last_seq = 1
    state.fskv_store.love_oss_max_seq = 3
    local base = make_manifest(seq_sequence(1, 3))
    local with_new = make_manifest(seq_sequence(1, 4))
    state.manifest_sequence = {
        base,      -- boot
        base,      -- auto poll 1
        with_new,  -- auto poll 2 -> 只下载/显示 seq4
        with_new,  -- auto poll 3
    }
    expected_seqs = { 4 }
    presses = 0
    expected_last_seq = 4
    expected_max_seq = 4
    stop_tick = 950000
end

for i = 1, presses do
    schedule_press(10000 + i * 10000)
end

require("fromlove")
assert(type(_G.__task_fn) == "function", "fromlove task not registered")
local ok, err = pcall(_G.__task_fn)

if scenario == "auto_poll" then
    assert(not ok and err == sentinel, "auto_poll should stop at sentinel")
    assert(state.manifest_calls == 4,
        "auto_poll expected boot + 3 manifest GETs, got " .. state.manifest_calls)
    assert(#state.downloads == 1, "auto_poll expected only 1 download, got " .. #state.downloads)
    assert(state.downloads[1].url == "https://bucket.example/p4.bin",
        "auto_poll should only download new seq4, got " .. tostring(state.downloads[1] and state.downloads[1].url))
    assert(state.spi_setup_count == 1,
        "auto_poll should fast refresh exactly once, got " .. state.spi_setup_count)
    assert(state.full_refresh_count == 0, "auto_poll should not full refresh")
    assert(log_has("no new inbox message, keep current picture"),
        "auto_poll missing no-new keep-picture log")
    assert(log_count("auto poll due") >= 2, "auto_poll expected multiple auto polls")
    assert(log_has("auto poll finished no new page"), "auto_poll missing no-new finished log")
    assert(log_has("auto poll finished displayed new page"), "auto_poll missing displayed finished log")
    assert(not state.rebooted, "auto_poll must not reboot")
else
    assert(not ok and err == sentinel, scenario .. " should stop at sentinel")
    assert(state.manifest_calls == 1 + presses,
        scenario .. " manifest GET count mismatch: " .. state.manifest_calls)
end

-- 校验每次显示（下载）的页序号顺序
assert(#state.downloaded_seqs == #expected_seqs,
    string.format("%s expected %d displayed pages, got %d (%s)",
        scenario, #expected_seqs, #state.downloaded_seqs, table.concat(state.downloaded_seqs, ",")))
for i, expected in ipairs(expected_seqs) do
    local got = state.downloaded_seqs[i]
    assert(got == expected,
        string.format("%s display #%d expected seq %d, got %s", scenario, i, expected, tostring(got)))
end
assert(state.spi_setup_count == #expected_seqs,
    string.format("%s expected %d fast refreshes, got %d",
        scenario, #expected_seqs, state.spi_setup_count))
assert(state.full_refresh_count == 0, scenario .. " unexpectedly used full refresh")
assert(state.fskv_store.love_oss_last_seq == expected_last_seq,
    string.format("%s last_seq expected %d, got %s",
        scenario, expected_last_seq, tostring(state.fskv_store.love_oss_last_seq)))
assert(state.fskv_store.love_oss_max_seq == expected_max_seq,
    string.format("%s max_seq expected %d, got %s",
        scenario, expected_max_seq, tostring(state.fskv_store.love_oss_max_seq)))
assert(log_count("displayed oss inbox") == #expected_seqs,
    scenario .. " displayed oss inbox log count mismatch")
assert(not state.rebooted, scenario .. " must not reboot")
for _, req in ipairs(state.http_requests) do
    assert(not req.headers.Authorization, scenario .. " OSS request should not carry Authorization")
end

print("ok " .. scenario)
