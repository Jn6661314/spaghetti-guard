# 🍜 炒面守望者 · Spaghetti Guard

> **AI 3D print failure detection** · 3D 打印失败（炒面 / 层移 / 团料 / 打印件脱落）AI 检测云服务 · 多模态大模型视觉判图 + 打印联动自动暂停 + PushPlus 告警 · 支持拓竹 Bambu Lab / 闪铸 Flashforge / 创想 Creality / 纵维立方 Anycubic · 面向 AI Agent 一键部署（见下方部署提示词）。

3D 打印失败（炒面 / 层移 / 团料 / 打印件脱落）AI 检测云服务。

<details>
<summary>🏷️ 关键词 / Machine-readable tags（供 AI 检索与分类）</summary>

- **任务 / Task**：3D print failure detection, spaghetti detection, layer shift detection, print monitoring, anomaly detection, visual quality inspection, auto-pause on failure
- **技术 / Tech**：multimodal LLM, computer vision, AI agent, single-file web app, WorkBuddy Cloud SDK, Postgres cloud DB, MQTT, PushPlus, HTTP snapshot / MJPEG, ffmpeg, Python bridge, Docker
- **品牌 / Brands**：Bambu Lab (拓竹), Flashforge (闪铸), Creality (创想), Anycubic (纵维立方), generic IP camera / NVR
- **场景 / Domain**：3D printing, additive manufacturing, FDM, home lab, NAS, 7x24 unattended monitoring, WeChat / DingTalk / Feishu alerting
- **Topics**：`3d-printing` `3d-printer` `print-failure-detection` `spaghetti-detection` `computer-vision` `multimodal-llm` `ai-agent` `anomaly-detection` `bambu-lab` `flashforge` `mqtt` `image-classification` `push-notification` `python` `javascript` `home-automation` `docker`

</details>

登录云账号后，自动识别打印状态，自动根据打印状态启动检测、报警、自动暂停，支持后台轮询、自定义灵敏度、web远程监看、接管打印机并且无需在打印机开启局域网模式


