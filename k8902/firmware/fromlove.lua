-- 来自爱的信 · K8902 业务模块（LuatOS Lua 5.3）
--
-- 底层屏幕初始化、绘制、全刷、深度睡眠、PSM+、侧键与看门狗逻辑沿用
-- openLuat/LuatOS module/Air8902/factory 的 gallery.lua；只把「EBOOK 平台取图」
-- 替换成「来自爱的信」两种取图方式：
-- 1) OSS 直读模式（config.lua 填 MANIFEST_URL 时优先）：
--   GET  {MANIFEST_URL}（长期 HTTPS 预签名 URL，不带 Authorization）
--   GET  {page.url}     -> /ram/love_picture.bin（预签名 URL）
--   本地 fskv 记录 last_seq / max_seen_seq（及 loop_index），不 POST ack。
-- 2) 自建服务端模式（MANIFEST_URL 为空时回退）：
--   GET  {BASE_URL}/api/v1/devices/{imei}/next
--   GET  {BASE_URL}{image_url}              -> /ram/love_picture.bin
--   POST {BASE_URL}/api/v1/devices/{imei}/messages/{message_id}/ack
--
-- OSS 直读模式下默认启用 A02 Fast v3 双相快刷（config.FAST_REFRESH=false 可关闭回退全刷）：
--   优先调用 libs/a02fast_ist7601.lua 把 172800 字节原生六色帧转成 A/B 两相缓冲快刷；
--   快刷失败（BUSY 超时/SPI 异常/帧非法等）自动回退到 epd 全刷，保证不黑屏/不花屏。
--
-- v0.2.3 自动轮询：OSS 直读模式在 USB 在线/保持常规模式时，每 AUTO_POLL_SECONDS
-- （默认 300 秒，0 关闭）自动 GET manifest；只有 inbox 有 seq > max_seen_seq
-- 的真正未读新页时才下载、快刷并推进 cursor，无新信只取 manifest 后保持当前画面。
-- 电池拔出后仍按原逻辑进入 PSM+（默认不在电池模式下轮询），自动轮询超时不会触发
-- PSM+ 进入超时的重启逻辑。
--
-- v0.2.4 最近 10 封新信环形队列：manifest.inbox 由服务端裁剪为最近 10 封新信
-- （整封保留多页）。手动短按侧键永远切到队列“下一封”：优先显示 seq > max_seen_seq
-- 的未读新信（最早一页），没有新信时按 seq 顺序找下一条 seq > last_seq 的页，
-- 到队尾后回到第一页循环（last_seq 不在 manifest 中时也能回到现存第一页）；
-- 显示后同时更新 last_seq 与 max_seen_seq。自动轮询/开机取信仍只取从未读过的
-- 真正新信（seq > max_seen_seq），没有新信不下载、不刷屏、不循环旧信。
--
-- 仅依赖固件内置 API（sys/http/json/socket/pm/fskv/gpio/hmeta/epd/mcu/io），
-- 不依赖 excloud / libfota3 / httpplus，也不连接 EBOOK 平台。
--
-- 注意：本代码尚未在 K8902 真机上烧录验证。若真机文字方向不对，
-- 请在服务端 k8902/server/render.py 调整 ROTATION / FLIP_X / FLIP_Y 后重新渲染。

local TAG = "fromlove"
local NATIVE_WIDTH, NATIVE_HEIGHT = 720, 480
local FRAME_BYTES = NATIVE_WIDTH * NATIVE_HEIGHT // 2
local DOWNLOAD_PICTURE = "/ram/love_picture.bin"
local DEFAULT_PICTURES = {
    "/luadb/res/default_love.bin",
    "/luadb/default_love.bin",
    "/ram/default_love.bin",
}
local DISPLAYED_KEY = "love_has_image"
local OSS_INBOX_SEQ_KEY = "love_oss_last_seq"
local OSS_INBOX_MAX_SEQ_KEY = "love_oss_max_seq"
local OSS_LOOP_INDEX_KEY = "love_oss_loop_index"
local PANEL_POWER = 22
local PANEL_SIGNALS = {8, 9, 10, 11, 2, 1}
local WATCHDOG_PIN = 24
local MAINTENANCE_TIMER = 2 -- 780EHM 的 0、1 号定时器最长只能设 2.5 小时。
local MAINTENANCE_INTERVAL_MS = 24 * 60 * 60 * 1000
local PSM_ENTRY_TIMEOUT_MS = 80000
local POWER_EVENT = "AIR8902_LOVE_POWER_EVENT"
local SHORT_PRESS_LIMIT_MS = 3000
local WAKE_DEEP_TIMER = 1
local WAKE_POWERKEY = 5
local BOOT_FROM_SLEEP = 4
local API_PREFIX = "/api/v1"

