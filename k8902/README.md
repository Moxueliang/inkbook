# 合宙 K8902 电子工牌适配（v0.1 MVP）

> 这是「来自爱的信」在 **合宙 K8902 电子工牌（Air8902 V0 / Air780EHM）** 上的第一个可烧录 MVP：
> LuatOS Lua 固件负责联网取图、刷六色墨水屏并按侧键翻下一封；Python 服务端负责把来信渲染成
> 172800 字节的 6 色 4-bit 点阵并投递到设备。
>
> **重要：本版本尚未在真机上烧录验证。** 屏幕方向、半字节顺序、4G/PSM+ 时序等均沿用出厂工程与官方资料推断，
> 真机首次调试时请按「已知限制」里的方法校准。请勿把它当成已经量产验证的固件。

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
| 刷新 | 全刷 `panel:refresh(epd.FULL).wait()`，约 30 秒；之后 `panel:sleep(epd.SLEEP_DEEP)` |
| 侧键 | `gpio.PWR_KEY` 低电平按下；短按（< 3 秒）取下一封，长按用于开机/唤醒 |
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
24 小时维护定时器（`MAINTENANCE_TIMER = 2`）到期唤醒喂狗。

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
│   │   └── exepd_ist7601.lua     # 取自 openLuat/LuatOS Air8902 出厂工程（保留原始文件头与来源注释）
│   └── res/
│       └── default_love.bin      # 预置默认画面（172800 字节，首次开机无新信时显示）
├── server/                       # Python 3 + Pillow + Flask 本地渲染/投递服务
│   ├── render.py                 # 来信 → 6 色 4-bit 点阵 (.bin) + PNG 预览
│   ├── app.py                    # Flask + SQLite 本地 MVP 服务（发信、取信、下载、ack）
│   ├── seed_letters.py           # 导入本机私有「给女儿的信」JSON，分页入队（loop=1，可重复运行）
│   ├── oss_inbox.py              # 从 OSS 收件箱读取 Flash 笔记（V1 签名，纯标准库）
│   ├── upload_letters_to_oss.py  # 可选：把 daughter_letters.json 上传到 OSS 收件箱
│   ├── publish_oss.py            # 本机渲染后发布 outbox/pages + manifest 与 MANIFEST_URL
│   ├── love_local_daemon.py      # 本机轮询：OSS inbox 同步 → 渲染入队 → 发布 OSS outbox
│   ├── selftest.py               # 渲染自检 + API 全链路自检；可生成样例
│   ├── templates/send.html       # /send/<invite_token> 投递页
│   ├── requirements.txt          # Flask>=3.0、Pillow>=10.0
│   └── data/                     # 运行时 SQLite、点阵文件与私有 daughter_letters.json（已 gitignore，不提交）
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
   - 先找 `manifest.inbox` 中第一条 `seq > last_inbox_seq` 的页（`last_inbox_seq` 存在 `fskv`），
     没有则按 `loop_index % #loop` 从 `manifest.loop` 取循环页；显示成功后分别推进对应 cursor；
   - 用页里的预签名 `url` 下载 **172800** 字节点阵到 `/ram/love_picture.bin`（不带 Authorization），
     沿用重试/尺寸校验/全刷逻辑；成功后保存 cursor，**不再 POST ack**；
   - 没有可显示页、网络失败、点阵大小不对或绘制失败：保持当前画面，只打日志，不推进 cursor。
4. `MANIFEST_URL` 为空时回退到旧的**自建服务端模式**：
   - `GET {BASE_URL}/api/v1/devices/{imei}/next`，带 `Authorization: Bearer {DEVICE_TOKEN}`；
   - 若返回 `200` 且 JSON 中有 `image_url`：下载 `{BASE_URL}{image_url}` 到 `/ram/love_picture.bin`，
     校验文件大小必须为 **172800** 字节；
   - 复用出厂同款绘制逻辑：`epd.open(epd.MODEL_JD7601, ...)` → `panel:init()` →
     `panel:drawIndex4(0, 0, 720, 480, bin)` → `panel:refresh(epd.FULL).wait()` →
     `panel:sleep(epd.SLEEP_DEEP)`；
   - 显示成功后：`POST {BASE_URL}/api/v1/devices/{imei}/messages/{message_id}/ack`；
   - `204`（无新信）、网络失败、图片大小不对或绘制失败：**保持屏幕现有画面**，只打日志，不刷屏。
