# 列摘 ColumnOCR

一款本地离线表格识别与校对桌面工具。把 PDF、扫描件、图片或剪贴板截图放进窗口，识别为可编辑表格，对照原图修改后即可按列复制、复制选区或整表，或导出为纯文本格式的 Excel（`.xlsx`）。

本仓库**仅以源码形式开源**，不提供安装包或预打包发行版；需在本地安装 Python 依赖并单独下载离线模型后运行。

## 为什么做列摘

之前遇到需要整理扫描表格的情况时，我曾请 Gemini 直接识别，等了很久才出结果，里面依然有很多错字，最后还是得逐一核对，非常浪费时间。

于是决定自己做一个更顺手的桌面工具：**本地离线自动识别整表，保留原图对照，直接修改单元格，然后按列复制或导出。**

需要说明的是，列摘并非在所有场景下都胜过通用 AI 或大模型；在复杂排版、严重模糊、手写或非常规表头上，本地 OCR 同样可能认错。它的定位是在需要离线处理、边对照原图边改错、快速摘取指定列或导出纯文本表格时减少来回折腾。

## 本地离线与数据边界

- **严格离线识别**：打开文件、OCR 文字识别、表格结构分析、编辑、复制和导出全部在本机完成，无需登录，也不需要 API Key。
- **不隐式联网**：主程序不会自动下载缺失模型；仅在你主动运行 [scripts/fetch_models.py](scripts/fetch_models.py) 下载公开模型权重时需要访问 ModelScope。
- **仅含源码与虚构测试**：仓库不包含任何真实业务数据、截图、日志或模型文件。

## 主要功能与实现架构

- **多种输入方式**：支持拖入图片或 PDF、点击「打开文件」、按 `Ctrl+V` 粘贴截图，或在命令行直接传入文件路径启动。
- **原生电子 PDF**：通过 `pdfplumber` 直接提取可见文字与合并单元格。
- **有框线表格**：通过 OpenCV 网格线分析还原行列，处理空白单元格与常见边框缺损。
- **无框线或复杂表格**：按需懒加载 `RapidLayout` 与 `RapidTable`（`SLANet-plus`），并与坐标聚类结果做交叉校验；两条路径不一致时优先提示，不做静默改写。
- **文字识别**：基于 `RapidOCR` + CPU 版 `ONNX Runtime`，使用 `PP-OCRv6 Small` 检测与识别模型。
- **界面与安全护栏**：基于 `PySide6`（`PySide6_Essentials`）；低置信度单元格浅黄提示，支持直接编辑；检测到严重结构异常时会限制整表复制与导出，可改用「手动框选」局部重新识别；导出使用 `openpyxl` 按纯文本写入并避免覆盖已有文件。

## 环境准备与运行

推荐使用 **Python 3.12** 与独立虚拟环境。

### 1. 创建并激活虚拟环境

Windows（PowerShell）：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

Linux：

```bash
python3.12 -m venv .venv
source .venv/bin/activate
```

### 2. 安装 Python 依赖

先安装 [requirements.txt](requirements.txt) 中的核心依赖（默认使用 CPU 版 `onnxruntime`）：

```bash
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

再按 [requirements.txt](requirements.txt) 中的说明，使用 `--no-deps` 单独安装无框线/复杂表格所需的两个结构组件（避免覆盖前面已锁定的核心依赖版本）：

```bash
python -m pip install --no-deps rapid-layout==1.2.1 rapid-table==3.0.2
```

主要第三方依赖包括：`rapidocr`、`PySide6_Essentials`、`onnxruntime`、`opencv-python-headless`、`numpy`、`pillow`、`openpyxl`、`pdfplumber`、`pdfminer.six`、`pypdf`、`pypdfium2`、`PyYAML`、`requests`、`tqdm`、`colorlog`、`omegaconf`、`shapely`、`pyclipper`、`psutil`，以及单独安装的 `rapid-layout` 和 `rapid-table`。

### 3. 单独下载离线模型

模型文件未提交到 Git，请先运行下载脚本将公开 ONNX 模型下载到 `models/` 并完成 SHA-256 校验：

```bash
python scripts/fetch_models.py
```

脚本会依次下载并校验以下 4 个模型（已存在且校验通过的文件会直接复用，绝不覆盖已有文件）：

- `PP-OCRv6_det_small.onnx`（文字检测，离线 OCR 必需）
- `PP-OCRv6_rec_small.onnx`（文字识别，离线 OCR 必需）
- `layout_table.onnx`（表格区域版面检测，无框线或复杂表格按需使用）
- `slanet-plus.onnx`（表格结构识别，无框线或复杂表格按需使用）

也可以按需只下载指定模型，或通过 `--output-dir` 指定保存目录，详见 `python scripts/fetch_models.py --help` 与 [models/README.md](models/README.md)。模型准备完成后，主程序即可在完全断网环境下离线运行。

### 4. 启动程序

```bash
python run_gui.py
```

也可以在启动时直接指定一个待打开的图片或 PDF 文件：

```bash
python run_gui.py path/to/table.pdf
```

## 运行离线测试

仓库自带的单元测试全部基于虚构数据，完全离线运行，不依赖已下载的模型文件：

```bash
python -m unittest discover -s tests -v
```

测试覆盖无框线交叉验证反例、防覆盖独占写入、原生 PDF 合并单元格提取、严重结构异常输出拦截、未保存修改确认以及取消/关闭线程安全等逻辑。

## 使用注意与已知边界

- 低置信度浅黄提示仅用于辅助定位，取消提示或自动识别完成均不代表结果绝对准确，关键字段请结合原图人工核对。
- 严重水印、强透视变形、折痕、低清晰度图片、手写体或非常规复杂无框线表格可能识别不佳，可尝试「手动框选」缩小范围后重新识别。
- 不同电子表格软件对剪贴板纯文本的粘贴解析存在差异，复制粘贴后建议在目标软件中检查一次。

## 许可协议与第三方说明

- 本项目源码采用 **GNU General Public License v3.0 only（`GPL-3.0-only`）** 许可，全文见 [LICENSE](LICENSE)。分发或修改本项目源码时请遵守 GPL-3.0 的相应条款。
- 本项目所依赖的第三方 Python 库以及单独下载的预训练 ONNX 模型权重，均由各自上游项目提供并**保留其各自的许可协议**，不因本项目采用 `GPL-3.0-only` 而改变其原有许可。模型来源与许可概览见 [models/README.md](models/README.md)；使用或再分发时请自行核对并遵守各上游项目的许可条款。
