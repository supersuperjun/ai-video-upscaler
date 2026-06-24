# up2k - 720P to 2K/4K/8K AI Video Upscaler

逐帧提取 → AI 超分辨率重建 → 帧序列合成，基于 Real-ESRGAN-ncnn-vulkan + FFmpeg QSV 硬件加速的全流程自动化工具。

## 效果

| 输入 | 目标 | 倍率 | 模型 |
|------|------|------|------|
| 720P (1280×720) | 2K (2560×1440) | 2x | x2 |
| 720P (1280×720) | 4K (3840×2160) | 3x | x3 |
| 720P (1280×720) | 8K (7680×4320) | 3x→2x 双轮 | x3 → x2 |
| 1080P (1920×1080) | 4K (3840×2160) | 2x | x2 |
| 480P (640×480) | 4K (3840×2160) | 3x→2x 双轮 | x3 → x2 |
| 竖屏 720×1280 | 2K (1440×2560) | 2x | x2 |
| 竖屏 720×1280 | 4K (2160×3840) | 3x | x3 |
| 竖屏 720×1280 | 5K (2880×5120) | 4x | x4 |

> 所有 scale 均为精确整数倍，无近似缩放画质损失。

## 环境要求

- **OS**: Windows 10/11 (64-bit)
- **GPU**: Intel Arc A770 16GB（推荐）/ 任意 Vulkan 1.3 兼容显卡
- **Python**: 3.8+
- **磁盘**: 建议预留单视频 10 倍以上空间（PNG 暂存）

## 安装

### 1. 下载工具

```bash
# FFmpeg 8.1.1 (essentials build, 含 QSV)
# 下载地址: https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip
# 解压到: ./tools/ffmpeg/

# Real-ESRGAN-ncnn-vulkan (含模型)
# 下载地址: https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesrgan-ncnn-vulkan-20220424-windows.zip
# 解压到: ./tools/realesrgan/
```

### 2. 目录结构

```
.
├── up2k.py                    # 主脚本
├── up2k.ps1                   # PowerShell 版本
├── README.md
└── tools/
    ├── ffmpeg/bin/
    │   ├── ffmpeg.exe
    │   └── ffprobe.exe
    └── realesrgan/
        ├── realesrgan-ncnn-vulkan.exe
        ├── vcomp140.dll
        └── models\
            ├── realesr-animevideov3-x2.param/.bin
            ├── realesr-animevideov3-x3.param/.bin
            ├── realesr-animevideov3-x4.param/.bin
            ├── realesrgan-x4plus.param/.bin
            ├── realesrgan-x4plus-anime.param/.bin
            └── realesrgan-x2plus.param/.bin  (可选)
```

## 使用方法

```bash
# 基本用法
python up2k.py myvideo.mp4
python up2k.py C:\videos\batch_folder

# 指定目标分辨率
python up2k.py myvideo.mp4 --target 2K
python up2k.py myvideo.mp4 --target 4K
python up2k.py myvideo.mp4 --target 5K
python up2k.py myvideo.mp4 --target 8K     # 自动多轮串联

# 手动控制
python up2k.py input.mp4 -o output.mp4 --scale 4 --model realesrgan-x4plus -w 6

# 竖屏视频自动适配
python up2k.py portrait.mp4 --target 2K    # 720x1280 -> 1440x2560
```

### 全部参数

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `input` | (必填) | 视频文件或文件夹路径 |
| `-o / --output` | `原文件名_目标.mp4` | 输出路径 |
| `--target` | 2K | 目标分辨率：2K/4K/5K/8K/2160/3840… |
| `--model` | `realesr-animevideov3-x2` | ESRGAN 模型名 |
| `--scale` | 2 | 缩放倍率 (2/3/4) |
| `-w / --workers` | 6 | 并发推理数 |
| `--encoder` | `hevc_qsv` | 视频编码器 |
| `--quality` | 23 | 编码质量 (1-51，越低越好) |
| `--keep-frames` | 关闭 | 保留中间 PNG 帧 |
| `--no-deflicker` | 关闭 | 禁用去闪烁滤镜 |
| `--force-cfr` | 关闭 | 强制恒定帧率拆帧 |

## 技术架构

```
输入 720P/30fps MP4
    │
    ▼
[FFmpeg] 拆帧 (vsync 0, q:v 1)
    │
    ▼
[Real-ESRGAN-ncnn-vulkan] 逐帧并行超分
  └── ProcessPoolExecutor(w=6)
    │
    ▼
[FFmpeg QSV] 合帧 + 原音轨
  └── hevc_qsv, global_quality 23, nv12
  └── 可选 deflicker 滤镜
    │
    ▼
输出 2K/4K/8K MP4
```

### 核心特性

- **整数倍放大**: 自动将目标分辨率分解为最优 2x/3x/4x 组合
- **并行推理**: 多进程并发，A770 16GB 可达 3.5fps 吞吐
- **帧数校验**: VFR 视频自动检测并回退 CFR 重拆
- **断点续传**: 异常中断后跳过已完成步骤
- **音频兼容**: 自动检测音轨，无音轨只合视频流
- **硬件编码**: Intel QSV 硬件加速，CPU 占用 < 10%

## 性能基准 (Intel Arc A770 16GB)

| 项目 | 实测值 |
|------|--------|
| 单帧超分 (2x) | ~0.3s |
| 并行吞吐 (6 workers) | ~3.5 fps |
| 1分钟视频全链路 | ~10-12 min |
| 显存占用 | 2-3 GB |
| QSV 编码速度 | 实时 ~ 2x |

## 注意事项

1. **磁盘空间**: PNG 帧序列占空间大，单分钟 60fps 约需 5-8 GB
2. **帧间闪烁**: 合帧时默认启用 `deflicker` 滤镜缓解，若满意可 `--no-deflicker` 关掉保留细节
3. **8K 输出**: 超过 7680 边长的输出会收到警告，播放需强大硬件
4. **模型选择**: `realesr-animevideov3-x2` 对实拍和动漫都可用；`realesrgan-x4plus` 更适合实拍细节

## License

MIT