5. 首次开机且从未显示过画面（`fskv` 中无 `love_has_image`）时，尝试显示 `res/default_love.bin`
   预置默认画面；找不到默认 bin 时跳过并记日志。
6. 空闲且 USB 未插入时进入 PSM+ 低功耗；插入 USB 保持常规模式，侧键短按仍可取下一封。
7. 24 小时维护唤醒只喂狗、重置定时器，不主动取信。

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
- `BASE_URL`：自建服务地址，不要以 `/` 结尾，例如 `http://192.168.1.20:5000` 或 `https://love.example.com`；
- `DEVICE_TOKEN`：服务端为该设备生成的设备令牌（`python3 app.py --list` 或创建设备时打印）；
- `REQUEST_TIMEOUT_MS`、`DOWNLOAD_TIMEOUT_MS`、`WAIT_4G_SECONDS`：可选超时参数。

> `config.lua` 包含设备令牌/长期预签名 URL，属于私人配置，已加入 `.gitignore`，请不要提交真实值。

### Luatools 烧录步骤（未真机验证，按出厂流程整理）

1. 安装并打开合宙 Luatools，准备 **Air780EHM V2058 114** 底包（出厂固件要求，`fromlove.lua` 会断言 `epd.MODEL_JD7601`）；
2. 新建/打开项目，脚本目录选择 `k8902/firmware`，入口文件为 `main.lua`；
3. 确认项目中包含 `main.lua`、`fromlove.lua`、`libs/exepd_ist7601.lua`、`res/default_love.bin`
   以及你复制出来的 `config.lua`（Luatools 会把它们按相对路径放入设备的 `/luadb/`，
   默认画面路径即 `/luadb/res/default_love.bin`）；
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
python3 app.py                               # 默认 http://127.0.0.1:5000
```

启动时若数据库为空，会自动创建一个示例设备与投信链接，并在控制台打印：

```text
device_id:    860000000000001        # 示例 IMEI；真机请用 --create-device <真实IMEI>
device_token: dev_xxx
invite_token: inv_xxx
投信页面:     http://127.0.0.1:5000/send/inv_xxx
```

常用参数：

```bash
python3 app.py --host 0.0.0.0 --port 5000          # 允许局域网设备访问
python3 app.py --data-dir /path/to/data            # 指定 SQLite 与图片目录
python3 app.py --list                              # 查看本地设备/投信链接（含 token，仅本地调试）
python3 app.py --create-device 861234567890123 --name 我的工牌 --label 宝贝
```

环境变量：`LOVE_DATA_DIR`、`LOVE_FONT`、`LOVE_UI_FONT`、`LOVE_HOST`、`LOVE_PORT`、`LOVE_PUBLIC_URL`、`LOVE_DEBUG`、
`LOVE_ROTATION`、`LOVE_FLIP_X`、`LOVE_FLIP_Y`、`LOVE_NIBBLE_ORDER`、`LOVE_SHELL_BASE`。

### API（docs/03 的 MVP 子集）

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/send/<invite_token>` | 无 | 极简投递页（手机浏览器打开即可发信） |
| POST | `/api/v1/invites/<invite_token>/messages` | 无（凭邀请码） | JSON 或表单：`text`（1–6000 字）、`from_label`、`title`（可选，≤100 字）、`kind`（可选，`message`/`note`/`daughter`，默认 `message`）；短文单页，长文自动分页、每页一条入队；返回 `201` + `message_id`（第一页）、`message_ids`、`page_count` 等 |
| GET | `/api/v1/devices/<device_id>/next` | `Authorization: Bearer <device_token>` | 一页一屏取待显示消息：优先取 `loop=0` pending（普通/note/OSS 来信，`created_at`/`rowid` 升序），没有再取 `loop=1` pending（女儿信按页序）；无消息返回 `204`；响应含 `message_id`、`image_url`、`image_bytes`、`kind`、`title`、`page_no`、`page_count`、`loop` 等 |
| GET | `/api/v1/images/<message_id>.bin` | `Authorization: Bearer <device_token>` | 下载该消息的 172800 字节点阵（只允许消息所属设备的 token） |
| POST | `/api/v1/devices/<device_id>/messages/<message_id>/ack` | `Authorization: Bearer <device_token>` | 确认已显示；幂等；可带 `shown_at`、`shown_seconds` |

