# 🍜 炒面守望者 · Spaghetti Guard

3D 打印失败（炒面 / 层移 / 团料 / 打印件脱落）AI 检测云服务。

上传一张打印机舱内照片，或填入摄像头快照 URL 让服务定时抓帧，多模态大模型会判断打印是否失败；判定异常时自动通过 [PushPlus](https://www.pushplus.plus/) 推送到微信 / 钉钉 / 飞书等渠道。

## 🖼️ 界面预览

**图片检测** — 上传画面即时判定风险等级、置信度与失败类型：

![图片检测界面](docs/screenshot-detect.png)

**监控轮询** — 填入摄像头快照 URL 定时抓帧，连续异常才告警：

![监控轮询界面](docs/screenshot-monitor.png)

**接入指南** — 内置主流品牌取流模板与视频流接入说明：

![接入指南界面](docs/screenshot-guide.png)

## 🧠 关于检测模型

本项目默认走「**云端多模态大模型**」路线——模型在云端通过 API 调用，不随仓库分发。如果你想要**本地推理、画面不出内网**，仓库的 [`models/`](models/README.md) 目录收录了可用的开源检测模型（PrintGuard、Obico 等），并说明了各自的许可证与使用场景。

> 厂商（拓竹/闪铸/创想/纵维立方）的官方 AI 检测均为闭源 onboard 模型，不提供权重，因此不存在"品牌特化模型"可开源。

## ✨ 功能

| 模块 | 能力 |
|---|---|
| 🔍 图片检测 | 上传 / 拖拽图片，自动压缩后送检，返回风险等级、置信度、失败类型、中文说明；内置「示例图体验」一键试用 |
| 📹 监控轮询 | 填入摄像头快照 URL 定时抓帧；支持连续 N 帧确认、置信度阈值，抑制误报 |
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
3. **持续监控**：到「接入指南」点你的打印机品牌卡片填入快照地址模板，改成实际 IP，再到「监控轮询」点「测试取流」，成功后点「启动监控」。

> 纯 RTSP 流浏览器无法直接解码。需要摄像头 / NVR 提供 HTTP 快照接口（如 `/?action=snapshot`、`/snapshot.jpg`），或先用 ffmpeg / go2rtc 转成 HTTP 快照。摄像头地址必须允许跨域（CORS），否则取流会失败。

---

## 📁 项目结构

```
.
├── index.html    # 单页应用全部逻辑（UI + 模型调用 + 轮询 + 推送 + 历史）
├── README.md     # 本文件
└── .gitignore    # 排除 .genie 与 .workbuddy 等本地文件
```

技术栈：原生 HTML / CSS / JavaScript 单文件，无需构建。依赖 WorkBuddy Cloud SDK（浏览器 CDN）提供多模态大模型与云数据库，PushPlus 提供通知。

## 🔒 隐私说明

- PushPlus token 只存在浏览器 localStorage，不写进代码、不上传服务器。
- 图片在浏览器内压缩后直接送模型做视觉判断，源图不落盘、不进数据库。
- 数据库只保存时间、设备标识、品牌、风险分等元数据。
- `publishableKey` 是无写权限的公开配置，不含私密密钥。模型调用为匿名访问，会消耗**应用所有者**的额度，请勿把链接大范围公开传播。

## ⚠️ 适用场景

本项目面向**页面保持打开**的图片检测与轮询监控。若需要 7×24 无人值守、画面不出内网、检测后自动暂停打印，更适合自托管的 PrintGuard / Obico 方案（本地 Docker + YOLO 系模型）。

## 📄 依赖与许可

- **WorkBuddy Cloud SDK**（`@tencent-ai/workbuddy-cloud-sdk`，MIT License）：通过 CDN 运行时引入，本仓库不包含其源码，版权归原作者所有。
- **PushPlus**：仅调用其公开 HTTP API，未复用任何代码。
- 仓库主体代码（`index.html` 等）为原创，采用 [MIT License](LICENSE)。
- **⚠️ `models/` 目录例外**：其中的开源模型是**独立子模块，不受 MIT 覆盖**：
  - [`models/printguard-legacy/`](models/printguard-legacy/README.md) 打包了 PrintGuard Legacy 权重，采用 **GPL-2.0-only**，版权归 **Oliver Bravery**，已保留完整许可证与署名。
  - PrintGuard Standard/Light 与 Obico 为 AGPL 模型，仅提供获取指引、**未打包**，以规避云服务的 AGPL 网络服务条款。
  - 详见 [`models/README.md`](models/README.md) 的许可对照表。

