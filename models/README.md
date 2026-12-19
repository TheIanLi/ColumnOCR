# 离线模型说明

本目录用于存放列摘（ColumnOCR）本地离线识别所需的公开 ONNX 模型权重。本仓库仅以源码形式开源，模型文件**不包含在 Git 仓库中**，需单独下载。

## 下载与校验

运行以下命令可自动下载全部 4 个模型到本目录，并在写入前校验 SHA-256（不会覆盖已存在的文件；若本地已有同名文件则仅做 SHA-256 校验）：

```bash
python scripts/fetch_models.py
```

如仅需下载部分模型，可传入文件名；如需更改保存目录，可使用 `--output-dir`：

```bash
python scripts/fetch_models.py PP-OCRv6_det_small.onnx PP-OCRv6_rec_small.onnx
python scripts/fetch_models.py --help
```

仅运行下载脚本时需要联网访问 ModelScope；模型就位后，主程序识别全程严格离线，不会隐式联网下载缺失模型。

## 模型清单

| 文件名 | 用途 | 上游来源 | 许可 |
| --- | --- | --- | --- |
| `PP-OCRv6_det_small.onnx` | 文字检测（离线 OCR 必需） | RapidOCR / PaddleOCR PP-OCRv6 | Apache-2.0 |
| `PP-OCRv6_rec_small.onnx` | 文字识别（离线 OCR 必需） | RapidOCR / PaddleOCR PP-OCRv6 | Apache-2.0 |
| `layout_table.onnx` | 表格版面检测（无框线或复杂表格按需加载） | RapidLayout / PaddleDetection | Apache-2.0 |
| `slanet-plus.onnx` | 表格结构识别（无框线或复杂表格按需加载） | RapidTable / PaddleOCR SLANet-plus | Apache-2.0 |

## SHA-256 校验值

以下校验值与 [scripts/fetch_models.py](../scripts/fetch_models.py) 保持一致：

| 文件名 | SHA-256 |
| --- | --- |
| `PP-OCRv6_det_small.onnx` | `090f04abcd9d9a7498bc4ebf677e4cb9bdce1fe4197ddb7e529f1ef44e1ff94f` |
| `PP-OCRv6_rec_small.onnx` | `6f327246b50388f3c176ae304bd95767ea6dc0c9ae92153ef8cbe210b3c14884` |
| `layout_table.onnx` | `5b07ba6df1d1889bed2877c9d7501235c6fb6e2212aca8f2f56f4b1b8d0e37b5` |
| `slanet-plus.onnx` | `d57a942af6a2f57d6a4a0372573c696a2379bf5857c45e2ac69993f3b334514b` |

## 许可说明

- 以上文件均为公开预训练推理权重，不包含任何真实用户图片或表格记录。
- 列摘（ColumnOCR）自身源码采用 `GPL-3.0-only`（见 [LICENSE](../LICENSE)）；这些第三方模型权重**保留其各自上游许可**（如 Apache-2.0），不受本项目 `GPL-3.0-only` 覆盖。使用或再分发前请查阅对应上游仓库的模型说明与许可条款。