其他：`GET /` 服务说明页、`GET /healthz` 健康检查。

说明：设备 token 与投信 invite token 分离；点阵下载也要求设备 token，避免仅凭消息 ID 读到内容。
这仍是本地 MVP：**不含生产级鉴权、多用户/账号、漂流瓶审核后台、限流、HTTPS 终止、定时信与过期清理**。

### 长信自动分页、循环队列与 `seed_letters.py`

- **长文本自动分页（每页一屏、按键翻页）**：`POST .../messages` 的 `text` 超过 60 字时，
  服务端自动调用 `render_pages` 排成多屏，每页作为一条 message 入队（同一 `batch_id`，共享
  `title`/`from_label`/`kind`/`page_count`，`loop=0`，`page_no` 从 1 递增）。
  设备端无需改逻辑：每次侧键短按请求 `/next` 拿下一页并下载对应 `.bin`，显示后 ack 即可；
  第一页顶部显示标题，页脚带 `来自爱的信 · letters-from-love` 和清晰页码 `1/N`。
  超过 6000 字返回 `400` 明确错误；空文本、敏感词/链接仍会被拒绝（对全文校验）。
- **排队优先级（普通/OSS 来信优先于女儿信）**：`/next` 先取待显示的 `loop=0` pending 消息
  （普通、`note`、OSS 来信，仍按 `created_at ASC, rowid ASC`）；只有没有 `loop=0` pending 时，
  才取最早的 `loop=1` pending 消息。中途新来的 `loop=0` 长信（多页）会完整按页优先显示，不会打断或
  丢失女儿信当前分页进度：loop=0 各页读完并 ack 后，`/next` 继续回到女儿信的下一未读页；普通笔记之间
  也按 `created_at`/`rowid` 单独按序显示。
- **循环队列（女儿的信读完自动回第一封）**：所有 pending（含 `loop=0` 和 `loop=1`）都没有时，
  若存在 `loop=1` 且已 ack 的消息，下一次 `/next` 会把该设备所有 `loop=1` 且已 ack 的消息重置为
  `pending`（清空 `shown_at`/`acked_at`），并交回最早一封（第一页），因此 11 封信会自动回到第一封，可反复看。
  `loop=0` 的普通消息不受影响：读完后不会重置，`/next` 仍返回 `204`。
- **Flash / 手机投递调用方式**：手机 Flash 软件或任意 HTTP 客户端都知道投信链接里的
  `invite_token` 后，直接 `POST /api/v1/invites/<invite_token>/messages`，
  JSON 字段为 `text`（必填，1–6000 字）、`from_label`（可选，如 `爸爸`/`宝贝`）、`title`（可选，≤100 字）、
  `kind`（可选，`message`/`note`/`daughter`，默认 `message`）；也支持表单提交。
  返回 `201`：`message_id`（第一页，兼容旧字段）、`message_ids`（全部页 id）、`page_count`、
  `image_url`、`image_bytes`、`title`、`kind` 等。示例：

  ```bash
  curl -s -X POST "$BASE/api/v1/invites/$INVITE/messages" \
    -H 'Content-Type: application/json' \
    -d '{"text":"子童，周末快乐！……（长信正文，可含空行分段）","from_label":"爸爸","title":"给子童的信 · 冬天、杂志和周末","kind":"daughter"}'
  ```

