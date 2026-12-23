-- Lua 5.3 本地模拟测试：主循环自动轮询、超时分类、手动重置与电池 PSM+ 行为。
-- 用法： lua5.3 test_auto_poll.lua <firmware_dir> <auto_new|auto_no_new|auto_disabled|manual_reset|psm_reboot|maintenance_due>
local firmware_dir = arg[1] or "../firmware"
local scenario = arg[2] or "auto_new"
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
        if s == "MANIFEST_BOOT" then return state.boot_manifest end
        if s == "MANIFEST" then return state.manifest end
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
        local request_info = {
            method = method,
            url = url,
            headers = headers or {},
            payload = payload,
            opts = opts,
            tick = ticks,
        }
        state.http_requests[#state.http_requests + 1] = request_info
        return {
            wait = function()
                if method == "GET" and url == state.manifest_url then
                    state.manifest_calls = state.manifest_calls + 1
                    local body = (state.manifest_calls == 1) and "MANIFEST_BOOT" or "MANIFEST"
                    return 200, {}, body
                end
                if method == "GET" and state.page_urls[url] then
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

local configs = {
    auto_new = {
        MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
    },
    auto_no_new = {
        MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
        AUTO_POLL_SECONDS = 300,
    },
    auto_disabled = {
        MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
        AUTO_POLL_SECONDS = 0,
    },
    manual_reset = {
        MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
        AUTO_POLL_SECONDS = 300,
    },
    psm_reboot = {
        MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
        AUTO_POLL_SECONDS = 30,
    },
    maintenance_due = {
        MANIFEST_URL = "https://bucket.example/manifest.json?sig=1",
        AUTO_POLL_SECONDS = 0,
    },
}
local cfg = assert(configs[scenario], "unknown auto poll scenario " .. tostring(scenario))
package.preload["config"] = function() return cfg end

state.idle_manifest = { version = 1, device_id = "860000000000001", loop = {}, inbox = {} }
state.boot_manifest = { version = 1, device_id = "860000000000001", loop = {}, inbox = {} }
state.manifest = state.idle_manifest
state.manifest_url = "https://bucket.example/manifest.json?sig=1"
state.page_urls = {
    ["https://bucket.example/page1.bin"] = true,
    ["https://bucket.example/loop1.bin"] = true,
    ["https://bucket.example/loop2.bin"] = true,
}
state.frame = build_valid_frame()
state.gpio_vals[gpio.PWR_KEY] = 1
state.gpio_vals[gpio.WAKEUP1] = 1

if scenario == "auto_new" then
    -- 不显式配置 AUTO_POLL_SECONDS，验证固件默认 300 秒。
    state.manifest = {
        version = 1,
        device_id = "860000000000001",
        loop = {},
        inbox = {
            {
                seq = 1,
                id = "msg_auto_1",
                title = "自动轮询新信",
                page_no = 1,
                page_count = 1,
                url = "https://bucket.example/page1.bin",
            },
        },
    }
    stop_tick = 650000
elseif scenario == "auto_no_new" then
    state.fskv_store.love_oss_last_seq = 1
    state.manifest = {
        version = 1,
        device_id = "860000000000001",
        inbox = {
            {
                seq = 1,
                id = "msg_old",
                url = "https://bucket.example/page1.bin",
            },
        },
        loop = {
            { id = "loop_1", url = "https://bucket.example/loop1.bin" },
            { id = "loop_2", url = "https://bucket.example/loop2.bin" },
        },
    }
    stop_tick = 350000
elseif scenario == "auto_disabled" then
    state.manifest = {
        version = 1,
        device_id = "860000000000001",
        loop = {},
        inbox = {
            {
                seq = 2,
                id = "msg_should_not_poll",
                url = "https://bucket.example/page1.bin",
            },
        },
    }
    stop_tick = 400000
elseif scenario == "manual_reset" then
    stop_tick = 550000
    schedule_event(200000, function()
        state.gpio_vals[gpio.PWR_KEY] = 0
        state.key_cb()
        ticks = ticks + 100
        state.gpio_vals[gpio.PWR_KEY] = 1
        state.key_cb()
    end)
elseif scenario == "psm_reboot" then
    state.gpio_vals[gpio.WAKEUP1] = 0
    stop_tick = 500000
elseif scenario == "maintenance_due" then
    stop_tick = 86400000 + 10000
end

require("fromlove")
assert(type(_G.__task_fn) == "function", "fromlove task not registered")
local ok, err = pcall(_G.__task_fn)

local function collect_requests()
    local manifests, downloads = {}, {}
    for _, req in ipairs(state.http_requests) do
        if req.method == "GET" and req.url == state.manifest_url then
            manifests[#manifests + 1] = req
        elseif req.method == "GET" then
            downloads[#downloads + 1] = req
        end
    end
    return manifests, downloads
end

local manifests, downloads = collect_requests()

if scenario == "auto_new" then
    assert(not ok and err == sentinel, "auto_new should stop at sentinel")
    assert(#manifests == 3, "auto_new expected 3 manifest GETs, got " .. #manifests)
    assert(#downloads == 1, "auto_new expected exactly 1 page download, got " .. #downloads)
    assert(downloads[1].url == "https://bucket.example/page1.bin", "auto_new wrong download URL")
    assert(manifests[2].tick - manifests[1].tick == 300000,
        "first auto poll should fire 300s after boot refresh")
    local second_gap = manifests[3].tick - manifests[2].tick
    assert(second_gap >= 300000 and second_gap <= 305000,
        "second auto poll should be 300s after first poll completed, got " .. tostring(second_gap))
    assert(state.fskv_store.love_oss_last_seq == 1, "auto_new cursor not advanced")
    assert(state.fskv_store.love_oss_loop_index == nil, "auto_new should not touch loop cursor")
    assert(state.spi_setup_count == 1, "auto_new should fast refresh exactly once")
    assert(state.full_refresh_count == 0, "auto_new unexpectedly used full refresh")
    assert(log_has("auto poll due"), "auto_new missing auto poll timeout log")
    assert(log_count("displayed oss inbox") == 1, "auto_new displayed inbox should be logged once")
    assert(log_has("no new inbox message, keep current picture"),
        "auto_new second poll should keep current picture")
    assert(not state.rebooted, "auto_new auto poll timeout must not reboot")
    for _, req in ipairs(state.http_requests) do
        assert(not req.headers.Authorization, "OSS auto poll request should not carry Authorization")
    end
    print("ok auto_new")
elseif scenario == "auto_no_new" then
    assert(not ok and err == sentinel, "auto_no_new should stop at sentinel")
    assert(#manifests == 2, "auto_no_new expected boot + one poll manifest GET, got " .. #manifests)
    assert(#downloads == 0, "auto_no_new must not download loop/inbox page")
    assert(manifests[2].tick - manifests[1].tick == 300000, "auto_no_new poll timing wrong")
    assert(state.fskv_store.love_oss_last_seq == 1, "auto_no_new changed inbox cursor")
    assert(state.fskv_store.love_oss_loop_index == nil, "auto_no_new must not advance loop cursor")
    assert(state.spi_setup_count == 0, "auto_no_new must not refresh display")
    assert(state.full_refresh_count == 0, "auto_no_new must not full refresh")
    assert(log_has("no new inbox message, keep current picture"),
        "auto_no_new missing no-new-inbox log")
    assert(log_has("auto poll finished no new page"), "auto_no_new missing finished log")
    assert(not state.rebooted, "auto_no_new must not reboot")
    print("ok auto_no_new")
elseif scenario == "auto_disabled" then
    assert(not ok and err == sentinel, "auto_disabled should stop at sentinel")
    assert(#manifests == 1, "AUTO_POLL_SECONDS=0 should only GET manifest at boot, got " .. #manifests)
    assert(#downloads == 0, "auto_disabled must not download")
    assert(not log_has("auto poll check"), "auto_disabled logged auto poll")
    assert(state.spi_setup_count == 0, "auto_disabled must not draw")
    assert(state.fskv_store.love_oss_last_seq == nil, "auto_disabled must not advance cursor")
    assert(ticks == 400000, "auto_disabled simulated time not advanced to stop")
    assert(not state.rebooted, "auto_disabled wait timeout must not reboot")
    print("ok auto_disabled")
elseif scenario == "manual_reset" then
    assert(not ok and err == sentinel, "manual_reset should stop at sentinel")
    assert(#manifests == 3, "manual_reset expected boot + manual + auto GET, got " .. #manifests)
    assert(#downloads == 0, "manual_reset manifests are empty")
    assert(manifests[2].tick >= 200000 and manifests[2].tick <= 200200,
        "manual side key refresh did not run promptly")
    local auto_gap = manifests[3].tick - manifests[2].tick
    assert(auto_gap >= 299000 and auto_gap <= 301000,
        "manual refresh should reset auto poll timer, got gap " .. tostring(auto_gap))
    assert(manifests[3].tick - manifests[1].tick > 400000,
        "auto poll was not reset by manual refresh")
    assert(log_has("auto poll check"), "manual_reset never auto polled after reset")
    assert(not state.rebooted, "manual_reset must not reboot")
    print("ok manual_reset")
elseif scenario == "psm_reboot" then
    assert(ok, "psm_reboot task should return after rtos.reboot(), err=" .. tostring(err))
    assert(state.rebooted, "PSM+ entry timeout should still reboot")
    assert(log_has("enter PSM+"), "psm_reboot did not enter PSM+")
    assert(log_has("PSM+ entry timeout, reboot"), "psm_reboot missing PSM+ timeout log")
    assert(#manifests == 1, "psm_reboot should not auto poll on battery")
    assert(not log_has("auto poll check"), "battery mode should not auto poll")
    local last_wait = state.wait_calls[#state.wait_calls]
    assert(last_wait and last_wait.timeout == 80000,
        "PSM+ entry wait should stay 80s, got " .. tostring(last_wait and last_wait.timeout))
    local slept, entered_psm = false, false
    for _, call in ipairs(state.flymode_calls) do
        if call.on == true then slept = true end
    end
    for _, call in ipairs(state.power_calls) do
        if call.mode == pm.WORK_MODE and call.value == 3 then entered_psm = true end
    end
    assert(slept, "psm_reboot did not enable flymode before PSM+")
    assert(entered_psm, "auto poll blocked PSM+ entry")
    print("ok psm_reboot")
elseif scenario == "maintenance_due" then
    assert(not ok and err == sentinel, "maintenance_due should stop at sentinel")
    assert(not state.rebooted, "24h maintenance timeout must not reboot")
    assert(not log_has("PSM+ entry timeout, reboot"), "maintenance_due false PSM+ reboot")
    assert(log_count("watchdog feed pulse sent") >= 2,
        "24h maintenance should feed watchdog again")
    assert(state.dtimer_starts >= 2, "24h maintenance should restart timer")
    assert(not log_has("auto poll check"), "maintenance_due has polling disabled")
    local saw_psm = false
    for _, call in ipairs(state.power_calls) do
        if call.mode == pm.WORK_MODE and call.value == 3 then saw_psm = true end
    end
    assert(not saw_psm, "maintenance_due should stay in normal mode with USB")
    print("ok maintenance_due")
else
    error("unknown auto poll scenario " .. tostring(scenario))
end
