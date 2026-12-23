-- 墨书 · InkBook · 合宙 K8902（Air8902 V0 / Air780EHM）适配 v0.2.6
-- 基于 openLuat/LuatOS module/Air8902/factory 出厂工程改写，仅用于开源项目演示；
-- A02 Fast v3 快刷已在真机验证（约 6.8 秒，观感正常，默认开启）；其余流程与校准请先阅读 k8902/README.md。
-- v0.2.2：OSS 直读模式默认启用 A02 Fast v3 双相快刷（真机实测约 6.8 秒，config.FAST_REFRESH=false 可回退全刷）；
--          保留 Luatools/luatos-cli 编译为 .luac 时驱动加载（loadfile 优先 /luadb/libs/*.luac）。
-- v0.2.3：OSS 直读模式插电/醒着时每 AUTO_POLL_SECONDS（默认 300 秒，0 关闭）自动查新信并快刷；
--          无新信只取 manifest，拔 USB 后仍进入 PSM+，自动轮询超时不误触发重启。
-- v0.2.4：最近 10 封新信环形队列；手动短按侧键总能切到下一封（新信优先，队尾回到第一页），
--          自动轮询/开机仍只推真正未读的新信。
-- v0.2.5：服务端新增本机回环管理 API（Flash Web 查看/编辑/删除最近 10 封环形队列，
--          默认 127.0.0.1:5002）；固件行为不变，仍沿用 v0.2.4 环形队列与快刷逻辑。
-- v0.2.6：品牌更名为「墨书 · InkBook」（仅用户可见文案/页脚/默认图与文档更新；
--          固件通信、fskv、接口与快刷/环形队列/自动轮询行为保持不变）。
PROJECT = "InkBook"
VERSION = "0.2.6"

sys = require("sys")

assert(fskv.init(), "K8902 fskv init failed")
assert(pm.power(pm.WORK_MODE, 0), "K8902 normal power mode failed")

log.info("main", PROJECT, VERSION, "墨书 K8902 适配模式")
require("fromlove")

sys.run()