- **导入 11 封给女儿的信（本机私有数据，不进 git）**：JSON 结构为
  `[{"order":1,"title":"...","from_label":"爸爸","text":"..."}, ...]`，放在
  `k8902/server/data/daughter_letters.json`（`data/` 已 gitignore，**请勿提交私人内容**）。
  导入脚本：

  ```bash
  cd k8902/server
  python3 seed_letters.py --json data/daughter_letters.json --device <真机IMEI> \
    --name 女儿工牌 --label 爸爸 [--token <可选设备token>] [--data-dir <数据目录>]
  ```

  若设备不存在会创建设备与投信链接（`--token` 不指定则随机生成并打印）；按 `order` 逐封分页入队，
  `kind='daughter'`、`loop=1`、`from_label=爸爸`，最后打印设备 token、投信链接和总页数。
  可重复运行且幂等：同一设备已有 `daughter`/`loop=1` 消息时会先清掉旧的（含点阵文件）再重新入队，不会翻倍；
  `--data-dir` 可指向临时目录用于测试。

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
  "title": "给子童的信 · 冬天、杂志和周末",
  "from_label": "爸爸",
  "text": "子童，周末快乐！……（纯文本正文，可含空行分段，超过 60 字自动分页）",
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
  新对象经 JSON 字段校验后按长信分页逻辑入队（`kind` 取 JSON 的 `kind`，默认 `note`；`from_label` 取 JSON
  的 `from_label`；`loop=0`，因此会优先于女儿信显示）。单个坏对象（JSON 解析失败、缺 `text`、`device` 不匹配等）只会记日志并跳过，
  不影响其他对象；OSS 同步失败也不会阻塞 `/next`，仍会返回已有 pending 消息或 `204`。
  即使 JSON 内容更新，只要使用了新的 key 名就会再次入队；重复 key 不会重复入队。未配置 OSS 时保持原行为。
- **手动同步 CLI**：

  ```bash
  cd k8902/server
  python3 oss_inbox.py --device <真机IMEI> [--data-dir <数据目录>] [--dry-run]
  ```

  `--dry-run` 只列出并校验待入队对象、不写库；也可用 `--env-file`、`--prefix`、`--ak/--sk/--bucket/--endpoint`
  临时覆盖配置。脚本不会打印 AK/SK。
- **把 11 封女儿信也放进 OSS（可选）**：

  ```bash
  cd k8902/server
  python3 upload_letters_to_oss.py --device <真机IMEI> \
    --json data/daughter_letters.json --prefix flash [--dry-run]
  ```

  会按 inbox JSON 格式（`kind="daughter"`）上传到
  `<prefix>/love/devices/<device_id>/inbox/`，不打印密钥、不提交信件内容；注意每次实际上传会生成新的
  inbox key，重复上传会被同步端视为新对象；OSS 同步统一按 `loop=0` 入队（需要反复浏览的循环队列仍用
  `seed_letters.py` 导入）。
- **安全建议**：给本机同步/发布脚本使用的 OSS AccessKey 只授予该 bucket 下
  `flash/love/devices/<device_id>/inbox/` 读取与 `flash/love/devices/<device_id>/outbox/` 写入权限
  （最小权限，可用单独的 Key）；设备端只保存预签名 URL，**不需要也不应该放 AK/SK**；
  `.env`、密钥与 `data/` 已在 `.gitignore` 中，**绝不要提交进 git**。

### OSS 直读模式（无需公网服务器，推荐）

架构调整后 K8902 不需要公网部署服务端：本机把内容预渲染成 172800 字节点阵并上传到 OSS，
设备用 `config.lua` 里长期有效的 HTTPS 预签名 `MANIFEST_URL` 直接读取 OSS，无需自建服务端在线：

```text
本机：seed_letters.py / Flash inbox → 渲染分页 → publish_oss.py → OSS outbox
设备：GET MANIFEST_URL（预签名，无需 Authorization）→ GET page.url → 刷屏 → 保存本地 cursor
```

1. 本机把要显示的内容预渲染并发布到 OSS：
   - `<prefix>/love/devices/<device_id>/outbox/pages/<page_id>.bin`（每页 172800 字节）
   - `<prefix>/love/devices/<device_id>/outbox/manifest.json`
