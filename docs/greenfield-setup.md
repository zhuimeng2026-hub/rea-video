# 纯绿色环境搭建清单

在**没有外网**的机器上把 rea-video 跑起来，需要三样东西：Python 依赖、ffmpeg、模型文件。
模型是唯一"体积大 + 要分发"的部分，其余走 pip / 包管理器即可。

本文档的每一条都在 Windows + Python 3.13 + **DNS 全阻断**的环境里实测过：全新 venv、
全新模型目录、断网运行完整 `decompose`，122 秒跑通，**全程零下载**，产物与联网环境逐字一致。

---

## 1. 模型文件：要放在自定义分发点上的就是这 8 个

模型全部是纯 ONNX 图（或一张词表），CPU 推理，**与操作系统、CPU 型号无关**。
换机器要换的是 `onnxruntime` / `sherpa-onnx` 的 pip 轮子，不是这些文件。

| 文件（相对模型目录） | 大小 | 用途 | 代码是否每次校验 SHA-256 |
|---|---|---|---|
| `UVR-MDX-NET-Inst_HQ_3.onnx` | 66.8 MB | 人声 / 配乐分离 | 是 |
| `bandit-v2-multi.onnx` | 149.2 MB | 音效分离 | 是 |
| `face_detection_yunet_2023mar.onnx` | 0.2 MB | 人脸检测 | 是 |
| `silero_vad.onnx` | 0.6 MB | VAD（切语音片段） | 是 |
| `3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx` | 28.3 MB | 说话人音色向量 | 是 |
| `sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17/model.int8.onnx` | 239.2 MB | SenseVoice 识别 | 按整包校验 |
| `sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17/tokens.txt` | 0.3 MB | 识别词表 | 按整包校验 |
| `sherpa-onnx-pyannote-segmentation-3-0/model.onnx` | 6.0 MB | 说话人分段 | 按整包校验 |

**合计 491 MB。**

打包命令（脚本在 `scripts/make_model_bundle.py`）：

```bash
python scripts/make_model_bundle.py --out dist/models-bundle --zip
```

产出 `dist/models-bundle/`（目录）和 `dist/models-bundle.zip`（整包）。
zip 用 `ZIP_STORED`，**不重新压缩** —— ONNX 本身压缩率接近 0（491 MB → 491 MB），
压缩只是为了少一次请求，不是省流量。

### 分发时的硬约束

1. **按字节拷贝，不能重新压缩或转换。** 上面 5 个标"是"的文件每次运行都校验 SHA-256；
   SenseVoice 和 pyannote 是按 `.tar.bz2` **整包**校验的，重打包必然失败。
   （zip / tar 只是传输容器，解压出来的文件字节不变，所以没问题。）
2. **目录结构要保持。** 程序按固定路径找文件，`sherpa-onnx-*` 那两个是**子目录**，
   压平了会找不到。
3. 文件名不能改。

### 用户侧怎么用

```bash
unzip models-bundle.zip -d ~/.cache/rea-video/models      # macOS / Linux
```

```powershell
Expand-Archive .\models-bundle.zip -DestinationPath "$env:USERPROFILE\.cache\rea-video\models" -Force
```

或者解到别处，用环境变量指过去：

```bash
export REA_VIDEO_MODELS=/opt/rea-video-models
```

程序发现文件齐全就**不再联网**。自查：

```bash
python scripts/make_model_bundle.py --verify ~/.cache/rea-video/models
```

### 不在分发清单里的东西

- **OCR 中文模型不需要分发**：`rapidocr` / `rapidocr-onnxruntime` 的 pip 包自带
  （`ch_ppocr_mobile_v2.0_cls_mobile.onnx` + `PP-OCRv6_det_small.onnx` +
  `PP-OCRv6_rec_small.onnx`，共 31 MB），装包即有。
- **OCR 英 / 日 / 韩识别模型才要额外下**（`--ocr-lang en|ja|ko`），各 13–24 MB，
  源码在 `rea_video/overlay.py` 的 `_REC_MODELS`。中文场景用不到。
- **孟加拉语 zipformer 不在清单里**（`--asr-lang bn` 才需要，90 MB）。
- **Depth-Anything-V2 不在清单里**：只在 `rea-video drive`（舞蹈镜头）里用，
  且没装 `huggingface_hub` / `transformers` 时会退回到纯本地空间启发式，不影响主链路。

---

## 2. Python 依赖：pip 一条命令

```bash
pip install "rea-video[ocr,asr]"
```

实测这条命令装出来的**运行时**依赖是这些（304 MB，含 pip 自身）：

```
onnxruntime==1.32.0          # 人声/配乐/音效分离
sherpa-onnx==2.0.3           # SenseVoice + 说话人
sherpa-onnx-core==2.0.3
opencv-python-headless        # 画面处理
numpy  pillow  PyYAML
rapidocr (py>=3.13) / rapidocr-onnxruntime (py<=3.12)   # OCR
```

不带 `[ocr]` 也能跑，只是没有字幕 / 花字识别（日志里一句 `OCR disabled`）。

**注意**：Python ≤ 3.12 走 `rapidocr-onnxruntime`，它会顺带装 `opencv-python`（带 GUI 那套），
和 `opencv-python-headless` 抢同一个 `cv2` 目录。`scripts/install_skill.sh` 装完会删掉前者、
重装 headless；手工装的话要自己处理。

---

## 3. ffmpeg：硬依赖，不是模型

`ffmpeg` 和 `ffprobe` 都要在 PATH 上，缺了直接抛 `MediaError: ffmpeg not found on PATH`。

```bash
# macOS
brew install ffmpeg
# Ubuntu / Debian
sudo apt install ffmpeg
# Windows
winget install Gyan.FFmpeg
```

绿色环境要离线装的话，把对应平台的静态包一起放进分发点更省事（Windows 版约 80 MB，
Linux 静态包约 30 MB）。

---

## 4. 一条龙脚本

```bash
# 1) 依赖
pip install "rea-video[ocr,asr]"
# 2) ffmpeg（见上）
# 3) 模型：解到模型目录
unzip models-bundle.zip -d ~/.cache/rea-video/models
# 4) 自查
python scripts/make_model_bundle.py --verify ~/.cache/rea-video/models
rea-video --help
rea-video capabilities      # 看 asr/ocr 是否 true
rea-video decompose 视频.mp4 -o 输出目录
```

---

## 5. 已知会在运行时尝试联网的地方

绿色环境实测中**没有触发**下面任何一条，但值得知道：

| 位置 | 行为 |
|---|---|
| `rea_video/drive.py` | `drive` 子命令会用 `huggingface_hub` 现下 Depth-Anything-V2；没装就降级，不报错 |
| `rea_video/vlm.py` / `gemini.py` | VLM 调用要外网；不配 `GEMINI_API_KEY` / `REA_VLM_*` 就不启用 |
| `rea_video/overlay.py` | `--ocr-lang en|ja|ko` 会现下识别模型 |
| `rea_video/speech.py` | `--asr-lang bn` 会现下孟加拉语 zipformer |

这四条都有"没有就降级"的兜底，不会让整条流程挂掉。
