# 合宙 K8902 电子工牌适配（v0.2.5 MVP：大字信笺 + 默认 A02 Fast v3 快刷 + 最近 10 封新信环形队列 + 本地管理 API）

> 这是「来自爱的信」在 **合宙 K8902 电子工牌（Air8902 V0 / Air780EHM）** 上的第一个可烧录 MVP：
> LuatOS Lua 固件负责联网取图、刷六色墨水屏、侧键循环最近 10 封新信、插电/醒着时每 5 分钟自动查新信；Python 服务端负责把来信渲染成
> 172800 字节的 6 色 4-bit 点阵并投递到设备；v0.2.5 在本地服务端新增只绑定 `127.0.0.1` 的管理 API
> （默认 `127.0.0.1:5002`），供 Flash Web 服务端代理查看/编辑/删除最近 10 封新信环形队列。
>
> **重要：本版本已在真机验证 A02 Fast v3 快刷（`.luac` 加载成功、约 6.8 秒，主人已确认观感正常）并默认开启；
> 屏幕方向/半字节顺序、4G/PSM+ 时序、插电自动轮询日志等其余流程仍主要在模拟环境验证，真机继续调试时请按「已知限制」校准。**
> 请勿把它当成已经量产验证的完整固件。

本项目属于 [来自爱的信 · Letters from Love](../README.md)，遵循 MIT License；底层屏幕/低功耗逻辑改写自
[openLuat/LuatOS](https://gitee.com/openLuat/LuatOS) 的 `module/Air8902/factory` 出厂工程，来源署名见 [`NOTICE.md`](../NOTICE.md)。

![K8902 外壳效果图（白色外壳 + 宝贝来信）](preview/hero_shell.png)

> 外壳效果图：`preview/hero_shell.png` 与 `preview/with-shell/*_shell.png` 是把 480×720 样张合成到 K8902 官方白色外壳渲染图上（外壳底图来自合宙 K8902 使用手册，仅作效果示意；屏幕内画面为我们的渲染）。纯屏幕样张仍在 `preview/sample_*.png`。

---

## 1. 硬件规格与引脚（已确认事实）

以下信息来自 K8902 官方资料与 openLuat/LuatOS `module/Air8902/factory` @ master：

| 项目 | 说明 |
|---|---|
| 设备 | 合宙 K8902 电子工牌（硬件版本 Air8902 V0） |
| 主控 | Air780EHM，4G Cat.1 联网（SIM 卡），LuatOS Lua 5.3 |
| 屏幕 | JD7601，3.7 英寸六色墨水屏；物理 **480×720 竖屏** |
| 逻辑点阵缓冲区 | **720×480**（`panel:drawIndex4(0, 0, 720, 480, bin)`，出厂平台做竖横转换），stride **360** 字节/行 |
| 帧大小 | `720 × 480 / 2 = 172800` 字节，4-bit 六色索引，2 像素/字节 |
| 颜色索引 | `0x0` 黑、`0x1` 白、`0x2` 黄、`0x3` 红、`0x5` 蓝、`0x6` 绿（`0x4` 非法） |
| 刷新 | OSS 直读默认 A02 Fast v3 双相快刷（`FAST_REFRESH=true`，K8902 真机实测约 6.8 秒，主人已确认观感正常；设 `false` 可回退全刷约 30 秒）；之后 `panel:sleep(epd.SLEEP_DEEP)` |
| 自动查新信 | OSS 直读且 USB 在线/保持常规模式时每 `AUTO_POLL_SECONDS`（默认 300 秒，0 关闭）自动 GET manifest；只有 `seq > max_seen_seq` 的真正新信才下载快刷，无新信不刷屏、不循环旧信 |
| 侧键 | `gpio.PWR_KEY` 低电平按下；短按（< 3 秒）循环切到最近 10 封新信环形队列的下一封（未读新信优先，队尾回到第一页），长按用于开机/唤醒 |
| USB 检测 | `gpio.WAKEUP1`（VBUS 插入为高） |
| 外置看门狗 | GPIO24（喂狗反相波形见 `fromlove.lua` / 出厂 `gallery.lua`） |

### 引脚分配

| 功能 | 引脚 | 备注 |
|---|---|---|
| SPI0 CS | GPIO8 | `spi.deviceSetup(0, 8, ...)`，SPI0 20 MHz Mode 0 |
| SPI0 MOSI | GPIO9 | |
| SPI0 SCLK | GPIO11 | |
| 屏幕 DC | GPIO10 | |
| 屏幕 RST | GPIO2 | |
| 屏幕 BUSY | GPIO1 | |
| 屏幕电源 | GPIO22 | 断电前先释放 SPI 信号脚，避免 IO 反灌 |
| 侧键 | `gpio.PWR_KEY` | 低电平按下，内部上拉 + 40 ms 消抖 |
| USB 检测 | `gpio.WAKEUP1` | 插入 USB 时保持常规模式，不进入 PSM+ |
| 外置看门狗 | GPIO24 | 开机维护与 24 小时定时维护时喂狗 |

低功耗沿用出厂逻辑：USB 拔出且空闲时进入 PSM+（`pm.power(pm.WORK_MODE, 3)`）；插入 USB 保持常规模式；
24 小时维护定时器（`MAINTENANCE_TIMER = 2`）到期唤醒喂狗。自动轮询默认只在 USB 在线/醒着时生效，
拔掉 USB 后仍正常进入 PSM+，电池模式下仍靠短按侧键查看。

---

## 2. 目录结构

```text
k8902/
├── README.md                     # 本文件
├── firmware/                     # LuatOS Lua 设备端（Luatools 脚本目录）
│   ├── main.lua                  # 入口：PROJECT/VERSION、fskv、pm 电源模式、require("fromlove")、sys.run()
│   ├── fromlove.lua              # 业务模块：取信、下载、刷屏、ack、侧键、看门狗、PSM+
│   ├── config.lua.example        # 配置示例：复制为 config.lua 填 MANIFEST_URL（OSS 直读）或 BASE_URL/DEVICE_TOKEN
│   ├── libs/
│   │   ├── a02fast_ist7601.lua   # 默认 A02 Fast v3 双相快刷驱动（可设 FAST_REFRESH=false 回退；移植自 openLuat/LuatOS）
│   │   └── exepd_ist7601.lua     # 取自 openLuat/LuatOS Air8902 出厂工程（保留原始文件头与来源注释）
│   └── res/
│       └── default_love.bin      # 预置默认画面（172800 字节，首次开机无新信时显示）
├── server/                       # Python 3 + Pillow + Flask 本地渲染/投递服务
│   ├── render.py                 # 来信 → 6 色 4-bit 点阵 (.bin) + PNG 预览
│   ├── app.py                    # Flask + SQLite 本地 MVP 服务（发信、取信、下载、ack、本地管理 API）
│   ├── queue_state.py            # 环形队列持久化状态（letter_id / inbox_queue / 挤出与删除墓碑）与旧库迁移
│   ├── admin_queue.py            # 本地管理 API：队列查看/编辑/删除、重渲染与 OSS outbox 更新
│   ├── publish_lock.py           # 跨进程/线程发布锁（love_publish.lock），避免管理 API 与 daemon 并发写 manifest
│   ├── seed_letters.py           # 可选通用工具：批量导入 JSON 信件（loop=1；默认流程不导入历史信）
│   ├── oss_inbox.py              # 从 OSS 收件箱读取 Flash 笔记（V1 签名，纯标准库）
│   ├── upload_letters_to_oss.py  # 可选通用工具：把批量信件 JSON 上传到 OSS 收件箱
│   ├── publish_oss.py            # 本机渲染后发布 outbox/pages + manifest 与 MANIFEST_URL（持久环形队列只发布 active 成员）
│   ├── love_local_daemon.py      # 本机轮询：OSS inbox 同步 → 渲染入队 → 发布 OSS outbox
│   ├── test_fast_refresh.lua     # Lua 5.3 模拟测试：快刷帧转换/时序/回退/开关/旧服务端
│   ├── test_auto_poll.lua        # Lua 5.3 模拟测试：自动轮询/超时分类/手动重置/PSM+/维护
│   ├── test_ring_queue.lua       # Lua 5.3 模拟测试：最近 10 封新信环形队列/新信优先/裁剪回绕/自动轮询
│   ├── selftest.py               # 渲染自检 + API 全链路自检；可生成样例
│   ├── templates/send.html       # /send/<invite_token> 投递页
│   ├── requirements.txt          # Flask>=3.0、Pillow>=10.0
│   └── data/                     # 运行时 SQLite 与点阵文件（以及本机私有 JSON，已 gitignore，不提交）
└── preview/                      # 样例平滑预览 PNG（480×720）、hero_shell.png 与 with-shell/*_shell.png
```

---

## 3. 设备端固件说明

固件**不连接 EBOOK 平台**，也不依赖 `excloud`、`libfota3`、`httpplus`、`exmtn` 等出厂业务库，
只使用 Air780EHM 固件内置 API：`sys`、`http`、`json`、`socket`、`pm`、`fskv`、`gpio`、`hmeta`、`epd`、`spi`、`mcu`、`io`、`os`。

### 启动 / 取信流程

1. 正常开机、维护唤醒或 PSM+ 侧键唤醒后，`main.lua` 初始化 `fskv` 与常规电源模式并进入 `fromlove.lua`。
2. 开机 / 维护时执行一次喂狗并启动 24 小时维护定时器；`mobile.flymode(0, false)` 打开 4G。
3. 正常开机或侧键短按唤醒时（**OSS 直读模式**，即 `config.lua` 的 `MANIFEST_URL` 非空时优先）：
   - `GET {MANIFEST_URL}`（长期 HTTPS 预签名 URL，**不带 Authorization**）取 `outbox/manifest.json`，
     要求 `200` 且是合法 JSON；失败或空 manifest 保持当前画面；
   - `manifest.inbox` 是服务端维护的**最近 10 封新信环形队列**（新信进队、最旧整封挤出，
     多页信整封保留全部分页）。本地 `fskv` 记录 `love_oss_last_seq`（当前环形 cursor）与
     `love_oss_max_seq`（已见过的最大 seq，旧固件只存 `love_oss_last_seq` 时自动兼容初始化）；
   - **手动短按侧键**永远切到下一封并刷屏：先找 `seq > max_seen_seq` 的未读新信最早一页
     （新信优先，即使正在循环旧队列）；没有新信时按 seq 顺序找 `seq > last_seq` 的下一页；
     到队尾则回到 `manifest.inbox` 第一页循环；显示后更新 `last_seq` 与 `max_seen_seq`；
     `manifest.loop` 仅作为兼容回退（inbox 为空且手动取信时），默认 `loop` 为空时忽略；
   - 用页里的预签名 `url` 下载 **172800** 字节点阵到 `/ram/love_picture.bin`（不带 Authorization），
     沿用重试/尺寸校验；成功后保存 cursor，**不再 POST ack**；
   - 刷屏路径：OSS 直读默认启用 **A02 Fast v3 双相快刷**（`config.FAST_REFRESH=false` 时才关闭；
     `libs/a02fast_ist7601.lua` 把 172800 字节原生六色帧按 36 种合法原生字节组合查表生成 A/B 两相，
     再按官方时序「清底 WF → A 相 WA → B 相 WB」发送；K8902 真机实测约 6.8 秒，全刷约 30 秒）。
     快刷成功即完成显示；若编译/加载驱动失败、原生帧非法、BUSY 超时、SPI 短写或绘制异常，
     会记录警告并**自动回退**现有的 `epd.open` → `panel:drawIndex4` → `panel:refresh(epd.FULL).wait()`
     全刷路径（本次启动后续页面也直接走全刷），不推进 cursor 直到兜底全刷成功，保证不黑屏/不花屏；
   - 显式设置 `FAST_REFRESH=false` 时保持原全刷路径，不加载快刷驱动；
   - 没有可显示页、网络失败、点阵大小不对或绘制失败：保持当前画面，只打日志，不推进 cursor。
4. `MANIFEST_URL` 为空时回退到旧的**自建服务端模式**：
   - `GET {BASE_URL}/api/v1/devices/{imei}/next`，带 `Authorization: Bearer {DEVICE_TOKEN}`；
   - 若返回 `200` 且 JSON 中有 `image_url`：下载 `{BASE_URL}{image_url}` 到 `/ram/love_picture.bin`，
     校验文件大小必须为 **172800** 字节；
   - 复用出厂同款绘制逻辑：`epd.open(epd.MODEL_JD7601, ...)` → `panel:init()` →
     `panel:drawIndex4(0, 0, 720, 480, bin)` → `panel:refresh(epd.FULL).wait()` →
     `panel:sleep(epd.SLEEP_DEEP)`（旧服务端模式不做快刷，保持原全刷回归路径）；
   - 显示成功后：`POST {BASE_URL}/api/v1/devices/{imei}/messages/{message_id}/ack`；
   - `204`（无新信）、网络失败、图片大小不对或绘制失败：**保持屏幕现有画面**，只打日志，不刷屏。
5. 首次开机且从未显示过画面（`fskv` 中无 `love_has_image`）时，尝试显示 `res/default_love.bin`
   预置默认画面；找不到默认 bin 时跳过并记日志。
6. **自动轮询（v0.2.3+ / 环形队列 v0.2.4，OSS 直读模式）**：设备插着 USB / 保持常规模式（醒着）时，主循环每
   `AUTO_POLL_SECONDS`（默认 300 秒，设为 0 关闭）自动取一次 manifest：
   - 只有 `manifest.inbox` 存在 `seq > max_seen_seq` 的真正未读新页时，才下载该页、快刷并更新
     `last_seq`/`max_seen_seq`；有新信只显示新信，不因为环形队列而翻旧信；
   - 没有新信时只 `GET {MANIFEST_URL}`，**不下载、不刷屏、不循环旧信、不推进 cursor**，保持当前画面
     （自动轮询不会回退去刷 `manifest.loop` 循环页）；
   - **开机取信**同样只取真正未读的新信（`seq > max_seen_seq`），没有新信保持当前画面；
     手动侧键短按才按环形队列循环翻旧信/新信；
   - 自动轮询与侧键手动刷新都在同一个主任务里串行执行，不会并发重入；手动侧键刷新完成后，
     自动轮询计时重新从 0 开始；侧键按下由事件立即唤醒 `sys.waitUntil`，不会被轮询间隔拖慢；
   - 主循环用独立的 wait 超时类型区分「自动轮询到点」「PSM+ 进入超时」「24 小时维护到期」：
     只有 PSM+ 进入超时仍会 `rtos.reboot()`，自动轮询到点/维护到期不会误重启；
   - 拔掉 USB 后仍按原逻辑进入 PSM+；默认**不在电池模式下自动轮询**（每 5 分钟唤醒 4G 太耗电），
     电池续航优先，仍靠短按侧键查看。
7. 空闲且 USB 未插入时进入 PSM+ 低功耗；插入 USB 保持常规模式，侧键短按仍可取下一封。
8. 24 小时维护唤醒只喂狗、重置定时器，不主动取信。

设备 ID 使用 `hmeta.devid()`（IMEI）。`fromlove.lua` 在缺少 `config.lua` 或配置不完整时会打印清晰日志并跳过取信，
仍可正常显示默认画面和进入低功耗，不会崩溃重启。

### 配置

```bash
cd k8902/firmware
cp config.lua.example config.lua
# 编辑 config.lua：填 MANIFEST_URL（OSS 直读，推荐）或 BASE_URL + DEVICE_TOKEN（旧服务端模式）
```

`config.lua` 字段：

- `MANIFEST_URL`：**OSS 直读模式**的 `outbox/manifest.json` 长期 HTTPS 预签名 URL
  （由 `publish_oss.py --device <imei>` 打印）；非空时优先使用 OSS 直读并忽略 `BASE_URL`/`DEVICE_TOKEN`，
  留空则回退旧服务端模式。真实 URL 只写在本机 `config.lua`，不要提交；
- `BASE_URL`：自建服务地址，不要以 `/` 结尾，例如 `http://192.168.1.20:5002` 或 `https://love.example.com`；
- `DEVICE_TOKEN`：服务端为该设备生成的设备令牌（`python3 app.py --list` 或创建设备时打印）；
- `REQUEST_TIMEOUT_MS`、`DOWNLOAD_TIMEOUT_MS`、`WAIT_4G_SECONDS`：可选超时参数。
- `AUTO_POLL_SECONDS`：可选，**默认 `300`**（5 分钟），`0` 表示关闭自动轮询；只在 OSS 直读模式
  （`MANIFEST_URL` 非空）且 USB 在线/保持常规模式时生效。到点只 `GET manifest`，有
  `seq > max_seen_seq` 的新信才下载+快刷+推进 cursor；无新信不下载、不刷屏、不循环旧信。
  手动短按侧键则总是按最近 10 封环形队列切到下一封（新信优先）。电池模式仍进入 PSM+，默认靠侧键查看：
  ```lua
  AUTO_POLL_SECONDS = 300,      -- 插电/醒着每 5 分钟自动查新信；0 关闭
  ```
- `FAST_REFRESH`：可选布尔，**默认 `true`**；OSS 直读模式默认启用 A02 Fast v3 双相快刷，显式设为 `false` 可切回原生全刷：
  ```lua
  FAST_REFRESH = true,          -- 默认开启快刷；改回 false 即切回原生全刷
  FAST_ROTATE_180 = false,      -- 快刷画面上下颠倒时再试 true
  FAST_SWAP_NIBBLES = false,    -- 相邻两行/像素对颠倒时再试 true
  FAST_REVERSE_BYTES = false,   -- 仅整体字节序相反时再试 true
  -- FAST_SPI_SPEED = 2000000,  -- 可选，默认 2 MHz
  ```

> `config.lua` 包含设备令牌/长期预签名 URL，属于私人配置，已加入 `.gitignore`，请不要提交真实值。

### A02 Fast v3 双相快刷（默认开启）

- **来源与许可**：`libs/a02fast_ist7601.lua` 移植/改编自 openLuat/LuatOS
  `module/Air8902/Desktop_Dashboard/code/a02fast.lua` 及 `docs/K8902-058/060-使用说明.md`
  （A02 Fast v3 时序、PSR 0x00/0x0F/0xA9、清底 WF + A/B 双相 WA/WB），保留上游署名/许可注释；
  仅保留双相波形、刷新时序和 172800 字节原生六色帧 → A/B 两相转换，不依赖官方的
  `font_metrics`/Canvas 绘制代码，也不改 `render.py` 产出的 bin 格式。仓库内原有
  `libs/exepd_ist7601.lua` 仍作为出厂 Fast 双相参考保留。
- **帧转换**：每个原生 4-bit 字节包含两个合法颜色半字节（0/1/2/3/5/6 共 36 种组合），
  查表得到 A/B 两相各 172800 字节（`AV/BV` 双相码与官方看板一致：黑 0、白 23、红 44、黄 62、蓝 32、绿 53）。
  按 039/058 约定按物理帧顺序直接转换，默认不再做坐标旋转；实测若与全刷朝向不一致，可用
  `FAST_ROTATE_180` / `FAST_SWAP_NIBBLES` / `FAST_REVERSE_BYTES` 微调（默认均为 false，和现有全刷朝向一致）。
- **真机耗时**：官方 038/058 参考板约 **6.4 秒**（原生全刷约 28–30 秒）；K8902 真机实测约 **6.8 秒**
  （clear drf ≈ 2.5s、A drf ≈ 1.1s + B 相，总 6775ms），相比全刷约 30 秒显著加快，主人已确认观感正常；
  日志会打印 `fast clear/A/B/total ... ms`、`displayed fast oss page ... ms`，网络下载/校验耗时另计。
- **颜色取舍**：官方 060 提到 Fast-64 波形最亮中性白约 L*=56、黄色约 L*=53，白底/黄色/彩色可能比原生全刷
  略灰或亮度下降；我们的水墨黑字+宣纸白底通常可接受，但朱红小印/竹叶/水纹等小面积装饰可能变淡。
  K8902 真机实测观感已获主人确认正常，因此**默认 `FAST_REFRESH=true`**；若你更偏好原生全彩保真或用于其他图片内容，
  可设 `FAST_REFRESH=false` 回退全刷（约 30 秒）。
- **失败回退**：快刷驱动先做帧长/合法字节校验再开屏；任何转换异常、BUSY 超时、SPI 短写、电源/绘制异常都会被
  `pcall` 捕获，释放 SPI/GPIO 并切断屏电源后自动执行现有 `panel:drawIndex4 + refresh(epd.FULL)` 全刷
  （本次启动后续页面不再重试快刷）；只有最终刷屏成功才推进 OSS cursor，避免黑屏/花屏或丢页。
- **`.luac` 加载说明**：Luatools / `luatos-cli` 编译烧录时往往会把 Lua 脚本编译成 `.luac` 放进 `/luadb`
  （例如 `/luadb/libs/a02fast_ist7601.luac`），而不是 `.lua` 源码。`fromlove.lua` 保留
  `require("a02fast_ist7601")` / `require("libs.a02fast_ist7601")` 尝试，随后按
  `/luadb/libs/a02fast_ist7601.luac`、`/luadb/a02fast_ist7601.luac`、
  `/luadb/libs/a02fast_ist7601.lua`、`/luadb/a02fast_ist7601.lua` 的顺序 `loadfile`；
  若日志出现 `A02 Fast v3 driver unavailable`，请检查烧录包中是否确实包含 `libs/a02fast_ist7601.luac`
  （或 `.lua`），以及是否使用了旧版只查 `.lua` 的固件。
- **测试**：`test_fast_refresh.lua` 用 Lua 5.3 模拟 `sys/gpio/spi/epd/mcu/http/fskv`，覆盖 36 种原生字节转换、
  172800 字节帧长度、非法帧拒绝、方向开关、清底/A/B 发送数据、快刷异常回退全刷、`FAST_REFRESH` 开关和
  旧服务端模式；`test_auto_poll.lua` 模拟主循环，覆盖自动轮询到点取新信/无新信只取 manifest/
  `AUTO_POLL_SECONDS=0` 关闭/手动侧键刷新重置计时/自动轮询超时不误重启/电池 PSM+ 进入与超时重启/
  24 小时维护喂狗；`test_ring_queue.lua` 覆盖最近 10 封环形队列（3 封/多页循环、新信优先、
  裁剪后 last_seq 指向旧页时回到现存第一页、旧 cursor 兼容、自动轮询只推新信）；
  `selftest.py` 检测到 `lua5.3` 时自动运行全部场景（含默认开启、`.luac` 优先与 `.lua` 回退）。

### Luatools 烧录步骤（按出厂流程整理；A02 Fast v3 快刷已在真机验证）

1. 安装并打开合宙 Luatools，准备 **Air780EHM V2058 114** 底包（出厂固件要求，`fromlove.lua` 会断言 `epd.MODEL_JD7601`）；
2. 新建/打开项目，脚本目录选择 `k8902/firmware`，入口文件为 `main.lua`；
3. 确认项目中包含 `main.lua`、`fromlove.lua`、`libs/a02fast_ist7601.lua`、`libs/exepd_ist7601.lua`、`res/default_love.bin`
   以及你复制出来的 `config.lua`（Luatools 会把它们按相对路径放入设备的 `/luadb/`，
   默认画面路径即 `/luadb/res/default_love.bin`；Luatools/`luatos-cli` 编译打包时脚本会变成 `.luac`；
   `fromlove.lua` 会依次尝试 `require("a02fast_ist7601")`、`require("libs.a02fast_ist7601")`，再按
   `/luadb/libs/a02fast_ist7601.luac` → `/luadb/a02fast_ist7601.luac` → `/luadb/libs/a02fast_ist7601.lua`
   → `/luadb/a02fast_ist7601.lua` 顺序 `loadfile`）；
4. 插入 SIM 卡；先插 USB 连接电脑（USB 在线时设备保持常规模式，方便看日志、不会被 PSM+ 打断）；
5. 按 Luatools 提示选择串口/烧录脚本区并下载，烧录后重启或按侧键开机；
6. 打开 Luatools 日志，确认看到 `fromlove boot ...`、`watchdog feed pulse sent`、4G 就绪及取信日志。
   更详细的底包选择/下载选项以出厂工程 `openLuat/LuatOS` 的 `module/Air8902/factory/readme.md` 与 Luatools 提示为准。

---

## 4. 服务端（本地 MVP）

### 环境

- Python 3（建议 3.10+）、标准库 `sqlite3`；
- Pillow（本机已有 12.3；正文字体默认楷体 AR PL UKai，回退 Noto Serif CJK SC，见第 5 节）；
- Flask（`requirements.txt` 已列）。

```bash
cd k8902/server
python3 -m pip install -r requirements.txt   # 如受系统 PEP 668 限制，请用虚拟环境或 pip --user/--target
python3 app.py                               # 默认 http://127.0.0.1:5002
```

启动时若数据库为空，会自动创建一个示例设备与投信链接，并在控制台打印：

```text
device_id:    860000000000001        # 示例 IMEI；真机请用 --create-device <真实IMEI>
device_token: dev_xxx
invite_token: inv_xxx
投信页面:     http://127.0.0.1:5002/send/inv_xxx
```

常用参数：

```bash
python3 app.py --host 0.0.0.0 --port 5002          # 允许局域网设备访问旧接口（管理 API 仍只接受回环请求）
python3 app.py --host 127.0.0.1 --port 5002 --data-dir /path/to/data \
  --env-file ~/.config/flash/oss.env               # 本机管理服务（推荐，供 Flash Web 代理调用）
python3 app.py --data-dir /path/to/data            # 指定 SQLite 与图片目录
python3 app.py --list                              # 查看本地设备/投信链接（含 token，仅本地调试）
python3 app.py --create-device 861234567890123 --name 我的工牌 --label 宝贝
```

环境变量：`LOVE_DATA_DIR`、`LOVE_FONT`、`LOVE_UI_FONT`、`LOVE_HOST`、`LOVE_PORT`、`LOVE_PUBLIC_URL`、`LOVE_DEBUG`、
`LOVE_ROTATION`、`LOVE_FLIP_X`、`LOVE_FLIP_Y`、`LOVE_NIBBLE_ORDER`、`LOVE_SHELL_BASE`；
管理 API 发布复用 `LOVE_OSS_*` / `FLASH_OSS_*` / `LOVE_OSS_ENV_FILE`（见下文）。

### API（docs/03 的 MVP 子集）

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/send/<invite_token>` | 无 | 极简投递页（手机浏览器打开即可发信） |
| GET | `/api/v1/capabilities` | 无 | 返回服务端能力：`one_page_max_chars`（=150）、`letter_base_font_size`（=32）、`letter_min_font_size`（=30）、`letter_max_font_size`（=48）、`max_title_chars`、`frame_bytes` 等 |
| POST | `/api/v1/invites/<invite_token>/messages` | 无（凭邀请码） | JSON 或表单：`text`（**一页 1–150 字**）、`from_label`、`title`（可选，≤100 字）、`kind`（可选，`message`/`note`/`daughter`，默认 `message`）；超过 `ONE_PAGE_MAX_CHARS=150` 返回 `400` 并提示精简，不截断；短文/一页信自动放大字号；返回 `201` + `message_id`、`message_ids`、`page_count` 等 |
| GET | `/api/v1/devices/<device_id>/next` | `Authorization: Bearer <device_token>` | 一页一屏取待显示消息：优先取 `loop=0` pending（普通/note/OSS 来信，`created_at`/`rowid` 升序），没有再取 `loop=1` pending（循环队列，若存在）；无消息返回 `204`；响应含 `message_id`、`image_url`、`image_bytes`、`kind`、`title`、`page_no`、`page_count`、`loop` 等 |
| GET | `/api/v1/images/<message_id>.bin` | `Authorization: Bearer <device_token>` | 下载该消息的 172800 字节点阵（只允许消息所属设备的 token） |
| POST | `/api/v1/devices/<device_id>/messages/<message_id>/ack` | `Authorization: Bearer <device_token>` | 确认已显示；幂等；可带 `shown_at`、`shown_seconds` |
| GET | `/api/v1/admin/devices/<device_id>/queue` | 无（仅本机回环） | 查看当前环形队列（与 `manifest.inbox` 顺序一致） |
| PATCH | `/api/v1/admin/devices/<device_id>/queue/<letter_id>` | 无（仅本机回环） | 编辑队列中某封新信的 `title` / `from_label` / `text`（≤150 字），重新渲染并发布 |
| DELETE | `/api/v1/admin/devices/<device_id>/queue/<letter_id>` | 无（仅本机回环） | 从队列/manifest 移除该信，不补位、不复活旧信 |

其他：`GET /` 服务说明页、`GET /healthz` 健康检查。

说明：设备 token 与投信 invite token 分离；点阵下载也要求设备 token，避免仅凭消息 ID 读到内容。
这仍是本地 MVP：**不含生产级鉴权、多用户/账号、漂流瓶审核后台、限流、HTTPS 终止、定时信与过期清理**。

### 一页大字信笺、字数上限与发布新信

- **版式方向（大字、干净）**：来信使用 `render_pages(text, from_label, title="")` 渲染大字信笺。
  正文基础 **32px**、行高约 1.45 倍、左右边距 28px；一页能放下的短文会自动放大字号（最高 **48px**），
  接近一页容量时使用 **30–34px** 基础大字；任何情况下不会缩到 28–30px 以下。
  远山、竹叶、水纹、圆相等背景装饰已收缩到页面底部边缘并大幅淡化，正文区放大；
  保留宣纸底、墨黑大字、朱红小印章、页脚 `来自爱的信 · letters-from-love` 与清晰页码 `1/N`。
- **每页字数上限 `ONE_PAGE_MAX_CHARS = 150`**（同时导出 `LETTER_MAX_CHARS` 别名）：
  - 新的来信投递接口 `POST /api/v1/invites/<invite_token>/messages` 对所有 `kind` 统一校验一页上限：
    `text` 超过 150 字返回 `400`，错误提示「一页最多约 150 字，请精简到 150 字以内再寄出。」，**不截断内容**；
  - 上限同时通过 `GET /api/v1/capabilities` 暴露（`one_page_max_chars` 等），`send.html` 也带 `maxlength`、
    实时计数和超限提示；
  - 空文本、超长标题（>100 字）、敏感词/链接仍会被拒绝（对全文校验）；
  - Flash 经 OSS 推来的 note 不受一页上限影响，超过一页仍会按 32px 大字自动分页，不丢内容。
- **超过一页时仍分页**：`render_pages` 会按基础 32px 自动排成多屏（每页一屏、统一大字号、标点避头尾、
  均衡分页、页码 `1/N`），设备侧键逐页翻看；一页内能放下的信则自动用更大字号填充，不会出现大片空白。
  旧的 `render_message` 短消息渲染器与历史样例保留用于兼容测试，新投递/OSS 新信都走大字信笺渲染。
- **只推送新信（默认不再推送 11 封历史信）**：默认发布/OSS 直读流程只处理 Flash 通过 OSS inbox 上传的
  新信或新投递接口收到的新信，`manifest.loop` 默认空；`manifest.inbox` 是**最近 10 封新信环形队列**
  （新信进队、最旧整封挤出，多页信整封保留全部分页），没有新信时自动轮询/开机保持当前画面，
  手动侧键循环翻看队列；队列成员与挤出/删除状态持久化在 DB `inbox_queue` 表
  （见「本地管理 API（Flash Web 管理环形队列）」），被挤出或删除的信不会复活。
  `publish_oss.py` 可用 `--max-letters N` 限制本次 manifest 展示的最近 N 封（默认 10，不改变持久队列成员）。
  `seed_letters.py` 仍作为**可选的通用批量导入工具**保留（可指定 `--json <letters.json> --device <imei>`），
  但本次默认流程**不导入/不发布 11 封历史信**；`publish_oss.py --include-loop` 仅在显式需要时才发布
  DB 中 `loop=1` 的循环队列。设备端仍保留 `manifest.loop` 循环读取能力与旧服务端 `/next` 的
  loop 队列/优先级逻辑作为可选能力。
- **排队优先级（服务端回退模式仍保留）**：`/next` 先取 `loop=0` pending（普通/note/OSS 来信），
  没有时再取最早 `loop=1` pending；全部读完且存在 `loop=1` 已 ack 时才会循环重置。OSS 直读模式按
  `manifest.inbox` 的 `seq` 顺序显示新信，多页笔记按页顺序显示；手动侧键按环形队列循环（未读新信优先，
  队尾回到第一页），自动轮询/开机只显示 `seq > max_seen_seq` 的真正未读新信，没有新信返回 false 保持当前画面。
- **Flash / 手机投递调用方式**：知道投信链接里的 `invite_token` 后，直接
  `POST /api/v1/invites/<invite_token>/messages`，JSON 字段为 `text`（必填，1–150 字）、
  `from_label`（可选，如 `爸爸`/`宝贝`）、`title`（可选，≤100 字）、
  `kind`（可选，`message`/`note`/`daughter`，默认 `message`）；也支持表单提交。返回 `201`：
  `message_id`、`message_ids`、`page_count`、`image_url`、`image_bytes`、`title`、`kind` 等。示例：

  ```bash
  curl -s -X POST "$BASE/api/v1/invites/$INVITE/messages" \
    -H 'Content-Type: application/json' \
    -d '{"text":"今天也要好好吃饭，记得早点睡觉。","from_label":"爸爸","title":"给宝贝的信","kind":"daughter"}'
  ```

### 从 OSS 读取来信（与 Flash 的 OSS 收件箱对接）

Flash 会把用户选择推送的笔记上传到 OSS，服务端按同样的路径约定读取并自动分页入队（`loop=0`）：

```text
key = <LOVE_OSS_PREFIX>/love/devices/<device_id>/inbox/<timestamp>-<id>.json
例如 flash/love/devices/860000000000001/inbox/1797940000000-note123.json
```

Inbox JSON 示例：

```json
{
  "id": "note123",
  "device": "860000000000001",
  "title": "给宝贝的信 · 周末小记",
  "from_label": "爸爸",
  "text": "宝贝，周末快乐！……（纯文本正文，可含空行分段；一页大字信笺，超过一页自动分页）",
  "kind": "note",
  "created": 1797940000000
}
```

- **配置（环境变量，密钥不要提交/打印）**：
  `LOVE_OSS_ACCESS_KEY_ID`、`LOVE_OSS_ACCESS_KEY_SECRET`、`LOVE_OSS_BUCKET`、`LOVE_OSS_ENDPOINT`、
  `LOVE_OSS_PREFIX`（默认 `flash`）；也兼容 Flash 的 `FLASH_OSS_AK`、`FLASH_OSS_SK`、`FLASH_OSS_BUCKET`、
  `FLASH_OSS_ENDPOINT`、`FLASH_OSS_PREFIX` 作为 fallback。
  可选的 `LOVE_OSS_ENV_FILE` 指定 `.env` 文件路径；未指定时会依次尝试当前目录 `.env`、
  `k8902/server/.env`、`k8902/.env`、仓库根 `.env` 与 `~/.config/flash/oss.env`。
  `LOVE_OSS_TIMEOUT` 控制请求超时（默认 10 秒）；`LOVE_OSS_SYNC_ON_NEXT=0` 可关闭 `/next` 自动同步。
  `endpoint` 可写成 `oss-cn-beijing.aliyuncs.com` 或带 `https://` 的地址；本地测试/自建代理也可用
  `http://127.0.0.1:PORT`（自动按路径风格访问）。
- **自动同步**：`GET /api/v1/devices/<device_id>/next` 通过鉴权后、取消息前，若 OSS 配置齐全会先同步该设备的
  inbox；ListObjects 按 `LastModified`/`Key` 排序，已导入的 oss key 记在数据库 `oss_imports` 表避免重复，
  新对象经 JSON 字段校验后按大字信笺分页逻辑入队（`kind` 取 JSON 的 `kind`，默认 `note`；`from_label` 取 JSON
  的 `from_label`；`loop=0`；Flash note 超过一页仍可分页，不受一页 150 字上限影响）。单个坏对象（JSON 解析失败、缺 `text`、`device` 不匹配等）只会记日志并跳过，
  不影响其他对象；OSS 同步失败也不会阻塞 `/next`，仍会返回已有 pending 消息或 `204`。
  即使 JSON 内容更新，只要使用了新的 key 名就会再次入队；重复 key 不会重复入队。未配置 OSS 时保持原行为。
- **手动同步 CLI**：

  ```bash
  cd k8902/server
  python3 oss_inbox.py --device <真机IMEI> [--data-dir <数据目录>] [--dry-run]
  ```

  `--dry-run` 只列出并校验待入队对象、不写库；也可用 `--env-file`、`--prefix`、`--ak/--sk/--bucket/--endpoint`
  临时覆盖配置。脚本不会打印 AK/SK。
- **把批量信件 JSON 放进 OSS（可选通用工具；本次默认流程不使用）**：

  ```bash
  cd k8902/server
  python3 upload_letters_to_oss.py --device <真机IMEI> \
    --json <letters.json> --prefix flash [--dry-run]
  ```

  会按 inbox JSON 格式（`kind="daughter"`）上传到
  `<prefix>/love/devices/<device_id>/inbox/`，不打印密钥、不提交信件内容；注意每次实际上传会生成新的
  inbox key，重复上传会被同步端视为新对象；OSS 同步统一按 `loop=0` 入队。**本次默认不导入/不推送
  11 封历史信**，新信请直接用 Flash 写 OSS inbox 或新投递接口；如确需可选的循环队列，`seed_letters.py`
  与 `publish_oss.py --include-loop` 仍保留作为通用能力。
- **安全建议**：给本机同步/发布脚本使用的 OSS AccessKey 只授予该 bucket 下
  `flash/love/devices/<device_id>/inbox/` 读取与 `flash/love/devices/<device_id>/outbox/` 写入权限
  （最小权限，可用单独的 Key）；设备端只保存预签名 URL，**不需要也不应该放 AK/SK**；
  `.env`、密钥与 `data/` 已在 `.gitignore` 中，**绝不要提交进 git**。

### OSS 直读模式（无需公网服务器，推荐）

架构调整后 K8902 不需要公网部署服务端：本机把内容预渲染成 172800 字节点阵并上传到 OSS，
设备用 `config.lua` 里长期有效的 HTTPS 预签名 `MANIFEST_URL` 直接读取 OSS，无需自建服务端在线：

```text
本机：Flash inbox（新信 JSON）→ love_local_daemon / oss_inbox → 大字渲染分页 → publish_oss.py → OSS outbox
设备：GET MANIFEST_URL（预签名，无需 Authorization）→ GET page.url → 刷屏 → 保存本地 cursor
```

1. 本机把要显示的新信预渲染并发布到 OSS：
   - `<prefix>/love/devices/<device_id>/outbox/pages/<page_id>.bin`（每页 172800 字节）
   - `<prefix>/love/devices/<device_id>/outbox/manifest.json`
2. 设备只保存一个 `MANIFEST_URL`，直接 GET OSS；新信发布到 OSS 后，电脑关机设备也能继续读取已发布内容。
3. Flash 手机推来的新笔记仍按原约定写 OSS inbox（Flash 端不用改）；电脑开机时运行
   `love_local_daemon.py`（或 `--once` 定时调用）把 inbox JSON 同步渲染入队并重新 publish 到 outbox
   —— 新笔记的渲染仍需要本机跑一下守护进程；**默认只推送新信，不导入/发布 11 封历史信，无新信时
   `manifest.loop` 为空，设备保持当前画面**。

`manifest.json` 结构示例（`url` 均为长期 HTTPS 预签名 URL）：

```json
{
  "version": 1,
  "device_id": "860000000000001",
  "generated_at": "2026-12-23T04:30:00Z",
  "loop": [],
  "inbox": [
    {
      "seq": 1,
      "id": "msg_yyy",
      "title": "手机推来的新信",
      "from_label": "家人",
      "page_no": 1,
      "page_count": 2,
      "url": "https://<bucket>.<endpoint>/flash/love/devices/860000000000001/outbox/pages/msg_yyy.bin?OSSAccessKeyId=...&Expires=...&Signature=..."
    }
  ]
}
```

- `loop`：**默认空数组**。本次默认不推送 11 封历史循环信；只有显式传 `--include-loop` 时才把 DB 中
  `loop=1` 的循环队列按顺序平铺发布，设备保留 `loop_index % #loop` 循环读取能力作为可选功能。
- `inbox`：`loop=0` 的新信页（Flash OSS inbox 同步或新投递接口写入），按 `seq` 升序排列。`seq` 是持久化在本地 DB
  `outbox_seq` 表的单调递增序号（同一多页笔记按页递增），重复发布保持稳定；发布时只发布 DB `inbox_queue`
  中 `active` 的最近 10 封新信（`--max-letters` 只限制本次展示上限，不改变持久队列成员）组成的环形队列，
  按“信”为单位整封保留全部分页（不会截断多页长信）；被挤出（`evicted`）或被管理 API 删除（`deleted`）的
  整封信不会出现在 `manifest.inbox`，也不会因重复 publish / OSS sync 复活，裁剪/删除后剩余 `seq` 仍保持单调递增
  （删除页面不回收 `outbox_seq` 高水位，设备不会把后续新信误判为旧信）。
  设备手动侧键在这个队列里循环翻页，新信到来时优先显示未读新信。
- **发布命令**：

  ```bash
  cd k8902/server
  python3 publish_oss.py --device <真机IMEI> --data-dir <数据目录> \
    [--env-file <.env或oss.env>] [--prefix flash] [--expires-days 3650] \
    [--max-letters 10] [--include-loop]
  ```

  也可写 `--device-id`。脚本默认只读取本地 DB 中 `loop=0` 的新信（Flash inbox 同步入队或新投递接口写入），
  `manifest.loop` 输出空数组；把 `data/images/<message_id>.bin`（缺失/损坏时自动重新渲染并写回）上传到
  outbox/pages/，生成并上传 manifest，最后打印 `MANIFEST_URL=...`（默认 3650 天有效，指向 manifest.json 的
  HTTPS 预签名 URL）。重复 publish 覆盖同一批 page key 与 manifest，不产生重复对象/inbox 条目，`seq` 稳定。
  `--max-letters` 控制本次 manifest.inbox 最多展示的最近新信封数（默认 10；按整封信保留全部分页），
  只影响发布视图，不修改持久队列成员与 `evicted`/`deleted` 状态。
  `--include-loop` 仅供可选的历史循环队列使用，默认不要加（不会上传历史 11 封信页面）。
  OSS 上传仍使用 V1 header 签名（`oss_put_object`）。
- **本机轮询守护进程**（不绑定公网端口，不需要 Flask 常驻）：

  ```bash
  cd k8902/server
  python3 love_local_daemon.py --device <真机IMEI> --interval 30   # 常驻轮询
  python3 love_local_daemon.py --device <真机IMEI> --once          # 只跑一轮（cron/测试）
  ```

  每轮先调用 `oss_inbox.sync_device_inbox()` 同步该设备 inbox 并分页渲染入队，再调用
  `publish_oss.publish_device()` 发布 outbox；打印每轮同步/发布统计与 `MANIFEST_URL`。
  同一数据目录同时只允许一个实例（锁文件 `<data-dir>/love_local_daemon.lock`，flock 排他锁）。
  每轮 sync+publish 还与管理 API / `publish_oss.py` 共用 `<data-dir>/love_publish.lock` 发布锁，
  并发时不会用旧 manifest 覆盖管理 API 刚完成的编辑/删除。支持 `--max-letters N`（默认 10，
  只限制本轮 manifest 展示，不改变持久队列成员）。
  OSS 未配置、网络失败或单轮异常不会崩溃，会打印错误并在下一轮重试；新笔记进入 inbox 后，
  下一轮即可在 manifest.inbox 中看到，`manifest.loop` 默认为空；服务端只保留最近 10 封新信，
  没有新信时自动轮询/开机保持当前画面，手动侧键仍可循环队列。
- **固件配置**：把 `publish_oss.py` 打印的 `MANIFEST_URL` 填入本机
  `k8902/firmware/config.lua` 的 `MANIFEST_URL`（示例见 `config.lua.example`），重新烧录/更新脚本即可。
  设备选择规则：
  - **手动短按侧键**：先在 `inbox` 找最早一页 `seq > max_seen_seq` 的未读新信；没有新信时按 seq
    顺序找第一条 `seq > last_seq` 的页，到队尾回到 `inbox` 第一页循环；显示后同时更新
    `love_oss_last_seq` 与 `love_oss_max_seq`（旧固件只有 `love_oss_last_seq` 时自动兼容）；
  - **自动轮询/开机取信**：只显示 `seq > max_seen_seq` 的真正未读新信，没有新信不下载、不刷屏、
    不循环旧信、保持当前画面；
  - `manifest.loop` 保留兼容：默认空时忽略，仅 inbox 无可用页且手动取信时按 `loop_index % #loop` 取页；
  成功后不再 POST ack。失败不推进 cursor、保持当前画面。
  `MANIFEST_URL` 留空时保留旧的 `BASE_URL`/`DEVICE_TOKEN` 服务端模式，方便回退与本地测试。
- **本机发布新信到 OSS 并写入 `MANIFEST_URL` 的完整步骤**：
  1. 在本机设置 OSS 配置（`LOVE_OSS_*` 或兼容的 `FLASH_OSS_*` 环境变量，或写进 `.env` /
     `~/.config/flash/oss.env`），并确认设备已在本地 DB（`python3 app.py --create-device <imei>` 或已有设备记录）。
  2. Flash 把新信 JSON 上传到 OSS `<prefix>/love/devices/<imei>/inbox/<timestamp>-<id>.json`
     （或调用新投递接口产生 `loop=0` 新信；超过一页的 OSS note 会自动分页）。
  3. 运行 `cd k8902/server && python3 love_local_daemon.py --once --device <imei>`（常驻用 `--interval 30`），
     确认日志显示 OSS inbox 同步入队并打印 `MANIFEST_URL=https://...`。
  4. 把这个 `MANIFEST_URL` 填进本机 `k8902/firmware/config.lua` 的 `MANIFEST_URL = "https://..."`；
     `BASE_URL`/`DEVICE_TOKEN` 可保留作为回退但 OSS 直读模式不会使用它们。**不要提交 config.lua**。
  5. 用 Luatools 重新烧录/更新脚本后，设备正常开机或短按侧键即直读 OSS manifest，按 `inbox.seq` 顺序显示新信
     各页；没有新信时保持当前画面（默认 `loop` 为空）。
  6. 以后保持 `love_local_daemon.py --interval 30` 运行即可自动同步 Flash 新信并重新发布 manifest；
     若更换 OSS 桶/前缀/密钥或 URL 过期，重新 publish 后按第 4 步更新 `config.lua` 的 `MANIFEST_URL` 并重烧录。
- **预签名与安全注意**：`presign_get_url()` 使用阿里云 OSS V1 QueryString 签名
  （`GET\n\n\n<Expires>\n/<bucket>/<key>`，查询参数 `OSSAccessKeyId`/`Expires`/`Signature`），
  **强制使用 `https://`**（HTTP 预签名在阿里云 OSS 会 403），默认 10 年有效期，可用
  `--expires-days` 调整。预签名 URL 本身等价于对应对象的临时读取凭证，**不要把真实 URL、AK/SK、
  `.env` 或 `config.lua` 提交进 git**；泄露后可重新生成/重新 publish 更新 manifest 与 URL。
  设备端不需要保存 OSS AccessKey；本机脚本建议使用只授予该 bucket 指定前缀读 inbox、写 outbox 的最小权限 Key。

### 本地管理 API（Flash Web 管理环形队列）

供**同一台电脑上的 Flash Web 服务端**代理调用，管理 K8902 墨水屏里最近 10 封新信的环形队列：
默认只监听 `127.0.0.1:5002`、**无 CORS**，管理路由还会拒绝非回环来源（`remote_addr` 非
`127.0.0.1`/`::1` 返回 403）；不要把它暴露到公网。API 本身不需要设备 token，但**编辑/删除需要 OSS 配置**
才能把新点阵与 manifest 发布到 outbox。密钥只从环境变量 / env 文件读取，**不会打印或出现在响应里**。

#### 启动命令与 OSS 配置

```bash
cd k8902/server
python3 app.py --host 127.0.0.1 --port 5002 \
  --data-dir /path/to/love-data \
  --env-file ~/.config/flash/oss.env
```

- `--data-dir` 指向与 `love_local_daemon` / `publish_oss.py` **相同的本地数据目录**（同一个
  `love.sqlite3` 与 `images/`）；
- `--host/--port` 可覆盖监听地址，管理服务推荐 `127.0.0.1:5002`；环境变量
  `LOVE_HOST` / `LOVE_PORT` 也可配置默认值；
- OSS 配置复用 `oss_inbox.load_config`：`LOVE_OSS_ACCESS_KEY_ID`、`LOVE_OSS_ACCESS_KEY_SECRET`、
  `LOVE_OSS_BUCKET`、`LOVE_OSS_ENDPOINT`、`LOVE_OSS_PREFIX`（默认 `flash`），兼容
  `FLASH_OSS_AK`、`FLASH_OSS_SK`、`FLASH_OSS_BUCKET`、`FLASH_OSS_ENDPOINT`、`FLASH_OSS_PREFIX`；
  可用启动参数 `--env-file` 或环境变量 `LOVE_OSS_ENV_FILE` 指定 env 文件；未显式指定时依次尝试
  `.env`、`k8902/server/.env`、`k8902/.env`、仓库根 `.env`、`~/.config/flash/oss.env`；
- OSS 未配置时：`GET /queue` 仍可只读查看本地队列；`PATCH` / `DELETE` 返回
  `503 {"error":"OSS 未配置：缺少 ...。请设置 LOVE_OSS_* / FLASH_OSS_* 环境变量或 ~/.config/flash/oss.env（也可启动时用 --env-file 指定）。"}`
  且**不修改 DB/本地文件**，不会崩溃；
- 发布与 daemon 共用 `<data-dir>/love_publish.lock` 排他锁（管理 API 在锁内完成 DB 更新 + 立即
  publish，daemon 每轮 sync+publish 也在同一把锁内），避免并发写 manifest 时旧内容覆盖刚完成的编辑/删除。

#### 队列 / 编辑 / 删除语义

- **队列成员 = 最近 10 封新信（`MAX_QUEUE_LETTERS=10`）**，与 `manifest.inbox` 顺序一致。
  持久化在 DB：
  - `messages.letter_id`：一封新信的稳定标识。新信直接复用 `batch_id`；已有旧库在 `init_db`
    自动加列/回填（旧 `batch_id` 为空的历史消息按 `created_at`/`title`/`from_label`/`page_count`
    等字段分组为 `legacy_*`），**不需要重新导入已有消息**；已有 10 封 seq8–17 可正确按信分组列出。
  - `inbox_queue` 表记录每封信的 `state`（`active` / `evicted` / `deleted`）、入队顺序 `position`
    和完整正文 `text`。新信追加到队尾；超过 10 封时最旧的 `active` 信永久标记为 `evicted`。
  - **被挤出的历史信和被删除的信都不会复活**：重复 publish / OSS sync / `--max-letters` 只读取
    `active` 成员；删除后队列允许暂时少于 10 封，后续新信再填满，不会从 `evicted` 历史里拉一封补位；
  - `outbox_seq` 保留历史高水位（删除页面/信时不回收 seq），确保新信分配到的 `seq` 始终大于设备已见过的
    `max_seen_seq`，不会被设备误判为旧信；删除信时保留 `oss_imports` 记录，确保同 OSS key 再次 sync
    不会重新导入已删除的信；
  - `publish_oss.py --max-letters N` 只限制本次发布 manifest 展示的最近 N 封，**不改变持久队列成员**，
    临时缩小发布不会导致旧信复活或成员丢失。
- **编辑（PATCH）**：支持部分字段 `title`、`from_label`、`text`（至少一个）。`text` 去除首尾空白后必须非空且
  **≤ `ONE_PAGE_MAX_CHARS=150` 字**（与一页大字信笺上限一致），用现有 `render.py` 重新渲染为单页
  172800 字节点阵；若原信是多页而编辑后变 1 页，会删除多余页（DB 行、本地点阵与 outbox 页面对象）。
  编辑**保持该信在队列里的 `position`、第一页 `message_id` 和 `seq` 不变**，设备已记住的 seq/cursor 不受大改；
  outbox 页面对象覆盖为新点阵，并立即调用 publish 重写 `manifest.json`（含新标题/落款与预签名 URL）。
  校验失败不修改任何状态：空正文/超过 150 字返回 `400 {"error":"一页最多 150 字，请精简后再保存"}`；
  标题 >100 字、落款为空或 >12 字等返回清晰中文 400；未知设备/`letter_id` 或已不在队列返回 404。
- **删除（DELETE）**：从持久队列标记 `deleted` 墓碑并从 `manifest.inbox`/outbox 页面对象移除该信，
  删除 DB 消息页、本地点阵与 OSS outbox 页面（OSS 对象清理为 best-effort，manifest 一定不再引用）；
  不补位、不复活旧信；已删除信再次 DELETE 返回 404。

#### API 示例

`GET /api/v1/admin/devices/<device_id>/queue`

```bash
curl -s "http://127.0.0.1:5002/api/v1/admin/devices/860000000000001/queue"
```

```json
{
  "device_id": "860000000000001",
  "max_letters": 10,
  "generated_at": "2026-12-23T08:30:00Z",
  "queue": [
    {
      "letter_id": "bat_5f0c9a3d2b7e4a10",
      "title": "周日的事",
      "from_label": "爸爸",
      "text": "今天也要好好吃饭，记得早点睡觉。",
      "created_at": "2026-12-23T04:19:57Z",
      "seqs": [8],
      "page_count": 1
    }
  ]
}
```

多页信的 `seqs` 为该信各页的 seq 列表、`text` 为完整正文、`page_count` 为页数；单页信 `seqs` 只有一个元素。

`PATCH /api/v1/admin/devices/<device_id>/queue/<letter_id>`（JSON body 支持部分字段）

```bash
curl -s -X PATCH \
  "http://127.0.0.1:5002/api/v1/admin/devices/860000000000001/queue/bat_5f0c9a3d2b7e4a10" \
  -H 'Content-Type: application/json' \
  -d '{"title":"周日的事（改）","from_label":"妈妈","text":"今天也要好好吃饭，记得早点睡觉。"}'
```

```json
{
  "ok": true,
  "letter": {
    "letter_id": "bat_5f0c9a3d2b7e4a10",
    "title": "周日的事（改）",
    "from_label": "妈妈",
    "text": "今天也要好好吃饭，记得早点睡觉。",
    "created_at": "2026-12-23T04:19:57Z",
    "seqs": [8],
    "page_count": 1
  },
  "queue": [
    {
      "letter_id": "bat_5f0c9a3d2b7e4a10",
      "title": "周日的事（改）",
      "from_label": "妈妈",
      "text": "今天也要好好吃饭，记得早点睡觉。",
      "created_at": "2026-12-23T04:19:57Z",
      "seqs": [8],
      "page_count": 1
    }
  ]
}
```

校验错误示例：`400 {"error":"一页最多 150 字，请精简后再保存"}`；不存在示例：
`404 {"error":"队列里没有这封信，可能已删除或已被挤出队列。"}`。

`DELETE /api/v1/admin/devices/<device_id>/queue/<letter_id>`

```bash
curl -s -X DELETE \
  "http://127.0.0.1:5002/api/v1/admin/devices/860000000000001/queue/bat_5f0c9a3d2b7e4a10"
```

```json
{"ok": true, "queue": []}
```

响应中的 `queue` 是删除后的当前队列（可能暂时少于 10 封）；`PATCH` 响应里的 `queue` 同理。

### curl 发信 / 取信示例

```bash
BASE=http://127.0.0.1:5002
INVITE=inv_xxx
IMEI=860000000000001
TOKEN=dev_xxx

# 1) 发一封信（JSON）
curl -s -X POST "$BASE/api/v1/invites/$INVITE/messages" \
  -H 'Content-Type: application/json' \
  -d '{"text":"记得喝水，今天也要好好吃饭。","from_label":"宝贝"}'

# 也可以直接表单提交（投递页在无 JS 时也走这个接口）
curl -s -X POST "$BASE/api/v1/invites/$INVITE/messages" \
  --data-urlencode 'text=今天也要开心' --data-urlencode 'from_label=女儿'

# 一页新信（letter/invite 最多 150 字；超过返回 400，请精简后再寄出）
curl -s -X POST "$BASE/api/v1/invites/$INVITE/messages" \
  -H 'Content-Type: application/json' \
  -d '{"text":"今天也要好好吃饭，记得早点睡觉。","from_label":"爸爸","title":"给孩子的信","kind":"daughter"}'

# 查看服务端能力（one_page_max_chars / 字号 / 帧大小等）
curl -s "$BASE/api/v1/capabilities"

# 2) 设备取下一封（无消息时 204）
curl -s -H "Authorization: Bearer $TOKEN" "$BASE/api/v1/devices/$IMEI/next"

# 3) 下载点阵到本地检查（应为 172800 字节）
curl -s -H "Authorization: Bearer $TOKEN" -o /tmp/love.bin \
  "$BASE/api/v1/images/<message_id>.bin"
ls -l /tmp/love.bin

# 4) 设备确认已显示
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"shown_seconds":30}' \
  "$BASE/api/v1/devices/$IMEI/messages/<message_id>/ack"

# 5) 再看下一封，应为 204
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $TOKEN" \
  "$BASE/api/v1/devices/$IMEI/next"
```

---

## 5. 渲染器（`server/render.py`）

- 画布：物理 **480×720 竖屏**设计，再按配置旋转成 **720×480** 逻辑缓冲区；
- 颜色索引：黑 `0`、白 `1`、黄 `2`、红 `3`、蓝 `5`、绿 `6`（`0x4` 不会出现）；
- 打包：4-bit，两像素/字节，stride 360 字节，输出固定 **172800 字节**；
- **大字信笺与分页**：新投递/OSS 新信统一使用 `render_pages(text, from_label, title="")`：
  - 基础字号 **32px 楷体/宋体**，行高约 1.45 倍，左右边距 28px，页眉/标题/页脚压缩，正文区放大；
  - 一页能放下的短文自动放大字号（最高 **48px**），接近一页容量使用 **30–34px**；
    `ONE_PAGE_MAX_CHARS = LETTER_MAX_CHARS = 150`，按实际字体度量精确折行/分页；
  - 超过一页仍按 32px 大字自动分页（标点避头尾、均衡分页、页码 `1/N`），每页 480×720 设计 /
    720×480 逻辑缓冲 / 172800 字节合法六色 `.bin`；
  - 背景装饰（远山、竹叶、水纹、圆相等）收缩到页面底部边缘并大幅淡化，不占正文区域；
    保留宣纸底、墨黑大字、顶部/页脚朱红小印、页脚 `来自爱的信 · letters-from-love` 和清晰页码；
  - `render_pages` 支持 1–6000 字（空文本/超长/超长标题返回明确 `RenderError`）；旧的
    `render_message(text, from_label)`（1–60 字单屏）与历史样例保留用于兼容测试；
- **视觉方向：水墨信笺 / 国画风**：宣纸白底、墨黑字、大量留白；顶部来源做成落款样式——朱红小印「信」+
  `来自 · 宝贝/自己/漂流瓶/女儿`（去掉西式红心与黄色短线）；页脚小字 `来自爱的信 · letters-from-love` +
  小印「爱」；底部淡墨远山、云气留白、墨绿竹叶与淡青水纹，右上角一笔很淡的水墨圆相；
  色彩以墨黑为主，只少量朱红（印章）/墨绿（竹叶）/淡青（水纹），不出现黄色；
- **2× 超采样与双轨输出**：预览 PNG 用 960×1440 RGB 画布 2× 超采样绘制 + `LANCZOS` 缩到 480×720，
  允许平滑灰阶/淡墨过渡表现水墨；`.bin` 中文字、印章、竹叶、水纹等清晰元素由 2× 图按调色板混合线段做
  最近色阈值映射（边缘清晰、不抖动），远山/云气用 8×8 有序点阵的疏密表现浓淡，不做随机噪点，
  保证只产生合法 6 色索引且帧长固定 172800 字节；
- **字体与层级**：正文默认 **楷体 AR PL UKai CN** `/usr/share/fonts/truetype/arphic/ukai.ttc`，
  缺失时回退 **Noto Serif CJK SC**（Medium → Regular），再回退 Noto Sans CJK；
  顶部落款标签用楷体/宋体 24px，页脚小字用 Noto Serif CJK 16px，印章用 Noto Serif CJK SemiBold 白文；
  可用 `LOVE_FONT` 覆盖正文字体、`LOVE_UI_FONT` 覆盖页眉页脚/印章字体，
  全部找不到时会给出包含路径与环境变量名的清晰错误；
- **中文排版**：按 `，。！？；：、` 等标点切句，优先让断行落在标点处并均衡合并成 1–3 行；
  单句过长时按行宽均衡拆分，避免行首标点、孤字成行，避免拆开「好好吃饭」「不要太努力」等常用短语与叠词；
  行高 1.55 倍，正文整体在画布中部垂直居中（页眉—正文—页脚留白均衡）；1–60 字均可排下，
  空消息/超长/敏感词/链接会礼貌拒绝；
- 方向/打包可配置常量（`render.py` 顶部，也支持环境变量覆盖）：
  - `ROTATION = 90`（顺时针；只支持 `90` 或 `270`，真机方向不对就互换）；
  - `FLIP_X` / `FLIP_Y`（默认 `False`，镜像微调）；
  - `NIBBLE_ORDER = "high_first"`（`high_first` / `low_first`，每字节左右像素顺序）。

> 真机未验证，若屏幕上的文字方向不对：先改 `ROTATION` 90 ↔ 270；若仍镜像/倒置，再试 `FLIP_X` / `FLIP_Y`；
> 若颜色错乱成相邻色块，优先检查 `NIBBLE_ORDER`。改完重新渲染/发信即可。

### 生成样例与自检

```bash
cd k8902/server

# 仅渲染自检（需要 Pillow）
python3 render.py --selftest

# 渲染单条并输出 .bin + 480×720 预览 + 720×480 缓冲区预览
python3 render.py --text "记得喝水，今天也要好好吃饭。" --from-label 宝贝 \
  --out-bin /tmp/love.bin --out-png /tmp/love.png --out-buffer-png /tmp/love_buf.png

# 完整自检（需要 Flask + Pillow）：渲染 + 发信/取信/下载/ack 链路
python3 selftest.py

# 同时重新生成 k8902/preview/*.png、preview/hero_shell.png、preview/with-shell/*、
# firmware/res/default_love.bin（外壳底图可用 --shell-base 或 LOVE_SHELL_BASE 指定）
python3 selftest.py --write-samples
```

`preview/sample_*.png` 为 480×720 平滑预览（RGB）；`preview/hero_shell.png` 与 `preview/with-shell/*_shell.png`
是把同一批样张按比例缩放居中放进 K8902 白色外壳屏幕区域（268×342，背景填满不拉伸）后的 mockup 效果图
（含机身、侧键与背壳的 `preview/hero_shell.png`；外壳底图来自合宙 K8902 使用手册，仅作效果示意）；
`firmware/res/default_love.bin` 与 `sample_default` 由同一渲染器同步生成。

---

## 6. 端到端验证流程（发信 → 侧键取信 → 刷屏）

1. 启动服务端：`cd k8902/server && python3 app.py --host 0.0.0.0 --port 5002`；
2. 取得真机 IMEI（设备包装、Luatools 日志或 `AT+CGSN`，也可先在设备日志里看 `hmeta.devid()`），
   执行 `python3 app.py --create-device <真机IMEI> --name 我的工牌 --label 宝贝`，记下 `device_token` 与投信链接；
   - 如果只想先用示例设备/curl 模拟，直接用启动时自动生成的 `860000000000001` 与 token；
3. 在电脑/手机上打开 `http://<服务器局域网IP>:5002/send/<invite_token>`，写一页大字信笺（**最多 150 字**，页面有计数/上限提示）并选择来源标签，点「寄出这句话」；
4. 固件侧：复制 `config.lua.example` 为 `config.lua`，填 `BASE_URL = "http://<服务器局域网IP>:5002"` 与 `DEVICE_TOKEN`，
   按 Luatools 步骤烧录；插 USB 上电，观察日志出现 `fromlove boot` 与 `watchdog feed pulse sent`；
5. **侧键短按**（或断电重启）触发取信：设备应依次打印 `download 200`、`displayed love message ...`、`ack ok ...`，
   墨水屏完成刷屏（OSS 直读模式默认走 A02 Fast v3 快刷，真机实测约 6.8 秒，主人已确认观感正常；设 `FAST_REFRESH=false` 可回退全刷约 30 秒，日志见 `fast clear/A/B/total ... ms`）；
6. 服务端侧验证：`python3 app.py --list` 或查看数据库，消息状态应为 `acked`；再次 `curl .../next` 返回 `204`；
   再发一封 → 再短按侧键 → 屏幕更新为下一封；
7. OSS 直读模式下，只要 `manifest.inbox`（最近 10 封新信环形队列）里有信，每次短按侧键都会切到下一封并刷屏
   （有新信先显示未读新信，到队尾回到第一页循环）；自动轮询/开机没有真正新信时保持当前画面。
   旧服务端模式无新信（`204`）或网络失败时短按保持原画面；拔出 USB 空闲后设备进入 PSM+，再短按侧键应唤醒取信。
   插着 USB 保持常规模式时，OSS 直读模式下无需按侧键，等待 `AUTO_POLL_SECONDS` 到点会自动查新信；
   日志应出现 `auto poll check` → `manifest 200`，有新信时再出现 `download 200`、`displayed fast oss page`、
   `displayed oss inbox` 并推进 cursor；无新信时只有 `manifest 200` 与 `no new inbox message, keep current picture`。

本地无真机时的完整模拟验证（已执行通过）：

```bash
cd k8902/server
python3 selftest.py --write-samples
# 另起终端：python3 app.py，然后用上面的 curl 流程发信→next→下载 172800 字节→ack→204
```

已在本机完成的验证：`render.py --selftest` 与 `selftest.py` 全部通过；预览为 2× 超采样平滑水墨灰阶 RGB 图，
正文用楷体（ukai.ttc），断行符合标点优先与均衡要求（如「记得喝水，」/「今天也要好好吃饭。」），
60 字长文 6 行均衡排下；样例 `.bin` 长度 172800 且索引全部落在 `{0,1,2,3,5,6}`，
黄色索引为 0，朱红/墨绿/淡青只出现在印章/竹叶/水纹区域，远山点阵疏密在 3%–35% 之间；
`selftest.py` 还覆盖大字信笺自适应字号（短文 40–48px、150 字一页 30–34px、超一页 32px 分页）、
每页 172800 字节与合法索引、`/api/v1/capabilities`、一页 150 字上限校验（超限 400 提示不截断）、
`send.html` 上限提示、逐页 `/next`→ack→`204`（loop=0）、循环队列与排队优先级、`seed_letters.py`
幂等重跑以及旧库自动补列迁移（测试只用临时新信/合成内容，不依赖历史个人信件）；
OSS inbox 使用本地 mock OSS HTTP 服务验证了 V1 签名 List/Get/Put、`/next` 自动同步并分页入队、
重复 sync 去重、新 key 再入队、坏 JSON 跳过、同步失败不阻塞 `/next`，以及 `oss_inbox.py` CLI 与
`upload_letters_to_oss.py`；OSS 直读模式使用 mock OSS 验证了 HTTPS 预签名 URL 签名与有效期、
`publish_oss.py` 默认 `manifest.loop=[]` 且不上传历史循环信、inbox 持久化 seq 单调、重复发布幂等、
缺失点阵重新渲染、最近 10 封新信环形队列（12 封后只留最近 10 封且多页信整封完整保留、
新信挤掉最旧一封、裁剪后 seq 仍单调、`--max-letters` 可配置）、`love_local_daemon.py --once` 仅同步发布新信、
单实例锁与 OSS 未配置不崩溃；
`selftest.py` 的 API 全链路仍通过；本地管理 API（Flash Web 管理环形队列）使用 Flask test client + mock OSS +
临时 data-dir 验证了 GET/PATCH/DELETE、编辑保持队列位置/seq/单页 172800 点阵/OSS manifest 更新、
空/超过 150 字/未知 letter_id 报错、删除后不复活旧信补位、多页编辑合并删多余页、新信填满并挤掉最旧、
旧库 `letter_id`/队列迁移与多页分组、OSS 未配置 503、重复 publish/OSS sync 幂等以及与 daemon 并发锁；
真实启动 Flask 后用 curl 跑通发信（JSON/表单）→ `next` → 下载 172800 字节 → `ack` → `204`；
Lua 文件通过 Lua 5.3 `luac -p` 语法检查，并用本地 Lua 模拟环境跑通「取信→下载→drawIndex4(172800)→ack→空闲」控制流；
快刷使用 `test_fast_refresh.lua` 验证了 36 种原生字节转换、清底+A/B 相位数据、`.luac` 优先与 `.lua`
回退加载顺序、默认开启/false 关闭开关、快刷异常自动回退全刷以及旧服务端模式不加载快刷驱动；
`test_auto_poll.lua` 验证了自动轮询到点下载+快刷+推进 cursor、无新信只 GET manifest 不下载不刷屏、
`AUTO_POLL_SECONDS=0` 不轮询、手动侧键刷新后重置计时、自动轮询/24 小时维护 wait 超时不误重启、
电池模式仍进入 PSM+ 且 PSM+ 进入超时照常重启；`test_ring_queue.lua` 验证了最近 10 封环形队列的
手动循环（3 封/多页、新信优先、裁剪后 last_seq 指向旧页回到现存第一页、旧 cursor 兼容）以及
自动轮询只推新信、不翻旧队列。

---

## 7. 已知限制与未验证项

- **真机验证范围**：A02 Fast v3 快刷已在 K8902 真机验证（`.luac` 加载成功、约 6.8 秒、主人已确认观感正常、默认开启）；
  其余流程主要在 x86 Linux 上用模拟环境与 Flask 自测通过，尚未全面真机烧录验证。
- **显示方向/打包**：`ROTATION`、`FLIP_X/FLIP_Y`、`NIBBLE_ORDER` 基于出厂逻辑推断，真机可能需按上文调整一次；
  全刷约 30 秒、快刷参考约 6.4 秒（K8902 真机实测约 6.8 秒），其余硬件时序及图片内容显色待真机确认。
- **快刷开关与校准**：A02 Fast v3 驱动已移植并**默认开启**（`FAST_REFRESH=true`），真机验证约 6.8 秒、
  主人已确认水墨信笺观感正常；若朝向与全刷不同可用
  `FAST_ROTATE_180`/`FAST_SWAP_NIBBLES`/`FAST_REVERSE_BYTES` 校准，观感或耗时不符合预期可改回
  `FAST_REFRESH=false` 走全刷；快刷异常会自动回退全刷。
- **无 OTA / 电量上报**：v0.2.5 不接 `libfota3`、`excloud` 或 EBOOK 平台，也不上报电池电压；升级靠 Luatools 重新烧录脚本。
  固件保留上游 `libs/exepd_ist7601.lua` 作为参考，并新增 `libs/a02fast_ist7601.lua` 作为默认 A02 Fast v3 快刷（可配置关闭）。
- **无漂流瓶后台 / 多用户**：服务端是本地 M1/MVP 子集，没有账号体系、漂流瓶先审后发、举报、限流、消息过期与
  生产级鉴权、HTTPS 终止；投递页链接泄露等同于发信权限，请只在可信网络/自托管环境演示。
- **电池与 PSM+ 行为**：完全沿用出厂 `gallery.lua` 的侧键、USB 检测、PSM+ 进入/超时与 24 小时维护喂狗逻辑，
  未针对「每天多封信」做新的续航标定；自动轮询默认只在插电/醒着（USB 在线）时生效，拔 USB 后仍进入 PSM+，
  电池模式仍靠侧键查看，不支持电池深度休眠定时唤醒轮询；真实续航、外置看门狗时序待真机确认。
- **配置方式**：`MANIFEST_URL`（OSS 直读预签名地址）或 `BASE_URL`/`DEVICE_TOKEN` 编译在 `config.lua` 中，修改后需重新烧录脚本；不支持设备端动态配对/配网。
- **HZFont / 多级色彩**：未确认 K8902 是否支持硬件字库或厂商多级色彩方案；本实现使用 6 色 4-bit 索引位图。
- 如真机 4G 无法直连本地 HTTP 服务，请把 `BASE_URL` 换成设备可访问的局域网地址或 HTTPS 地址，并确认 SIM 卡流量可用。

---

## 8. 署名与许可

- 创意、产品文档与投递端设计来自「来自爱的信」(Letters from Love)：
  https://gitee.com/paulmark/letters-from-love ，作者 paulmark（熊子峰），MIT License；
- 固件底层屏幕/低功耗/看门狗逻辑、`libs/exepd_ist7601.lua` 与 `libs/a02fast_ist7601.lua`
  （A02 Fast v3 双相快刷时序/波形，改编自 `module/Air8902/Desktop_Dashboard/code/a02fast.lua`）来自
  [openLuat/LuatOS](https://gitee.com/openLuat/LuatOS) `module/Air8902/factory` 与 `Desktop_Dashboard` @ master，
  版权归 openLuat/LuatOS 原作者，请同时遵守上游项目许可；来源注释保留在对应 `libs/*.lua` 文件头中；
- 本项目新增适配代码按 MIT License 发布，详见仓库根目录 [`LICENSE`](../LICENSE) 与 [`NOTICE.md`](../NOTICE.md)。

> 本适配是社区开源实现，不是合宙官方产品；请勿声称是官方固件。