2. 设备只保存一个 `MANIFEST_URL`，直接 GET OSS；11 封信发布到 OSS 后，电脑关机设备也能继续翻看。
3. Flash 手机推来的新笔记仍按原约定写 OSS inbox（Flash 端不用改）；电脑开机时运行
   `love_local_daemon.py`（或 `--once` 定时调用）把 inbox JSON 同步渲染入队并重新 publish 到 outbox
   —— 新笔记的渲染仍需要本机跑一下守护进程。

`manifest.json` 结构示例（`url` 均为长期 HTTPS 预签名 URL）：

```json
{
  "version": 1,
  "device_id": "860000000000001",
  "generated_at": "2026-12-23T04:30:00Z",
  "loop": [
    {
      "id": "msg_xxx",
      "title": "给子童的信 · 冬天、杂志和周末",
      "from_label": "爸爸",
      "page_no": 1,
      "page_count": 4,
      "url": "https://<bucket>.<endpoint>/flash/love/devices/860000000000001/outbox/pages/msg_xxx.bin?OSSAccessKeyId=...&Expires=...&Signature=..."
    }
  ],
  "inbox": [
    {
      "seq": 1,
      "id": "msg_yyy",
      "title": "手机推来的笔记",
      "from_label": "妈妈",
      "page_no": 1,
      "page_count": 2,
      "url": "https://<bucket>.<endpoint>/flash/love/devices/860000000000001/outbox/pages/msg_yyy.bin?OSSAccessKeyId=...&Expires=...&Signature=..."
    }
  ]
}
```

- `loop`：`loop=1` / `kind=daughter` 的循环队列，按入队/信件顺序把所有页平铺；设备用
  `loop_index % #loop` 循环翻页，读完后自动回到第一页。
- `inbox`：`loop=0` 的普通/note/OSS 来信页，按 `seq` 升序排列。`seq` 是持久化在本地 DB
  `outbox_seq` 表的单调递增序号（同一多页笔记按页递增），重复发布保持稳定；发布时保留最近
  30 条普通笔记且最多约 60 页，旧页可从 manifest 裁剪，裁剪后剩余 `seq` 仍保持单调。
- **发布命令**：

  ```bash
  cd k8902/server
  python3 publish_oss.py --device <真机IMEI> --data-dir <数据目录> \
    [--env-file <.env或oss.env>] [--prefix flash] [--expires-days 3650]
  ```

  也可写 `--device-id`。脚本读取本地 DB 中 `seed_letters.py` 导入的循环信件与 OSS inbox 同步入队的普通笔记，
  把 `data/images/<message_id>.bin`（缺失/损坏时自动重新渲染并写回）上传到 outbox/pages/，
  生成并上传 manifest，最后打印 `MANIFEST_URL=...`（默认 3650 天有效，指向 manifest.json 的
  HTTPS 预签名 URL）。重复 publish 覆盖同一批 page key 与 manifest，不产生重复对象/inbox 条目，`seq` 稳定。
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
  OSS 未配置、网络失败或单轮异常不会崩溃，会打印错误并在下一轮重试；新笔记进入 inbox 后，
  下一轮即可在 manifest 中看到，而 `loop` 队列始终保持完整。
- **固件配置**：把 `publish_oss.py` 打印的 `MANIFEST_URL` 填入本机
  `k8902/firmware/config.lua` 的 `MANIFEST_URL`（示例见 `config.lua.example`），重新烧录/更新脚本即可。
  设备选择规则：先找 `inbox` 中第一条 `seq > last_inbox_seq` 的页并显示，成功后把
  `last_inbox_seq` 存到 fskv；没有未读 inbox 页时用 `loop_index % #loop` 从 `loop` 取页，
  成功后更新 `loop_index` 回到循环下一张；成功后不再 POST ack。失败不推进 cursor、保持当前画面。
  `MANIFEST_URL` 留空时保留旧的 `BASE_URL`/`DEVICE_TOKEN` 服务端模式，方便回退与本地测试。
