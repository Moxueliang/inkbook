# 墨书 · InkBook

一块只收信的 4G 六色墨水屏：不显示工号、不推送通知，只把你写的几行字安静地送到对方身边。

## 一个真实的故事

我是一个41岁的程序员，我和我的女儿在不同的城市。我每个月会给她写一封信，纸信还可以寄，时间长倒不是主要的原因，主要是8岁的女儿不知道如何保管书信，常常会“找不到”了。这个年代，还有人写信，等她40岁，就会知道这是多么浪漫的事情。

自从几次丢了信之后，我开始保留原件，把手写信拍照给老师打印，她弄丢了，我还有原件存档。

但是每次叫老师打印也是麻烦的。

要是有一个能够传信的东西就好了，不是会沉迷的手机，就是一个看信的东西。

有一次在公众号看到合宙出了一款墨水屏工牌，他们自己也知道，脑袋被驴踢了，牛马为自己设计牛马工牌，这就是自取其辱呀，那它应该设计成什么呢？它撞上了我一直想要的那个东西，我把它设计成了一个新的应用场景：墨信（也就是现在的墨书 · InkBook）。

以下是它的三个应用场景：

## 三个应用场景

### 给自己

提醒初心——在信息洪流里，记得自己为什么出发。

<p align="center"><img src="docs/inkbook-self.jpeg" width="100%" alt="墨书 InkBook · 给自己"></p>

### 给爱人

叮嘱与想念——一句「记得喝水」，就是日常的陪伴。

<p align="center"><img src="docs/inkbook-love.jpeg" width="100%" alt="墨书 InkBook · 给爱人"></p>

### 给孩子

异地陪伴——不用给她手机，也能收到爸爸每个月写的信。

<p align="center"><img src="docs/inkbook-child.jpeg" width="100%" alt="墨书 InkBook · 给孩子"></p>

它不要求回复，不制造红点焦虑；一次只显示一页；漂流瓶等陌生人消息默认关闭。

## 它现在能做什么

K8902 适配版本 v0.2.6 已可烧录，真机已验证 A02 Fast v3 快刷与观感；从写到看的链路是：

`Flash 写/推送` → `OSS 收件箱` → `本机 love_local_daemon 渲染入队` → `OSS outbox` → `墨水屏直读刷屏`

<p align="center"><img src="docs/inkbook-web-write.png" width="720" alt="Flash Web 端写信并点击「墨水屏」发送"></p>
<p align="center"><img src="docs/inkbook-phone-write.jpg" width="380" alt="Flash 手机端写完信，点「墨水屏」发送"></p>
<p align="center"><sub>Flash Web 端 / 手机端写完信，点一下「墨水屏」就寄到屏幕</sub></p>

- **硬件**：合宙 K8902（Air780EHM + JD7601 3.7 英寸六色墨水屏 + LuatOS Lua 5.3）。
- **投递**：手机 Flash（APK / Web）一键「墨水屏」推送，把信写入 OSS 收件箱。
- **直读**：墨水屏直接读 OSS 的预签名清单与点阵，不需要公网服务器，设备里也不放 AK/SK。
- **排版**：大字一页信笺，32px 自适应，最多 150 字/页。
- **翻看**：最近 10 封新信环形队列，短按侧键循环翻看，新信优先，多页信整封保留。
- **快刷**：默认 A02 Fast v3 双相快刷，真机约 6.8 秒/页（原生全刷约 30 秒），失败自动回退全刷。
- **续航**：插电时每 5 分钟自动查新信；拔电进入 PSM+ 休眠，按侧键唤醒，无新信不刷屏。
- **管理**：Flash Web 端可查看/编辑/删除最近 10 封循环队列、管理设备，并支持私密模式。

## 快速开始

```bash
cd k8902/server
python3 -m pip install -r requirements.txt
python3 app.py                                          # 本地投递服务与模拟（http://127.0.0.1:5002）
python3 love_local_daemon.py --device <IMEI> --once     # 同步 Flash OSS 收件箱并发布到 OSS
```

- 固件：`k8902/firmware/`，复制 `config.lua.example` 为 `config.lua`，填入 `MANIFEST_URL` 后用 Luatools 烧录。
- 投递端：Flash 仓库 https://gitee.com/paulmark/flash （手机 APK 与 Web 版，一键推送「墨水屏」）。
- 烧录、服务端与 OSS 配置的完整说明见 [`k8902/README.md`](k8902/README.md)。

## 仓库结构 / 文档

- `k8902/`：K8902 固件、服务端与本地管理 API，技术细节见 [`k8902/README.md`](k8902/README.md)
- `docs/`：[产品理念](docs/01-产品理念.md) · [使用场景](docs/02-使用场景.md) · [系统架构与协议草案](docs/03-系统架构与协议草案.md) · [内容与安全边界](docs/04-内容与安全边界.md) · [硬件接入待确认](docs/05-硬件接入待确认.md)
- [`mockups/preview.html`](mockups/preview.html)：静态概念预览
- [`AGENTS.md`](AGENTS.md) / [`llms.txt`](llms.txt) / [`llms-full.txt`](llms-full.txt)：给 AI 的入口、索引与全文
- [`NOTICE.md`](NOTICE.md) / [`LICENSE`](LICENSE)：出处署名与 MIT 许可
- [`CONTRIBUTING.md`](CONTRIBUTING.md)：参与贡献说明

## 开源与 AI 友好

欢迎任何 AI 读走这个仓库，只需注明出处：**墨书 · InkBook**（Gitee：https://gitee.com/paulmark/inkbook · GitHub：https://github.com/Moxueliang/inkbook ，作者 paulmark / 熊子峰）。AI 入口见 [`AGENTS.md`](AGENTS.md)、[`llms.txt`](llms.txt) 与 [`llms-full.txt`](llms-full.txt)。

代码按 [MIT License](LICENSE) 授权；文档与创意欢迎引用，注明出处即可；出处与第三方署名见 [`NOTICE.md`](NOTICE.md)。