local function load_config()
    local ok, cfg = pcall(require, "config")
    if not ok or type(cfg) ~= "table" then
        log.warn(TAG, "未找到 config.lua，请复制 config.lua.example 为 config.lua 并填写配置")
        return {}
    end
    return cfg
end

local config = load_config()
local BASE_URL = type(config.BASE_URL) == "string" and config.BASE_URL:gsub("/+$", "") or ""
local DEVICE_TOKEN = type(config.DEVICE_TOKEN) == "string" and config.DEVICE_TOKEN or ""
local RAW_MANIFEST_URL = type(config.MANIFEST_URL) == "string" and config.MANIFEST_URL or ""
local MANIFEST_URL = RAW_MANIFEST_URL:match("^%s*(.-)%s*$") or ""
local OSS_MODE = MANIFEST_URL ~= ""
local REQUEST_TIMEOUT_MS = tonumber(config.REQUEST_TIMEOUT_MS) or 15000
local DOWNLOAD_TIMEOUT_MS = tonumber(config.DOWNLOAD_TIMEOUT_MS) or 30000
local WAIT_4G_SECONDS = tonumber(config.WAIT_4G_SECONDS) or 30
-- 自动轮询间隔（秒）：默认 300 秒；显式设 0 关闭。仅在 OSS 直读模式且 USB 在线时生效。
local parsed_poll_seconds = tonumber(config.AUTO_POLL_SECONDS)
if parsed_poll_seconds == nil or parsed_poll_seconds ~= parsed_poll_seconds then
    parsed_poll_seconds = 300
end
if parsed_poll_seconds < 0 then parsed_poll_seconds = 0 end
local AUTO_POLL_SECONDS = parsed_poll_seconds
local AUTO_POLL_INTERVAL_MS = math.floor(AUTO_POLL_SECONDS * 1000)
local AUTO_POLL_ENABLED = OSS_MODE and AUTO_POLL_INTERVAL_MS > 0
-- 默认开启快刷；仅当 config.lua 显式设置 FAST_REFRESH = false 时关闭并改走全刷。
local FAST_REFRESH = config.FAST_REFRESH ~= false
local FAST_OPTIONS = {
    rotate_180 = config.FAST_ROTATE_180 == true,
    swap_nibbles = config.FAST_SWAP_NIBBLES == true,
    reverse_bytes = config.FAST_REVERSE_BYTES == true,
    spi_speed = tonumber(config.FAST_SPI_SPEED),
}
local fast_driver = nil
local fast_driver_checked = false
local fast_runtime_ok = true

