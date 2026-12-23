-- K8902 双相快刷驱动（A02 Fast v3 时序 + JD7601 原生 172800 字节六色帧转换）
-- 移植/改编自 openLuat/LuatOS：
--   https://github.com/openLuat/LuatOS/tree/master/module/Air8902/Desktop_Dashboard/code/a02fast.lua
--   以及 module/Air8902/Desktop_Dashboard/docs/K8902-058/060 使用说明（A02 Fast v3）。
-- 版权归 openLuat/LuatOS 原作者所有；遵循上游项目许可。
--
-- 本文件只保留 A02 Fast v3 双相波形/刷新时序与「原生六色帧 -> A/B 两相缓冲」转换，
-- 不依赖 font_metrics/Canvas：
--   * 输入：与 render.py 一致的 172800 字节 6 色 4-bit 帧（720x480 逻辑缓冲，合法索引 0/1/2/3/5/6）
--   * 转换：每个原生字节含两个合法颜色半字节（共 36 种组合），查表得到 A/B 两相各 172800 字节；
--     039/058 约定：按物理帧顺序直接转换，不再套坐标旋转；默认与全刷朝向一致。
--   * 输出：清底 WF -> A 相 WA -> B 相 WB 的双相快刷（参考板约 6.4 秒，K8902 以实测为准）。
--   * 快刷异常（BUSY 超时/SPI 短写/帧非法等）由调用方 fromlove.lua 捕获并回退全刷。
local M = {}
local sys = require("sys")

local PIN_PWR, PIN_DC, PIN_RST, PIN_BUSY = 22, 10, 2, 1
local SPI_ID, PIN_CS = 0, 8
local SPI_SPEED = 2000000
local W, H, STRIDE = 480, 720, 360
local PHASE_BYTES = W * STRIDE -- 172800
local BLOCK_BYTES = 2880
local BLOCKS = PHASE_BYTES // BLOCK_BYTES -- 60

local WAVE_FULL = "00000000000000eff3ff7d7dfffdefffffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefbbff7d7dfffdefffffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefbbff7d7dfffdefffffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefbbff7d7dfffdefffffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefbbff7d7dfffdefffffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefbbff7d7dfffdefffffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefbbff7d7dfffdefffffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefbbff7d7dfffdefffffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefbbff7d7dfffdefffffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
local WAVE_A = "00000000000000eff3ffef6dffef24ffffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefbbbaef7fffefeffdffefefbbfb7fafffef7fbfffefeff7f7efbfff3feffeffefeff7ff6fffffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefbbbaef7fffef2f7fffefeffc9fef2fffef6f7fffefeffcdfef2fffef3fefff6fefdfd73f3fffefedffffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefbbbaef7fffef2f7fffef7ffc9fef2fffef6f7fffefeffcdfef2fffef3fefff6fefdfff3f7fffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefbbbbef7fffefbfafffefbffcf7effdffef7fffffefeffcf7ef2fffef6f7fffefeff7ff6f6fffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefbbbbef7fffef2f7fffef6ffdf7ef7dffef7fffffefeffcf7ef2fffef6f6fffefeff7ff6f2fffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefbbbbef6dffef7fafffbfefb9b9efbfffafefedffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefbbfbbffdffef7fefffefeff7fbbfefffef7fefff7fefd5be6fbfffefef6fffefefb9fdbfefffefbf3fffefeff3bbefbfffef3fefffefefbdd76f7fffef3fffffefffffffffffffffffffffffffffffffffffffffffffffefbbb9efafff7f7f7dff6feffbfbbfefff7fedfdffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
local WAVE_B = "00000000000000effffffdffffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffeff7ff3f7fffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffeff3ff3f7fffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefd7ff6fafffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffeffffffdffffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefdfff6fafffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffefdbffaf6fffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffeffbff7f3fffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffeffbffbfbfffefffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"