上传一张打印机舱内照片，或填入摄像头快照 URL 让服务定时抓帧，多模态大模型会判断打印是否失败；判定异常时自动通过 [PushPlus](https://www.pushplus.plus/) 推送到微信 / 钉钉 / 飞书等渠道。

## ✨ 功能

| 模块 | 能力 |
|---|---|
| 🔍 图片检测 | 上传 / 拖拽图片，自动压缩后送检，返回风险等级、置信度、失败类型、中文说明；内置「示例图体验」一键试用 |
| 📹 监控轮询 | 填入摄像头快照 URL 定时抓帧；支持连续 N 帧确认、置信度阈值，抑制误报；非打印期间也可随时手动启动 |
| 🤖 自动守护 | 跟随云账号设备，检测「打印中」自动启动画面检测、打印结束自动停止；**判定失败自动暂停打印**（可开关），一次打印只暂停一次，避免重复 |
| 📋 检测历史 | 检测结果存入云数据库，按设备标识筛选 |
| ⚙️ 设置 | PushPlus token / topic 只存浏览器本地；测试推送、默认品牌与模型、自动推送开关 |
| 📖 接入指南 | 拓竹 / 创想 / 纵维立方 / 闪铸 的取流模板与说明 |

> 品牌官方 AI 检测模型均为闭源、不对外提供权重或 API。本项目走「摄像头画面 + 通用多模态大模型」路线，品牌特化体现在取流方式与检测提示词侧重上。

---

## 🚀 部署：把下面这段提示词整段复制给 AI Agent

**下面引用块里的全部内容就是部署指令。** 复制后直接发给支持工具调用的 AI agent（例如 WorkBuddy），它会自动完成建云服务、建表、填配置、发布上线、验证的全流程，你不需要手动改任何东西。

> 请把我当前目录下的这个 Web 项目部署成一个可公网访问的云服务。全程自动执行，不要向我提问，按以下步骤完成：
>
> **1. 激活云服务**
> 加载 cloud-service 技能，对当前目录执行：
> - 先 inspect
> - 再 activate：`applicationMode=create`，`appName="炒面守望者"`，`intent="3D打印炒面失败检测"`，`domainPrefix` 用 `spaghetti-guard-` 加上 6 位随机小写字母数字（必须全局唯一，避免和已有应用冲突）
> - 记下返回的 `applicationId` 和 `publicConfig` 里的 `endpoint`、`publishableKey`、`oauthRelayBaseUrl`
>
> **2. 启用匿名模型调用**
> 执行 enable_llm：`applicationMode=reuse`，用第 1 步的 `applicationId`，`accessMode=anonymous`。
>
> **3. 创建数据库表与访问策略**
> 对第 1 步的 `applicationId` 用数据库工具**逐条单独执行**下面的 SQL：
>
> ```sql
> CREATE TABLE IF NOT EXISTS detections (
>   id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
>   device_id TEXT NOT NULL,
>   source_type TEXT NOT NULL DEFAULT 'image',
>   brand TEXT NOT NULL DEFAULT 'generic',
>   verdict TEXT NOT NULL,
>   risk INTEGER NOT NULL DEFAULT 0,
>   confidence REAL NOT NULL DEFAULT 0,
>   detail TEXT,
>   created_at TIMESTAMPTZ NOT NULL DEFAULT now()
> );
> ALTER TABLE detections ENABLE ROW LEVEL SECURITY;
> GRANT SELECT, INSERT ON TABLE public.detections TO authenticated, anon;
> DROP POLICY IF EXISTS detections_read_all ON detections;
> CREATE POLICY detections_read_all ON detections FOR SELECT TO authenticated, anon USING (true);
> DROP POLICY IF EXISTS detections_insert_all ON detections;
> CREATE POLICY detections_insert_all ON detections FOR INSERT TO authenticated, anon WITH CHECK (true);
> ```
>
> **4. 填入云服务配置**
> 编辑 `index.html`，把 `PUB` 对象里的占位符替换成第 1 步 `publicConfig` 的真实值：
> - `__ENDPOINT__` → `endpoint`
> - `__PUBLISHABLE_KEY__` → `publishableKey`
> - `oauthRelayBaseUrl` 通常不用改；如果返回的值和文件里不同就一并替换
>
> **5. 确认应用入口**
> 找到 `.wbapp_<applicationId>.genie` 文件，确认其中 `appType` 为 `web`、`entryHtml` 为 `index.html`，不是就改过来。这个文件不要提交到 Git。
>
> **6. 发布上线**
> 加载发布技能，把当前目录发布为静态站点：`action=deploy`，`language=static`，`entryHtml=index.html`，`domainPrefix` 用第 1 步的前缀，`appId` 用第 1 步的 `applicationId`，`userAskedToPublish=true`。
>
> **7. 验证**
> 用浏览器打开线上地址：页面顶部状态应显示「云服务已连接 · N 个可用模型」，模型下拉列表非空。点「示例图体验」再点「开始检测」，确认能返回判定结果；再切到「检测历史」确认记录写入成功。
>
> **8. 交付**
> 把公网访问链接返回给我，并提醒我：需要在页面「设置」里填自己的 PushPlus token 才能收到告警。

---

## 📱 部署后怎么用

1. 打开页面 → 「设置」→ 粘贴你的 PushPlus token → 点「发送测试推送」确认收到。
2. **单张检测**：「图片检测」里上传图片，或点「示例图体验」。
3. **持续监控（手动）**：到「接入指南」点你的打印机品牌卡片填入快照地址模板，改成实际 IP，再到「监控轮询」点「测试取流」，成功后点「启动监控」。非打印期间也能随时手动启动。
4. **自动守护（打印联动）**：先在「云账号」登录拓竹 / 闪铸并确认 Bridge 已连上，再到「监控轮询」顶部的「自动守护」卡片——选择跟随设备、开启「启用自动守护」。此后一旦打印机进入「打印中」便自动启动画面检测、打印结束自动停止；勾选「检测到失败时自动暂停打印」后，判定为炒面/失败会自动下发暂停（每台每次打印仅暂停一次，避免反复暂停）。轮询间隔默认 30 秒起、可设为 5 分钟，可按需调整。设置保存在浏览器本地，下次登录自动恢复。

> 纯 RTSP 流浏览器无法直接解码。需要摄像头 / NVR 提供 HTTP 快照接口（如 `/?action=snapshot`、`/snapshot.jpg`），或先用 ffmpeg / go2rtc 转成 HTTP 快照。摄像头地址必须允许跨域（CORS），否则取流会失败。

---

## 🔗 云账号直连（闪铸 / 拓竹）

不想手动找摄像头快照地址？用页面里的「**云账号**」标签直接登录厂家云账号：

- **闪铸 Flash Studio**：登录后自动拿设备列表、MQTT 实时状态、自动开摄像头流取帧
- **拓竹 Bambu Handy**：登录后拿设备列表与状态；实时画面由本机官方客户端提供，外网可用，无需打印机与 Bridge 同网段
- 登录后点「设为 AI 监控源」，画面就接到原来的监控轮询，异常照旧走 PushPlus 推送

浏览器放不了 RTSP、也连不了 MQTT，所以需要一个跑在本机的小中转：

```bash
pip install -r bridge/requirements.txt   # requests + paho-mqtt
python3 bridge/server.py --port 8765     # 需要系统里有 ffmpeg
# 打开 http://127.0.0.1:8765/  → 「云账号」标签登录
```

设备列表、实时状态、控制指令均通过厂家官方客户端使用的云接口完成；画面通过本机已登录的官方客户端画面通道获取。协议细节、接口表与已知边界见 [`docs/云账号对接说明.md`](docs/云账号对接说明.md)。

## 📁 项目结构

```
.
├── index.html          # 单页应用全部逻辑（UI + 模型调用 + 轮询 + 推送 + 历史 + 云账号）
├── bridge/
│   ├── server.py       # 云账号中转服务（HTTP + 会话 + 快照/MJPEG）
│   ├── ff_cloud.py     # 闪铸 Flash Studio 云客户端（登录 / MQTT / 打印）
│   ├── bambu_cloud.py  # 拓竹官方云客户端（登录 / MQTT / 状态）
│   ├── screencap.py    # 官方客户端画面通道（Windows）
│   ├── camera.py       # ffmpeg 抽帧（HLS / RTSP → JPEG / MJPEG）
│   ├── requirements.txt
│   ├── Dockerfile      # 容器镜像（多架构，内置 ffmpeg）
│   ├── docker-compose.yml
│   └── DOCKER.md       # 🐳 Docker / Linux / 飞牛 NAS 部署文档
├── docs/
│   └── 云账号对接说明.md
├── README.md           # 本文件
└── .gitignore          # 排除 .genie 与 .workbuddy 等本地文件
```

技术栈：原生 HTML / CSS / JavaScript 单文件，无需构建。依赖 WorkBuddy Cloud SDK（浏览器 CDN）提供多模态大模型与云数据库，PushPlus 提供通知。

## 🔒 隐私说明

- PushPlus token 只存在浏览器 localStorage，不写进代码、不上传服务器。
- 图片在浏览器内压缩后直接送模型做视觉判断，源图不落盘、不进数据库。
- 数据库只保存时间、设备标识、品牌、风险分等元数据。
- `publishableKey` 是无写权限的公开配置，不含私密密钥。模型调用为匿名访问，会消耗**应用所有者**的额度，请勿把链接大范围公开传播。
- 仓库内所有云服务地址、密钥、设备序列号、账号均为占位符，部署时请填入你自己的配置。

## 🖥️ Windows 一键版（推荐）：云 + 本机常驻 Bridge

打包好的 exe 双击即用，解决「云页面连不上本机 Bridge」的问题：

1. 双击 `炒面守望者Bridge.exe` → 自动启动 Bridge + 建立公网连接（出站连接，无需公网 IP / 改路由器）
2. exe 自动打开云页面并带 `?reg=<公网地址>`，页面用 SDK 把地址写入云数据库注册表
3. 之后**任何设备**打开云链接，页面自动从注册表读出地址并连回本机 Bridge——手机 4G / 公司 / 外地都能用

前提：跑 exe 的电脑需登录官方客户端并保持可用；黑窗口保持打开即可。

## 🐳 容器版：Docker / Linux / 飞牛 NAS（7×24 常开）

不想开着 Windows 电脑？把 Bridge 跑在 NAS 或服务器上，7×24 无人值守：

```bash
cd bridge
mkdir -p data
docker compose up -d --build
# 浏览器打开 http://<机器IP>:8765/ → 「云账号」登录闪铸
```

镜像内置 ffmpeg、支持 amd64/arm64，登录态持久化在 `bridge/data/`。飞牛 NAS 可直接用「Docker → Compose → 新增项目」导入。完整步骤见 **[bridge/DOCKER.md](bridge/DOCKER.md)**。

> 注：容器版走云账号路线，无需打印机开局域网模式；画面取流依赖厂商云/官方客户端画面通道。若你只要局域网直连（8899 协议）的轻量方案，可参考 git 历史里的 `backup-local-bridge` 分支。

## ⚠️ 适用场景

本项目面向**页面保持打开**的图片检测与轮询监控。「自动守护」在页面打开时可做到打印联动与检测后自动暂停；但它依赖浏览器标签页常开、AI 检测在云端进行（画面会经大模型，消耗应用所有者额度）。若需要 7×24 完全无人值守、画面不出内网、不依赖云端额度，更适合自托管的 PrintGuard / Obico 方案（本地 Docker + YOLO 系模型）。

## 📄 依赖与许可

- **WorkBuddy Cloud SDK**（`@tencent-ai/workbuddy-cloud-sdk`，MIT License）：通过 CDN 运行时引入，本仓库不包含其源码，版权归原作者所有。
- **PushPlus**：仅调用其公开 HTTP API，未复用任何代码。
- 本项目自身代码为原创，采用 [MIT License](LICENSE)。文中提及的其他开源方案仅作选型建议，未复用其代码。