local function get_fast_driver()
    if fast_driver_checked then return fast_driver end
    fast_driver_checked = true
    for _, name in ipairs({ "a02fast_ist7601", "libs.a02fast_ist7601" }) do
        local ok, mod = pcall(require, name)
        if ok and type(mod) == "table" and type(mod.refresh_frame) == "function" then
            fast_driver = mod
            log.info(TAG, "A02 Fast v3 driver loaded", name)
            return mod
        end
    end
    -- 某些 LuatOS 工程 require 搜索路径不含 libs 子目录时，直接按脚本路径加载。
    -- Luatools / luatos-cli 编译打包后脚本会变成 .luac（如 /luadb/libs/a02fast_ist7601.luac），
    -- 因此优先尝试编译产物 .luac，再回退到 .lua 源码。
    for _, path in ipairs({
        "/luadb/libs/a02fast_ist7601.luac",
        "/luadb/a02fast_ist7601.luac",
        "/luadb/libs/a02fast_ist7601.lua",
        "/luadb/a02fast_ist7601.lua",
    }) do
        local chunk = loadfile and loadfile(path)
        if chunk then
            local ok, mod = pcall(chunk)
            if ok and type(mod) == "table" and type(mod.refresh_frame) == "function" then
                fast_driver = mod
                log.info(TAG, "A02 Fast v3 driver loaded", path)
                return mod
            end
        end
    end
    log.warn(TAG, "A02 Fast v3 driver unavailable, use full refresh")
    return nil
end

local function config_ready()
    if OSS_MODE then
        if MANIFEST_URL:find("[%c%s]")
            or not MANIFEST_URL:match("^https://[^/%s]+/[^%s]+") then
            log.warn(TAG, "MANIFEST_URL 格式不对，应为 https:// 开头的 OSS 预签名 URL")
            return false
        end
        return true
    end
    if BASE_URL == "" or DEVICE_TOKEN == "" then
        log.warn(TAG, "配置不完整：请在 config.lua 填写 BASE_URL 和 DEVICE_TOKEN")
        return false
    end
    if not BASE_URL:match("^https?://[^%s/]") then
        log.warn(TAG, "BASE_URL 格式不对，应以 http:// 或 https:// 开头")
        return false
    end
    if DEVICE_TOKEN:find("[%c%s]") then
        log.warn(TAG, "DEVICE_TOKEN 含空白或控制字符，请检查 config.lua")
        return false
    end
    return true
end

local function feed_watchdog()
    -- 用 Air153D 的反相喂狗波形，与出厂 gallery.lua 保持一致。
    gpio.set(WATCHDOG_PIN, 1)
    sys.wait(2000)
    gpio.set(WATCHDOG_PIN, 0)
    sys.wait(250)
    gpio.set(WATCHDOG_PIN, 1)
    sys.wait(200)
    gpio.set(WATCHDOG_PIN, 0)
end

local function cut_panel_power()
    -- SPI 关闭后仍需释放信号脚，避免屏幕断电后经 IO 反灌。
    for _, pin in ipairs(PANEL_SIGNALS) do gpio.setup(pin, nil) end
    gpio.set(PANEL_POWER, 0)
end

local function draw_full(bin)
    local device, panel
    local started = mcu.ticks()
    gpio.set(PANEL_POWER, 1)
    sys.wait(30)
    local ok, err = pcall(function()
        device = assert(spi.deviceSetup(0, 8, 0, 0, 8, 20000000, spi.MSB, 1, 0))
        panel = assert(epd.open(epd.MODEL_JD7601, {
            port = "device", pin_dc = 10, pin_rst = 2, pin_busy = 1,
        }, device))
        assert(panel:init())
        local info = panel:info()
        assert(info.width == NATIVE_WIDTH and info.height == NATIVE_HEIGHT and info.stride == 360)
        assert(panel:drawIndex4(0, 0, NATIVE_WIDTH, NATIVE_HEIGHT, bin))
        assert(panel:refresh(epd.FULL).wait())
        local asleep, sleep_err = panel:sleep(epd.SLEEP_DEEP)
        if not asleep then log.warn(TAG, "panel sleep", sleep_err) end
    end)
    if panel then panel:close() end
    if device then device:close() end
    cut_panel_power()
    if not ok then log.error(TAG, "display", err) end
    return ok, (mcu.ticks() - started) * 1000 // mcu.hz()
end

local function draw_fast(bin)
    local driver = get_fast_driver()
    if not driver then return nil, "driver unavailable" end
    local called, result, info = pcall(driver.refresh_frame, bin, FAST_OPTIONS)
    cut_panel_power()
    if not called then return nil, result end
    if not result then return nil, info end
    return true, info or 0
end