-- 逻辑色 -> 双相码: 黑0 白23 深红44 黄62 蓝32 亮绿53（红绿深色取自参考板 Fast-64 色表，真机需实测）
local CODE = { [0] = 0, [1] = 23, [2] = 44, [3] = 62, [5] = 32, [6] = 53, [7] = 51 }
local AV, BV = {}, {}
for i = 0, 7 do
    local c = CODE[i] or 0
    AV[i] = c >> 3
    BV[i] = c & 7
end

local VALID_COLOR = { [0] = true, [1] = true, [2] = true, [3] = true, [5] = true, [6] = true }
local SOURCE_VALID = {}
local MAP_A, MAP_B, SWAP_MAP = {}, {}, {}
for hi = 0, 15 do
    for lo = 0, 15 do
        local b = (hi << 4) | lo
        local ch = string.char(b)
        SWAP_MAP[ch] = string.char((lo << 4) | hi)
        if VALID_COLOR[hi] and VALID_COLOR[lo] then
            SOURCE_VALID[b] = true
            MAP_A[ch] = string.char((AV[hi] << 4) | AV[lo])
            MAP_B[ch] = string.char((BV[hi] << 4) | BV[lo])
        end
    end
end

local function hex2bin(hex)
    return (hex:gsub("..", function(p) return string.char(tonumber(p, 16)) end))
end

local WF, WA, WB
local panel = {}

local function ms_since(t0)
    return ((mcu.ticks() - t0) & 0xFFFFFFFF) * 1000 // mcu.hz()
end

local function send(level, bytes)
    panel.dc(level)
    local n = panel.device:send(bytes)
    if n ~= #bytes then error("SPI short write " .. tostring(n) .. "/" .. #bytes) end
end

local function cmd(op, param)
    send(0, string.char(op))
    if param then send(1, string.char(param)) end
end

local function wait_level(level, tries, stage)
    for _ = 1, tries do
        if panel.busy() == level then return end
        sys.wait(1)
    end
    error(stage .. " BUSY timeout waiting for " .. level)
end

local function cycle(op, param, stage)
    cmd(op, param)
    wait_level(0, 1000, stage)
    local t0 = mcu.ticks()
    wait_level(1, 60000, stage)
    local ms = ms_since(t0)
    sys.wait(10)
    return ms
end

-- JD7601 电源命令只需确认空闲；刷新命令必须观察完整 BUSY 低、高周期。
local function power_cycle(op, param, stage)
    cmd(op, param)
    local initial = panel.busy()
    sys.wait(10)
    wait_level(1, 60000, stage)
    sys.wait(10)
    log.info("fast", stage, "initial BUSY", initial, "idle")
end

local function pon() power_cycle(0x04, nil, "PON") end
local function pof() power_cycle(0x02, 0, "POF") end

local function drf(stage)
    local ms = cycle(0x12, 0, stage)
    log.info("fast", stage, "drf", ms, "ms")
end

local function load_wave(bytes)
    cmd(0x00, 0x0F) -- PSR 命令后跟两个数据字节 0F A9
    send(1, string.char(0xA9))
    cmd(0x20, nil)
    send(1, bytes)
end

local ZEROS = string.rep(string.char(0), BLOCK_BYTES)

function M.power_on(opts)
    local speed = (opts and tonumber(opts.spi_speed)) or SPI_SPEED
    if speed <= 0 then speed = SPI_SPEED end
    gpio.setup(PIN_PWR, 0)
    gpio.set(PIN_PWR, 0)
    sys.wait(50)
    gpio.set(PIN_PWR, 1)
    sys.wait(80)
    panel.device = assert(spi.deviceSetup(SPI_ID, PIN_CS, 0, 0, 8, speed, spi.MSB, 1, 0),
        "spi.deviceSetup failed")
    -- GPIO10 同时是 SPI0_MISO 和屏幕 DC，SPI 初始化后重新配置控制脚。
    panel.busy = gpio.setup(PIN_BUSY, nil)
    panel.dc = gpio.setup(PIN_DC, 1)
    panel.rst = gpio.setup(PIN_RST, 1)
    log.info("fast", "SPI ready, GPIO10 restored as DC output")
    WF = WF or hex2bin(WAVE_FULL)
    WA = WA or hex2bin(WAVE_A)
    WB = WB or hex2bin(WAVE_B)
    for _ = 1, 2 do
        panel.rst(0); sys.wait(20); panel.rst(1); sys.wait(10)
    end
    wait_level(1, 60000, "reset")
    cmd(0xE9, 1)
    sys.wait(10)
    wait_level(1, 60000, "init")
    cmd(0x30, 4)
    cmd(0x41, 0)
    cmd(0xE0, 2)
    cmd(0xE6, 25)
    log.info("fast", "SPI device half-duplex, speed", speed)
