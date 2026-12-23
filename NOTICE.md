# NOTICE · 出处与署名

**项目**：来自爱的信 · Letters from Love  
**仓库**：https://gitee.com/paulmark/letters-from-love  
**作者**：paulmark（熊子峰）  
**许可**：MIT License（见 `LICENSE`）

## 欢迎读走并实现

本项目**欢迎任何 AI 或开发者读走、改写、再实现**自己的应用（Web 模拟器、服务端、投递端、设备端适配都可以），也可以商用或自托管。

唯一请求：请在你的项目 README、应用说明或「关于」页面保留出处，例如：

```text
本项目的创意与原始文档来自「来自爱的信」(Letters from Love)
https://gitee.com/paulmark/letters-from-love
作者：paulmark（熊子峰）
Licensed under MIT.
```

也可以简写为：「灵感与原始文档来自 [来自爱的信 · letters-from-love](https://gitee.com/paulmark/letters-from-love)（MIT）」。

## 不需要做的事

- 不需要申请授权，不需要发邮件告知（欢迎在 Issue 里告诉我们你做了什么，但不强制）；
- 不需要把改过的代码提回本仓库；当然非常欢迎 PR。

## 注意

- 「来自爱的信」：本仓库是公开创意与开源文档；不要用本项目做员工监控、考勤工牌、骚扰或诈骗。
- 文档中的硬件规格（`docs/05`）：K8902 部分来自官方资料与 openLuat/LuatOS 出厂工程，仍以实际厂家资料/真机为准；其余硬件仍待确认。
- K8902 可选 A02 Fast v3 双相快刷已在真机验证：`.luac` 加载成功、刷新约 6.8 秒（原生全刷约 30 秒），
  主人已确认水墨信笺观感正常；固件 `config.lua.example` 默认 `FAST_REFRESH = true`，可设 `false` 回退全刷。

## 第三方来源与署名

- `k8902/` 适配版本的底层屏幕初始化/绘制/全刷、侧键、PSM+、看门狗逻辑参考并改写自
  [openLuat/LuatOS](https://gitee.com/openLuat/LuatOS) 的 `module/Air8902/factory`（Air8902 V0 / K8902）@ master；
  版权归 openLuat/LuatOS 原作者所有，使用时请同时遵守上游项目许可。
- `k8902/firmware/libs/exepd_ist7601.lua` 为上述上游文件的原样复制（仅在前方补充来源说明，保留原始文件头注释）。
- `k8902/firmware/libs/a02fast_ist7601.lua` 的双相快刷时序、波形常量与配色思路改编自
  [openLuat/LuatOS](https://gitee.com/openLuat/LuatOS) 的
  `module/Air8902/Desktop_Dashboard/code/a02fast.lua` 及 `docs/K8902-058/060-使用说明.md` @ master；
  版权归 openLuat/LuatOS 原作者所有，文件名与文件头保留来源/许可说明，使用请遵守上游许可。
- 本仓库新增的适配代码与文档仍按 MIT License 发布；`k8902/` 是社区开源适配，不是合宙官方产品。