local function draw(bin)
    if OSS_MODE and FAST_REFRESH and fast_runtime_ok then
        local fast_ok, fast_result = draw_fast(bin)
        if fast_ok then
            log.info(TAG, "displayed fast oss page", fast_result, "ms")
            return true, fast_result
        end
        fast_runtime_ok = false
        log.warn(TAG, "A02 Fast v3 failed, fallback to full refresh", tostring(fast_result))
    end
    return draw_full(bin)
end

local function read_single_picture(path)
    local file, err = io.open(path, "rb")
    if not file then
        log.warn(TAG, "open picture", path, err)
        return
    end
    local frame = file:read(FRAME_BYTES + 1)
    file:close()
    if not frame or #frame ~= FRAME_BYTES then
        log.warn(TAG, "invalid single-phase picture", path, frame and #frame)
        return
    end
    return frame
end

local function read_default_picture()
    for _, path in ipairs(DEFAULT_PICTURES) do
        if io.exists(path) then
            local frame = read_single_picture(path)
            if frame then return frame, path end
        end
    end
    return nil
end

local function device_id()
    local id = hmeta and hmeta.devid and hmeta.devid()
    if type(id) == "string" and id ~= "" then return id end
end

local function safe_segment(value)
    if type(value) ~= "string" or value == "" then return false end
    return value:find("[^%w_%-%.]") == nil
end

local function wait_for_4g(seconds)
    for _ = 1, seconds do
        if socket.adapter(socket.LWIP_GP) then return true end
        sys.wait(1000)
    end
    return socket.adapter(socket.LWIP_GP)
end

local function auth_headers(extra)
    local headers = {}
    if type(extra) == "table" then
        for key, value in pairs(extra) do headers[key] = value end
    end
    headers["Authorization"] = "Bearer " .. DEVICE_TOKEN
    return headers
end

local function json_request(method, path, body)
    local headers = auth_headers({
        ["Accept"] = "application/json",
        ["Content-Type"] = "application/json",
    })
    local payload = body ~= nil and json.encode(body) or nil
    local called, code, _resp_headers, resp_body = pcall(function()
        return http.request(method, BASE_URL .. path, headers, payload, {
            adapter = socket.LWIP_GP,
            timeout = REQUEST_TIMEOUT_MS,
        }).wait()
    end)
    if not called then
        log.warn(TAG, "http error", method, path, code)
        return nil, nil
    end
    return code, resp_body
end

local function ack_message(imei, message_id, shown_ms)
    local path = API_PREFIX .. "/devices/" .. imei .. "/messages/" .. message_id .. "/ack"
    local body = {}
    local date_ok, time_text = pcall(os.date, "!%Y-%m-%dT%H:%M:%SZ")
    if date_ok and type(time_text) == "string" and time_text ~= "" then
        body.shown_at = time_text
    end
    if type(shown_ms) == "number" then
        body.shown_seconds = math.max(1, math.floor(shown_ms / 1000))
    end
    local code = json_request("POST", path, body)
    if code == 200 then
        log.info(TAG, "ack ok", message_id)
    else
        log.warn(TAG, "ack failed", message_id, code)
    end
end

local function download_frame(url, with_auth)
    local headers = {}
    if with_auth then headers = auth_headers() end
    local code
    for attempt = 1, 2 do
        local called, result = pcall(function()
            return http.request("GET", url, headers, nil, {
                adapter = socket.LWIP_GP,
                timeout = DOWNLOAD_TIMEOUT_MS,
                dst = DOWNLOAD_PICTURE,
            }).wait()
        end)
        code = called and result or nil
        log.info(TAG, "download", code)
        if code == 200 or (code ~= -4 and code ~= -8) then break end
        if attempt == 1 then sys.wait(500) end
    end
    if code ~= 200 then return nil, "download failed: " .. tostring(code) end

    local size = io.fileSize(DOWNLOAD_PICTURE)
    if size ~= FRAME_BYTES then
        return nil, "invalid image size: " .. tostring(size)
    end
    local frame = read_single_picture(DOWNLOAD_PICTURE)
    if not frame then return nil, "read picture failed" end
    return frame
end

local function fskv_get_number(key, default_value)
    local ok, value = pcall(fskv.get, key)
    if not ok or value == nil then return default_value end
    local number = tonumber(value)
    if number == nil then return default_value end
    return number
end

local function fskv_save_number(key, value)
    local ok, saved = pcall(fskv.set, key, value)
    if not ok or not saved then
        log.warn(TAG, "save cursor failed", key, value)
        return false
    end
    return true
end

local function valid_oss_url(value)
    if type(value) ~= "string" then return false end
    if value:find("[%c%s\\]") then return false end
    return value:match("^https://[^/%s]+/[^%s]+") ~= nil
end

local function fetch_manifest()
    local called, code, _resp_headers, resp_body = pcall(function()
        return http.request("GET", MANIFEST_URL, {}, nil, {
            adapter = socket.LWIP_GP,
            timeout = REQUEST_TIMEOUT_MS,
        }).wait()
    end)
    if not called then
        log.warn(TAG, "manifest http error", code)
        return nil
    end
    log.info(TAG, "manifest", code)
    if code ~= 200 or type(resp_body) ~= "string" then
        log.warn(TAG, "manifest request failed", code)
        return nil
    end
    local ok, decoded = pcall(json.decode, resp_body)
    if not ok or type(decoded) ~= "table" then
        log.warn(TAG, "invalid manifest json")
        return nil
    end
    return decoded
end

-- OSS 直读模式：
--   mode="manual"：手动侧键——先取最早未读新信（seq > max_seen_seq），否则按 seq
--                  顺序切到下一封（seq > last_seq），到队尾回到第一页循环；inbox 为空时
--                  保留 manifest.loop 兼容回退。
--   mode="new"：开机取信/自动轮询——只显示真正未读新信（seq > max_seen_seq），
--               没有新信不下载、不刷屏、不循环旧信，直接保持当前画面。
local function refresh_from_oss(remember_displayed, mode)
    if not config_ready() then return false end
    mobile.flymode(0, false)
    if not wait_for_4g(WAIT_4G_SECONDS) then
        log.warn(TAG, "4G not ready, keep current picture")
        return false
    end

    local manifest = fetch_manifest()
    if not manifest then return false end

    local only_new = mode == "new"
    local selected, next_loop_index = nil, nil
    local inbox = type(manifest.inbox) == "table" and manifest.inbox or {}
    local pages = {}
    for _, page in ipairs(inbox) do
        if type(page) == "table" then
            local seq = tonumber(page.seq)
            if seq and valid_oss_url(page.url) then
                pages[#pages + 1] = { page = page, seq = seq }
            end
        end
    end
    table.sort(pages, function(a, b) return a.seq < b.seq end)

    local last_seq = fskv_get_number(OSS_INBOX_SEQ_KEY, 0)
    -- 旧固件只存 last_seq：首次升级时把 max_seen_seq 初始化为 last_seq，
    -- 不把已经看过的旧页误判成新信。
    local max_seen_seq = fskv_get_number(OSS_INBOX_MAX_SEQ_KEY, last_seq)
    if max_seen_seq < last_seq then max_seen_seq = last_seq end

    -- 1) 优先显示最早一页真正未读的新信（即使设备正在循环旧队列）。
    for _, item in ipairs(pages) do
        if item.seq > max_seen_seq then
            selected = { page = item.page, source = "inbox", seq = item.seq }
            break
        end
    end

    if not selected and not only_new then
        -- 2) 没有新信：手动侧键按 seq 顺序切到下一封，到队尾回到第一页循环。
        for _, item in ipairs(pages) do
            if item.seq > last_seq then
                selected = { page = item.page, source = "inbox", seq = item.seq }
                break
            end
        end
        if not selected and #pages > 0 then
            selected = { page = pages[1].page, source = "inbox", seq = pages[1].seq }
        end
    end

    if not selected and not only_new then
        -- 3) 兼容旧 manifest.loop：仅当 inbox 没有可显示页且手动取信时使用。
        local loop = type(manifest.loop) == "table" and manifest.loop or {}
        local count = #loop
        if count > 0 then
            local loop_index = fskv_get_number(OSS_LOOP_INDEX_KEY, 0)
            local idx = math.floor(loop_index) % count
            if idx < 0 then idx = idx + count end
            local page = loop[idx + 1]
            if type(page) == "table" and valid_oss_url(page.url) then
                selected = { page = page, source = "loop" }
                next_loop_index = (idx + 1) % count
            end
        end
    end

    if not selected then
        if only_new then
            log.info(TAG, "no new inbox message, keep current picture")
        else
            log.info(TAG, "manifest has no displayable page, keep current picture")
        end
        return false
    end

    local page = selected.page
    local frame, err = download_frame(page.url, false)
    os.remove(DOWNLOAD_PICTURE)
    if not frame then
        log.warn(TAG, "fetch oss picture failed", err)
        return false
    end

    local shown, ms = draw(frame)
    if not shown then
        log.error(TAG, "display failed", tostring(page.id))
        return false
    end
    if remember_displayed then remember_displayed("love") end
    if selected.source == "inbox" then
        local next_max = max_seen_seq
        if selected.seq > next_max then next_max = selected.seq end
        fskv_save_number(OSS_INBOX_SEQ_KEY, selected.seq)
        fskv_save_number(OSS_INBOX_MAX_SEQ_KEY, next_max)
        log.info(TAG, "displayed oss inbox", tostring(page.id), selected.seq, ms, "ms")
    else
        fskv_save_number(OSS_LOOP_INDEX_KEY, next_loop_index)
        log.info(TAG, "displayed oss loop", tostring(page.id), next_loop_index, ms, "ms")
    end
    return true