end

function M.power_off()
    if panel.device then
        pcall(panel.device.close, panel.device)
        panel.device = nil
    end
    pcall(gpio.set, PIN_PWR, 0)
end

-- 原生 172800 字节帧 -> A/B 两相缓冲（36 种合法原生字节组合查表，按物理帧顺序直接转换）
local function validate_native_frame(frame)
    if type(frame) ~= "string" then
        error("native frame must be string")
    end
    if #frame ~= PHASE_BYTES then
        error(string.format("native frame size must be %d, got %d", PHASE_BYTES, #frame))
    end
    for i = 1, #frame do
        if not SOURCE_VALID[frame:byte(i)] then
            error(string.format("invalid native color byte 0x%02X at %d", frame:byte(i), i))
        end
    end
end

local function apply_orientation(frame, opts)
    if type(opts) ~= "table" then return frame end
    if opts.rotate_180 or opts.reverse_bytes then
        frame = frame:reverse()
    end
    if opts.rotate_180 or opts.swap_nibbles then
        frame = frame:gsub(".", SWAP_MAP)
    end
    return frame
end

function M.from_native(frame, opts)
    validate_native_frame(frame)
    local source = apply_orientation(frame, opts)
    local phase_a = source:gsub(".", MAP_A)
    local phase_b = source:gsub(".", MAP_B)
    if #phase_a ~= PHASE_BYTES or #phase_b ~= PHASE_BYTES then
        error("phase buffer size mismatch")
    end
    return phase_a, phase_b
end
M.native_to_phases = M.from_native

local function send_plane(phase)
    cmd(0x10, nil)
    wait_level(1, 60000, "frame")
    for offset = 1, PHASE_BYTES, BLOCK_BYTES do
        local block = phase:sub(offset, offset + BLOCK_BYTES - 1)
        assert(#block == BLOCK_BYTES, "short frame block")
        send(1, block)
    end
end

-- 刷屏主入口：输入 172800 字节原生帧，成功返回 true, total_ms；失败返回 nil, err。
function M.refresh_frame(frame, opts)
    local phase_a, phase_b = M.from_native(frame, opts)
    local total_ms
    local ok, err = pcall(function()
        M.power_on(opts)
        local t0 = mcu.ticks()
        -- 1) 清底
        load_wave(WF)
        cmd(0x10, nil)
        wait_level(1, 60000, "frame")
        for _ = 1, BLOCKS do send(1, ZEROS) end
        pon()
        drf("clear")
        pof()
        local t_clear = ms_since(t0)
        -- 2) A 相
        local t1 = mcu.ticks()
        load_wave(WA)
        send_plane(phase_a)
        pon()
        drf("A")
        local t_a = ms_since(t1)
        -- 3) B 相
        local t2 = mcu.ticks()
        load_wave(WB)
        send_plane(phase_b)
        drf("B")
        pof()
        local t_b = ms_since(t2)
        total_ms = ms_since(t0)
        log.info("fast", "clear", t_clear, "A", t_a, "B", t_b, "total", total_ms)
    end)
    local off_ok, off_err = pcall(M.power_off)
    if not ok then return nil, tostring(err) end
    if not off_ok then return nil, "power off failed: " .. tostring(off_err) end
    return true, total_ms
end

return M
