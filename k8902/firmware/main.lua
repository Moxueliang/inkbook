-- 来自爱的信 · Letters from Love · 合宙 K8902（Air8902 V0 / Air780EHM）适配 v0.2
-- 基于 openLuat/LuatOS module/Air8902/factory 出厂工程改写，仅用于开源项目演示；
-- A02 Fast v3 快刷已在真机验证（约 6.8 秒，观感正常，默认开启）；其余流程与校准请先阅读 k8902/README.md。
-- v0.2.2：OSS 直读模式默认启用 A02 Fast v3 双相快刷（真机实测约 6.8 秒，config.FAST_REFRESH=false 可回退全刷）；
--          保留 Luatools/luatos-cli 编译为 .luac 时驱动加载（loadfile 优先 /luadb/libs/*.luac）。
PROJECT = "LettersFromLove"
VERSION = "0.2.2"

sys = require("sys")

assert(fskv.init(), "K8902 fskv init failed")
assert(pm.power(pm.WORK_MODE, 0), "K8902 normal power mode failed")

log.info("main", PROJECT, VERSION, "来自爱的信 K8902 适配模式")
require("fromlove")

sys.run()
