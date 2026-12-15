# PrintGuard Legacy 检测模型（本地推理）

这是一个**独立的开源模型子模块**，与仓库主体的 MIT 许可代码物理隔离、许可独立。

> ⚠️ 本目录内文件的许可证是 **GPL-2.0-only**，**不是**仓库根目录的 MIT License。使用本目录即表示你接受 GPL-2.0 条款。

## 来源与署名

| 项目 | 内容 |
|---|---|
| 上游项目 | [PrintGuard](https://github.com/oliverbravery/PrintGuard) |
| 作者 | **Oliver Bravery** |
| 模型来源 | [oliverbravery/Edge-FDM-Fault-Detection](https://github.com/oliverbravery/Edge-FDM-Fault-Detection) |
| 许可证 | **GPL-2.0-only**（见 [LICENSE-GPL-2.0.txt](LICENSE-GPL-2.0.txt)） |
| 版权声明 | Copyright (C) 2026 Oliver Bravery |

本目录的 `model.onnx`、`model.tflite`（未打包，可按需获取）、`prototypes.json`、`metadata.json` 均来自上游 `models/legacy/` 目录，**原样保留，未做修改**。按照 GPL-2.0 要求，此处保留完整许可证文本与作者署名。

## 为什么选 Legacy 而不是 Standard/Light

PrintGuard 的三个模型中，只有 Legacy 是纯 **GPL-2.0-only**；Standard 和 Light 权重是 **AGPL-3.0-only OR 商业许可**，其上游许可证明确规定：对外提供托管/远程网络服务必须完整遵守 AGPL-3.0 第 13 条或购买商业许可。

由于本仓库主体是一个**对外的云服务**，为避免触发 AGPL 的网络服务条款，这里只打包 GPL-2.0 的 Legacy 权重。Standard/Light 仅在下表给出获取指引，不随仓库分发：

| 模型 | 许可 | 是否打包 | 获取方式 |
|---|---|---|---|
| **Legacy**（本目录） | GPL-2.0-only | ✅ 打包 | 已在仓库内 |
| Standard | AGPL-3.0-only / 商业 | ❌ 不打包 | [上游 models/standard](https://github.com/oliverbravery/PrintGuard/tree/main/models/standard)，自托管/AGPL 项目可用，商业用途需许可 |
| Light | AGPL-3.0-only / 商业 | ❌ 不打包 | [上游 models/light](https://github.com/oliverbravery/PrintGuard/tree/main/models/light)，同上 |

> 若要将 Standard/Light 用于闭源服务，需联系 Oliver Bravery（`dev@oliverbravery.uk`）取得商业许可。

## 模型信息

- **架构**：ShuffleNetV2-x1.0 原型网络（prototypical network）编码器
- **输出**：embedding 向量，需配合 `prototypes.json` 做原型距离比对得出失败概率
- **输入**：`[1, 3, 224, 224]` float32，NCHW，灰度
- **预处理**：短边缩放到 256px → 中心裁剪 224×224 → 灰度 RGB→灰 → ImageNet mean/std 归一化
- **文件**：`model.onnx`（4.8 MB）、`prototypes.json`（原型库）、`metadata.json`（配置）

## 推理依赖

```bash
pip install onnxruntime numpy pillow
```

具体的预处理与原型比对逻辑请参考上游 PrintGuard 源码（GPL-2.0），本目录不复制其实现代码，以避免代码层面的重复分发。

## 许可边界说明

- 本目录文件为 GPL-2.0-only，与仓库根目录 MIT License **互不覆盖**。
- 若你分发包含本目录的整个仓库，需同时满足 MIT（主体代码）与 GPL-2.0（本目录）两套条款——这是**聚合分发（mere aggregation）**，两份许可各自适用于各自文件。
- 本目录不提供任何商业许可；商业使用请联系上游作者。
