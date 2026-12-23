-- 来自爱的信 · Letters from Love · 合宙 K8902（Air8902 V0 / Air780EHM）适配 v0.2
-- 基于 openLuat/LuatOS module/Air8902/factory 出厂工程改写，仅用于开源项目演示；
-- 尚未在真机烧录验证，请先阅读 k8902/README.md。
-- v0.2.1：OSS 直读模式可选 A02 Fast v3 双相快刷（libs/a02fast_ist7601.lua，config.FAST_REFRESH）；
--          修复 Luatools/luatos-cli 编译为 .luac 时驱动加载（loadfile 优先 /luadb/libs/*.luac）。
PROJECT = "LettersFromLove"
VERSION = "0.2.1"

sys = require("sys")

assert(fskv.init(), "K8902 fskv init failed")
assert(pm.power(pm.WORK_MODE, 0), "K8902 normal power mode failed")

log.info("main", PROJECT, VERSION, "来自爱的信 K8902 适配模式")
require("fromlove")

sys.run()
