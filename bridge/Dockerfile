# 炒面守望者 Bridge — 云账号桥接服务（多架构 linux/amd64 + linux/arm64）
# 基于仓库最新版 server.py，仅容器化封装，不改业务逻辑。
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai

WORKDIR /app

# 系统依赖：ffmpeg（抽帧）、cloudflared 下载器、证书
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        ca-certificates \
        curl \
    && rm -rf /var/lib/apt/lists/*

# Python 依赖
COPY bridge/requirements.txt /app/bridge/requirements.txt
RUN pip install --no-cache-dir -r /app/bridge/requirements.txt

# Bridge 全部模块 + 网页资源
COPY bridge/*.py /app/bridge/
COPY index.html /app/index.html
COPY docs /app/docs

# 运行时数据（登录态 devices.json 等）
RUN mkdir -p /app/data

# 容器内不自动拉起外部 Nexus 检测服务（那是有桌面客户端时才装的本机服务）
# 容器内检测走云端大模型 / Ollama，见 README
ENV SPG_NO_NEXUS=1

EXPOSE 8765

WORKDIR /app
ENTRYPOINT ["python", "/app/bridge/server.py"]
CMD ["--host", "0.0.0.0", "--port", "8765", "--no-browser", "--no-tunnel"]