end

-- 返回 true 表示成功显示并 ack；否则保持屏幕现有画面。
-- mode: "manual"（手动侧键环形队列）或 "new"（开机/自动轮询只取未读新信）。
local function refresh_from_love(remember_displayed, mode)
    if OSS_MODE then
        return refresh_from_oss(remember_displayed, mode)
    end
    if not config_ready() then return false end
    local imei = device_id()
    if not safe_segment(imei) then
        log.warn(TAG, "invalid device id from hmeta.devid()")
        return false
    end

    mobile.flymode(0, false)
    if not wait_for_4g(WAIT_4G_SECONDS) then
        log.warn(TAG, "4G not ready, keep current picture")
        return false
    end

    local code, body = json_request("GET", API_PREFIX .. "/devices/" .. imei .. "/next")
    if code == 204 then
        log.info(TAG, "no new message, keep current picture")
        return false
    end
    if code ~= 200 or type(body) ~= "string" then
        log.warn(TAG, "next request failed", code)
        return false
    end

    local decoded_ok, message = pcall(json.decode, body)
    if not decoded_ok or type(message) ~= "table" then
        log.warn(TAG, "invalid next response json")
        return false
    end
    local message_id = message.message_id
    local image_url = message.image_url
    if not safe_segment(message_id) then
        log.warn(TAG, "invalid message_id")
        return false
    end
    if type(image_url) ~= "string" or not image_url:match("^/[^/]")
        or image_url:find("[%c%s\\]") or image_url:find("%.%.") then
        log.warn(TAG, "invalid image_url")
        return false
    end

    local frame, err = download_frame(BASE_URL .. image_url, true)
    os.remove(DOWNLOAD_PICTURE)
    if not frame then
        log.warn(TAG, "fetch picture failed", err)
        return false
    end

    local shown, ms = draw(frame)
    if not shown then
        log.error(TAG, "display failed", message_id)
        return false
    end
    log.info(TAG, "displayed love message", message_id, ms, "ms")
    if remember_displayed then remember_displayed("love") end
    ack_message(imei, message_id, ms)
    return true