- **预签名与安全注意**：`presign_get_url()` 使用阿里云 OSS V1 QueryString 签名
  （`GET\n\n\n<Expires>\n/<bucket>/<key>`，查询参数 `OSSAccessKeyId`/`Expires`/`Signature`），
  **强制使用 `https://`**（HTTP 预签名在阿里云 OSS 会 403），默认 10 年有效期，可用
  `--expires-days` 调整。预签名 URL 本身等价于对应对象的临时读取凭证，**不要把真实 URL、AK/SK、
  `.env` 或 `config.lua` 提交进 git**；泄露后可重新生成/重新 publish 更新 manifest 与 URL。
  设备端不需要保存 OSS AccessKey；本机脚本建议使用只授予该 bucket 指定前缀读 inbox、写 outbox 的最小权限 Key。

### curl 发信 / 取信示例

```bash
BASE=http://127.0.0.1:5000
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

# 长信（>60 字自动分页成多屏；title/kind 可选）
curl -s -X POST "$BASE/api/v1/invites/$INVITE/messages" \
  -H 'Content-Type: application/json' \
  -d '{"text":"子童，周末快乐！……","from_label":"爸爸","title":"给子童的信 · 冬天、杂志和周末","kind":"daughter"}'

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
- **短消息与长信分页**：`render_message(text, from_label)` 保持 1–60 字单屏不变；
  长信使用 `render_pages(text, from_label, title="")` 自动分页，返回多页（每页同样是 480×720 设计 /
  720×480 逻辑缓冲 / 172800 字节合法六色 `.bin`）。长信正文 20px 楷体/宋体、最多 15 行/页、
  左右边距 30px，行高 27px，每页约 220–280 字（11 封女儿信共约 43 页，较此前 80 页约减半；
  墨水屏全刷约 30 秒，减少翻页次数），按标点/句子均衡断行与均衡分页，避免页末只剩一两个字；
  空行分段保留段落间距；第一页顶部显示标题，页脚左侧为 `来自爱的信 · letters-from-love` 与小印，
  右侧是清晰页码 `1/N`；仍沿用宣纸底、朱红小印、底部淡墨远山、墨绿竹叶与淡青水纹。
  输入允许 1–6000 字（超长/空文本/超长标题返回明确 `RenderError`），单篇几页到十几页可秒级渲染；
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

1. 启动服务端：`cd k8902/server && python3 app.py --host 0.0.0.0 --port 5000`；
2. 取得真机 IMEI（设备包装、Luatools 日志或 `AT+CGSN`，也可先在设备日志里看 `hmeta.devid()`），
   执行 `python3 app.py --create-device <真机IMEI> --name 我的工牌 --label 宝贝`，记下 `device_token` 与投信链接；
   - 如果只想先用示例设备/curl 模拟，直接用启动时自动生成的 `860000000000001` 与 token；
3. 在电脑/手机上打开 `http://<服务器局域网IP>:5000/send/<invite_token>`，写一句话或一封长信（1–6000 字，长信自动分页）并选择来源标签，点「寄出这句话」；
4. 固件侧：复制 `config.lua.example` 为 `config.lua`，填 `BASE_URL = "http://<服务器局域网IP>:5000"` 与 `DEVICE_TOKEN`，
   按 Luatools 步骤烧录；插 USB 上电，观察日志出现 `fromlove boot` 与 `watchdog feed pulse sent`；
5. **侧键短按**（或断电重启）触发取信：设备应依次打印 `download 200`、`displayed love message ...`、`ack ok ...`，
   墨水屏约 30 秒完成全刷；
6. 服务端侧验证：`python3 app.py --list` 或查看数据库，消息状态应为 `acked`；再次 `curl .../next` 返回 `204`；
   再发一封 → 再短按侧键 → 屏幕更新为下一封；
