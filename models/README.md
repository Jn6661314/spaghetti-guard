# 本地开源检测模型

本目录收录可用于**本地推理**的开源炒面/打印失败检测模型，作为仓库主体（云端多模态大模型方案）的补充路线。

⚠️ **重要**：本目录下的模型子模块各有独立许可证，**不受仓库根目录 MIT License 覆盖**。由于主体是云服务，这里只打包对网络服务友好的许可证模型；AGPL 模型仅提供获取指引，不随仓库分发。

## 为什么有这个目录

主体 `index.html` 走的是「摄像头画面 + 云端多模态大模型」路线，模型在云端、仓库里没有权重。如果你想要**画面不出内网、7×24 无人值守、本地推理**，可以用这里的开源模型。

## 可用模型

### 1. PrintGuard Legacy（已打包）

- **许可**：GPL-2.0-only
- 详见 [printguard-legacy/README.md](printguard-legacy/README.md)
- 特点：ShuffleNetV2 原型网络，4.8 MB，CPU 上单帧约 5 ms，直接输出失败概率
- 上游：[oliverbravery/PrintGuard](https://github.com/oliverbravery/PrintGuard)

### 2. PrintGuard Standard / Light（仅指引，未打包）

- **许可**：AGPL-3.0-only OR 商业许可
- **未打包原因**：上游许可证规定，对外托管的网络服务使用这些权重必须完整遵守 AGPL-3.0 第 13 条（开源整个服务端）或购买商业许可。为避免本云服务踩线，不随仓库分发。
- 自托管（画面不出内网、仅自己用）可在 GPL-2.0 下捆绑运行；获取地址：
  - [models/standard](https://github.com/oliverbravery/PrintGuard/tree/main/models/standard)
  - [models/light](https://github.com/oliverbravery/PrintGuard/tree/main/models/light)
- 许可原文：[models/LICENSE.md](https://github.com/oliverbravery/PrintGuard/blob/main/models/LICENSE.md)
- 架构：Standard 是 ConvNeXt-Atto（12.9 MB），Light 是 MobileNetV4-Conv-Small（9.5 MB），直接输出校准后的失败概率

### 3. Obico / The Spaghetti Detective（仅指引，未打包）

- **许可**：AGPL-3.0
- **未打包原因**：同样是 AGPL，网络服务条款限制；且权重约 193 MB，不适合放进 Git 仓库。
- 架构：YOLOv2 风格单类目标检测器，416×416 输入，输出失败检测框 + 置信度
- 上游：[TheSpaghettiDetective/obico-server](https://github.com/TheSpaghettiDetective/obico-server)（`ml_api/` 目录）
- 快速体验（Docker，CPU）：
  ```bash
  docker run -d --name obico-ml-api -p 3333:3333 \
    ghcr.io/thespaghettidetective/obico-ml-api-cpu:release
  curl -G http://localhost:3333/p/ \
    --data-urlencode "img=http://192.168.1.50/webcam/?action=snapshot"
  ```

## 许可对照表

| 模型 | 代码许可 | 权重许可 | 打包 | 用于云服务 |
|---|---|---|---|---|
| PrintGuard Legacy | GPL-2.0-only | GPL-2.0-only | ✅ | ✅ 允许 |
| PrintGuard Standard/Light | GPL-2.0-only | AGPL-3.0-only / 商业 | ❌ | ⚠️ 需 AGPL 合规或商业许可 |
| Obico | AGPL-3.0 | AGPL-3.0 | ❌ | ⚠️ 需 AGPL 合规或商业许可 |

> 版权判断依据来自各上游仓库的 LICENSE 文件与 README，截至 2026-12。商业集成请以各项目上游最新条款为准，必要时咨询法律顾问。