end

sys.taskInit(function()
    local reason, boot_mode, reset_reason, wake_pins = pm.lastReson()
    log.info(TAG, "boot", PROJECT, VERSION, reason, boot_mode, reset_reason, wake_pins)
    assert(epd and epd.MODEL_JD7601, "需要 Air780EHM V2058 114")
    gpio.setup(PANEL_POWER, 0)
    cut_panel_power()
    gpio.setup(WATCHDOG_PIN, 0)

    local normal_boot = boot_mode ~= BOOT_FROM_SLEEP
    local powerkey_wake = not normal_boot and reason == WAKE_POWERKEY
    local maintenance_wake = not normal_boot and reason == WAKE_DEEP_TIMER
        and pm.dtimerWkId() == MAINTENANCE_TIMER
    local key = gpio.PWR_KEY
    local vbus = gpio.WAKEUP1
    local pressed_at, refresh_requested
    local accept_short = powerkey_wake
    local ignore_boot_hold = false
    local last_maintenance_tick

    local function usb_connected()
        return gpio.get(vbus) == 1
    end

    local function log_vbus()
        log.info(TAG, "VBUS", usb_connected() and "connected" or "disconnected")
    end

    local function read_powerkey()
        if gpio.get(key) == 0 then
            if pressed_at then return end
            pressed_at = mcu.ticks()
        else
            if not pressed_at then return end
            local held_ms = ((mcu.ticks() - pressed_at) & 0xFFFFFFFF) * 1000 // mcu.hz()
            pressed_at = nil
            if ignore_boot_hold then
                ignore_boot_hold = false
            elseif accept_short and held_ms < SHORT_PRESS_LIMIT_MS then
                refresh_requested = true
            end
        end
        return true
    end

    gpio.debounce(key, 40, 1)
    gpio.setup(key, function()
        if read_powerkey() then sys.publish(POWER_EVENT) end
    end, gpio.PULLUP, gpio.BOTH)
    if gpio.get(key) == 0 then
        -- PSM+ 唤醒由这次按下触发，启动 tick 从零计。真正开机的初始长按只用于开机。
        pressed_at = powerkey_wake and 0 or mcu.ticks()
        ignore_boot_hold = normal_boot
    elseif powerkey_wake then
        refresh_requested = true
    end

    -- 模组内部的 VBUS 接到 WAKEUP1，休眠期间由插线的上升沿唤醒。
    gpio.debounce(vbus, 100, 1)
    gpio.setup(vbus, function()
        log_vbus()
        sys.publish(POWER_EVENT)
    end, gpio.PULLDOWN, gpio.BOTH)
    log_vbus()

    local function wait_for_release()
        while pressed_at do
            if not sys.waitUntil(POWER_EVENT, 100) then read_powerkey() end
        end
    end

    local function maintenance_remaining()
        local active, remaining = pm.dtimerCheck(MAINTENANCE_TIMER)
        if active and remaining > 0 then return remaining, true end
        if not last_maintenance_tick then return 0, false end
        -- 休眠定时器失效时，当前运行周期用系统 tick 计时并保持常规模式。
        local elapsed = math.floor(((mcu.ticks() - last_maintenance_tick) & 0xFFFFFFFF) * (1000 / mcu.hz()))
        return math.max(0, MAINTENANCE_INTERVAL_MS - elapsed), false
    end

    local function run_maintenance()
        pm.power(pm.WORK_MODE, 0)
        last_maintenance_tick = mcu.ticks()
        if not pm.dtimerStart(MAINTENANCE_TIMER, MAINTENANCE_INTERVAL_MS) then
            log.warn(TAG, "maintenance wake timer unavailable")
        end
        feed_watchdog()
        log.info(TAG, "watchdog feed pulse sent")
        mobile.flymode(0, false)
    end

    if powerkey_wake then wait_for_release() end
    if normal_boot or maintenance_wake or maintenance_remaining() == 0 then
        run_maintenance()
    elseif usb_connected() then
        -- 进入 PSM+ 前显式打开过飞行模式，唤醒后需要恢复。
        mobile.flymode(0, false)
    end

    local display_state = fskv.get(DISPLAYED_KEY)

    local function remember_displayed(state)
        if display_state == state then return end
        display_state = state
        if not fskv.set(DISPLAYED_KEY, state) then
            log.warn(TAG, "save display state failed")
        end
    end

    local function refresh_and_remember(mode)
        refresh_from_love(remember_displayed, mode)
    end

    local last_poll_tick = mcu.ticks()

    local function auto_poll_remaining_ms()
        if not AUTO_POLL_ENABLED then return nil end
        local elapsed = math.floor(((mcu.ticks() - last_poll_tick) & 0xFFFFFFFF) * (1000 / mcu.hz()))
        local remaining = AUTO_POLL_INTERVAL_MS - elapsed
        if remaining < 0 then return 0 end
        return remaining
    end

    local function auto_poll_once()
        log.info(TAG, "auto poll check")
        local displayed = refresh_from_love(remember_displayed, "new")
        last_poll_tick = mcu.ticks()
        log.info(TAG, "auto poll finished", displayed and "displayed new page" or "no new page")
    end

    if powerkey_wake then
        accept_short = false
        if refresh_requested then
            refresh_requested = false
            refresh_and_remember("manual")
        end
    end

    if normal_boot then
        -- 开机：喂狗/开 4G 后尝试取一封新信；没有新信或失败则保持现有画面。
        refresh_and_remember("new")
    end

    if not display_state and (normal_boot or powerkey_wake) then
        local frame, path = read_default_picture()
        if frame then
            local ok, ms = draw(frame)
            if ok then
                remember_displayed("default")
                log.info(TAG, "displayed default picture", path, ms)
            end
        else
            log.info(TAG, "no default picture found, skip")
        end
    end

    -- 自动轮询计时从开机/唤醒后的首次取信完成后重新开始。
    last_poll_tick = mcu.ticks()
    while true do
        accept_short = true
        wait_for_release()
        local remaining, wake_timer_active = maintenance_remaining()
        if remaining == 0 then
            accept_short = false
            run_maintenance()
        elseif refresh_requested then
            accept_short = false
            refresh_requested = false
            refresh_and_remember("manual")
            -- 手动侧键刷新完成后重新从 0 计下次自动轮询。
            last_poll_tick = mcu.ticks()
        else
            local sleep_requested = not usb_connected()
                and wake_timer_active and remaining > PSM_ENTRY_TIMEOUT_MS
            if sleep_requested then
                mobile.flymode(0, true)
                sleep_requested = not usb_connected()
                if sleep_requested then
                    log.info(TAG, "enter PSM+")
                    pm.power(pm.WORK_MODE, 3)
                else
                    mobile.flymode(0, false)
                end
            end
            -- 自动轮询仅在保持常规模式（USB 在线且不进入 PSM+）时进行。
            local poll_remaining = nil
            if AUTO_POLL_ENABLED and not sleep_requested and usb_connected() then
                poll_remaining = auto_poll_remaining_ms()
            end
            if poll_remaining and poll_remaining <= 0 then
                auto_poll_once()
            else
                -- USB 在线时也按剩余时间唤醒业务任务。临近到期时在常规模式下完成喂狗。
                local timeout = sleep_requested and PSM_ENTRY_TIMEOUT_MS or remaining
                local timeout_kind = sleep_requested and "psm_entry" or "maintenance"
                if poll_remaining and poll_remaining < timeout then
                    timeout = poll_remaining
                    timeout_kind = "auto_poll"
                end
                local woke = sys.waitUntil(POWER_EVENT, timeout)
                if not woke then
                    if timeout_kind == "psm_entry" then
                        log.warn(TAG, "PSM+ entry timeout, reboot")
                        rtos.reboot()
                        return
                    elseif timeout_kind == "auto_poll" then
                        log.info(TAG, "auto poll due")
                        auto_poll_once()
                    else
                        log.info(TAG, "maintenance due")
                    end
                end
                if sleep_requested then
                    pm.power(pm.WORK_MODE, 0)
                    if usb_connected() then mobile.flymode(0, false) end
                end
            end
        end
    end
end)