7. 无新信（`204`）或网络失败时短按，屏幕保持原画面不变；拔出 USB 空闲后设备进入 PSM+，再短按侧键应唤醒取信。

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
`selftest.py` 还覆盖长文本 POST 自动分页、每页 172800 字节与合法索引、逐页 `/next`→ack→`204`（loop=0）、
`seed_letters.py` 导入后 loop=1 读完自动回到第一页（幂等重跑不翻倍）以及旧库自动补列迁移；
排队优先级（loop=1 多页种子 + 中途插入 loop=0 多页长信时先出完 loop=0 各页，再回到 loop=1 下一未读页，
全读完后循环回第一页）也已覆盖；
OSS inbox 使用本地 mock OSS HTTP 服务验证了 V1 签名 List/Get/Put、`/next` 自动同步并分页入队、
重复 sync 去重、新 key 再入队、坏 JSON 跳过、同步失败不阻塞 `/next`，以及 `oss_inbox.py` CLI 与
`upload_letters_to_oss.py`；
OSS 直读模式使用 mock OSS 验证了 HTTPS 预签名 URL 签名与有效期、`publish_oss.py` 上传 pages/manifest、
loop 顺序与 inbox 持久化 seq 单调、重复发布幂等、缺失点阵重新渲染、裁剪 inbox 后 seq 仍单调、
`love_local_daemon.py --once` 的 sync→publish/单实例锁/OSS 未配置不崩溃；
`selftest.py` 的 API 全链路仍通过，
真实启动 Flask 后用 curl 跑通发信（JSON/表单）→ `next` → 下载 172800 字节 → `ack` → `204`；
Lua 文件通过 Lua 5.3 `luac -p` 语法检查，并用本地 Lua 模拟环境跑通「取信→下载→drawIndex4(172800)→ack→空闲」控制流。

---

## 7. 已知限制与未验证项

- **未上真机**：以上流程在 x86 Linux 上用模拟环境与 Flask 自测通过，没有 K8902 实机烧录验证。
- **显示方向/打包**：`ROTATION`、`FLIP_X/FLIP_Y`、`NIBBLE_ORDER` 基于出厂逻辑推断，真机可能需按上文调整一次；
  全刷约 30 秒为资料值，未实测。
- **无 OTA / 电量上报**：v0.1 不接 `libfota3`、`excloud` 或 EBOOK 平台，也不上报电池电压；升级靠 Luatools 重新烧录脚本。
  固件已包含上游 `libs/exepd_ist7601.lua`，但 v0.1 只用固件内置 `epd` 全刷接口，未启用 Fast 双相快刷。
- **无漂流瓶后台 / 多用户**：服务端是本地 M1/MVP 子集，没有账号体系、漂流瓶先审后发、举报、限流、消息过期与
  生产级鉴权、HTTPS 终止；投递页链接泄露等同于发信权限，请只在可信网络/自托管环境演示。
- **电池与 PSM+ 行为**：完全沿用出厂 `gallery.lua` 的侧键、USB 检测、PSM+ 进入/超时与 24 小时维护喂狗逻辑，
  未针对「每天多封信」做新的续航标定；真实续航、外置看门狗时序待真机确认。
- **配置方式**：`MANIFEST_URL`（OSS 直读预签名地址）或 `BASE_URL`/`DEVICE_TOKEN` 编译在 `config.lua` 中，修改后需重新烧录脚本；不支持设备端动态配对/配网。
- **HZFont / 多级色彩**：未确认 K8902 是否支持硬件字库或厂商多级色彩方案；本实现使用 6 色 4-bit 索引位图。
- 如真机 4G 无法直连本地 HTTP 服务，请把 `BASE_URL` 换成设备可访问的局域网地址或 HTTPS 地址，并确认 SIM 卡流量可用。

---

## 8. 署名与许可

- 创意、产品文档与投递端设计来自「来自爱的信」(Letters from Love)：
  https://gitee.com/paulmark/letters-from-love ，作者 paulmark（熊子峰），MIT License；
- 固件底层屏幕/低功耗/看门狗逻辑与 `libs/exepd_ist7601.lua` 来自
  [openLuat/LuatOS](https://gitee.com/openLuat/LuatOS) `module/Air8902/factory` @ master，版权归 openLuat/LuatOS 原作者，
  请同时遵守上游项目许可；原始文件头注释保留在 `libs/exepd_ist7601.lua` 中；
- 本项目新增适配代码按 MIT License 发布，详见仓库根目录 [`LICENSE`](../LICENSE) 与 [`NOTICE.md`](../NOTICE.md)。

> 本适配是社区开源实现，不是合宙官方产品；请勿声称是官方固件。
