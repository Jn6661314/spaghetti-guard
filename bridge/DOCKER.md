# 🐳 Bridge 容器化部署（Docker / Linux / 飞牛 NAS）

把云账号桥接服务（`server.py`）跑在容器里，实现 **7×24 无人值守**：打印中自动 AI 轮巡、失败自动告警与暂停，网页关掉也照常运行。

> 这是仓库里"集成版 Bridge"的容器封装，**不改变业务逻辑**。桥接器负责登录厂商云、取流、抽帧、自动守护；AI 检测走云端大模型。相比局域网 8899 方案，云账号路线**无需在打印机开启局域网模式**。

> ⚠️ **平台差异（重要）**：`screencap.py`（Windows 官方客户端画面通道）在 Linux 容器里无法加载，会自动跳过。容器版的画面取流依赖 `camera.py` 从厂商云提供的 **HLS / RTSP 流**经 ffmpeg 抽帧——请确认你的闪铸账号能拿到云端视频流地址。若画面取流失败，Windows 一键版 exe（走官方客户端画面通道）仍是更稳的选择。

## 架构

```
网页端 ──HTTP──▶ Bridge 容器 ──▶ 闪铸 voxelshare 云 API
                    │                    └─ MQTT 订阅打印状态
                    ├─ ffmpeg 抽帧（HLS/RTSP → JPEG）
                    ├─ AutoGuard 自动守护（打印中才检测）
                    └─ 云端大模型判定 → PushPlus 告警 / 自动暂停
```

## 前置条件

- 一台常开机器：Linux 服务器 / 飞牛 NAS / 装了 Docker 的 PC
- Docker 20+ 与 Docker Compose v2
- 闪铸账号（打印机已绑定在 [voxelshare / 闪铸云](https://www.flashforge.com/)）
- 网页端的 PushPlus token（在网页「设置」里填）

## 🚀 部署

### Docker Compose（通用）

```bash
# 1. 进入 bridge 目录（构建上下文含 index.html 和 docs）
cd spaghetti-guard/bridge

# 2. 创建登录态目录
mkdir -p data

# 3. 构建并启动
docker compose up -d --build

# 4. 查看日志
docker compose logs -f

# 5. 访问 Bridge（宿主机 8765 端口）
#    浏览器打开 http://<机器IP>:8765/
```

启动后，在 Bridge 页面顶部「云账号」标签登录闪铸账号。登录态会持久化到 `bridge/data/`，容器重启不用重新登录。

### 飞牛 NAS（FnOS）

1. 把整个仓库上传到飞牛的一个共享文件夹，例如 `/docker/spaghetti-guard`
2. 飞牛 NAS → **Docker** → **Compose** → **新增项目**
3. 项目名 `spaghetti-bridge`，路径选 `/docker/spaghetti-guard/bridge`
4. 编辑框粘贴 [`docker-compose.yml`](docker-compose.yml) 内容
5. 在 `bridge/` 下先手动建一个 `data` 文件夹（飞牛文件管理器里建即可）
6. 点「确定 / 启动」，等待镜像构建（首次几分钟）
7. 浏览器访问 `http://<飞牛IP>:8765/`，登录闪铸云账号

> 飞牛上如果 `host-gateway` 不被支持，删掉 compose 里的 `extra_hosts` 段即可（不影响云账号路线）。

### 纯 Linux（无 Docker）

```bash
cd spaghetti-guard
sudo apt install -y ffmpeg              # Debian/Ubuntu
pip install -r bridge/requirements.txt
python3 bridge/server.py --host 0.0.0.0 --port 8765 --no-browser --no-tunnel
```

systemd 常驻：

```ini
[Unit]
Description=Spaghetti Guard Bridge
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/path/to/spaghetti-guard
ExecStart=/usr/bin/python3 /path/to/spaghetti-guard/bridge/server.py --host 0.0.0.0 --port 8765 --no-browser --no-tunnel
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

## ⚙️ 配置说明

| 项 | 默认值 | 说明 |
|---|---|---|
| `BRIDGE_PORT` | 8765 | 宿主机映射端口 |
| `SPG_NO_NEXUS` | 1 | 容器里关闭桌面版 Nexus 检测服务 |
| `--no-tunnel` | 开启 | 默认不开公网隧道（安全）；需要网页远程访问时删掉并加 `--cloud-url` |
| `SPG_NEXUS_BASE` / `OLLAMA_HOST` | 空 | 可选：本地检测服务地址，用 `host.docker.internal` 指向宿主机 |

### 公网隧道（可选）

默认容器只监听局域网。若要从外网访问 Bridge，在 `command` 里把 `--no-tunnel` 换成：

```yaml
command: ["--host", "0.0.0.0", "--port", "8765", "--no-browser",
          "--cloud-url", "https://你的云页面地址"]
```

 Bridge 会自动建立公网隧道并向云页面注册。

## 🔒 安全与隐私

- 账号密码只在内存里换 token，**不落盘**；token 存在挂载的 `data/` 卷（权限 600）
- 默认不开公网隧道，Bridge 仅局域网可达
- 画面抽帧在容器内处理，判定结果经 PushPlus 发送；不主动上传原图
- 容器以 root 运行是为了写 `~/.spaghetti-guard`；如需非 root，可自定义 `HOME` 卷映射

## ❓ FAQ

**Q：容器里检测用哪个模型？**
A：默认走云端大模型（网页端已配置）。若你在宿主机跑了 Ollama 或 Nexus，用 `host.docker.internal` 指过去即可走本地模型。

**Q：闪铸必须开局域网模式吗？**
A：不需要。云账号路线直接从 voxelshare 云取状态；画面取流也走云，不依赖打印机 LAN 模式。

**Q：容器内 ffmpeg 抽帧失败？**
A：镜像已内置 ffmpeg。确认打印机在云端在线、账号绑定正确；查看 `docker compose logs` 里的具体错误。

**Q：和桌面版（exe）有什么区别？**
A：功能一致，只是运行环境不同。桌面版适合 Windows 单机双击运行；容器版适合 NAS/服务器常开。
