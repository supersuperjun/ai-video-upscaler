#!/usr/bin/env python3
"""
up2k.py - 720P to 2K AI Video Upscaler
Pipeline: FFmpeg拆帧 → Real-ESRGAN并行超分 → FFmpeg QSV合帧+音轨
"""

import argparse
import concurrent.futures
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from threading import Lock

# ── Config ─────────────────────────────────────────────────────────
BASE_DIR    = Path(__file__).resolve().parent
TOOLS_DIR   = BASE_DIR / "tools"
FFMPEG      = TOOLS_DIR / "ffmpeg" / "bin" / "ffmpeg.exe"
FFPROBE     = TOOLS_DIR / "ffmpeg" / "bin" / "ffprobe.exe"
REALESRGAN  = TOOLS_DIR / "realesrgan" / "realesrgan-ncnn-vulkan.exe"
MODELS_DIR  = TOOLS_DIR / "realesrgan" / "models"
TEMP_ROOT   = BASE_DIR / "temp_frames"

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".wmv", ".mts", ".m2ts"}

TARGET_W_MAP = {
    "2K": 2560, "1440p": 2560, "1440": 2560,
    "4K": 3840, "2160p": 3840, "2160": 3840, "UHD": 3840,
    "5K": 5120, "2880p": 5120, "2880": 5120,
    "8K": 7680, "4320p": 7680, "4320": 7680,
}

SCALE_MODEL_MAP = {
    2: "realesr-animevideov3-x2",
    3: "realesr-animevideov3-x3",
    4: "realesrgan-x4plus",
}

class Config:
    scale = 2
    model = "realesr-animevideov3-x2"
    encoder = "hevc_qsv"
    enc_quality = 23
    workers = 6
    keep_frames = False
    deflicker = True
    deflicker_size = 7
    force_cfr = False
    target = ""

cfg = Config()

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s][%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ── Helpers ─────────────────────────────────────────────────────────

def run(cmd, desc="", timeout=None):
    log.info(f"Run: {cmd}")
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        log.error(f"{desc or cmd[0]} failed (exit={r.returncode}): {r.stderr.strip()}")
        raise RuntimeError(f"{desc or cmd[0]} failed")
    return r

def ffprobe(path: Path) -> dict:
    cmd = [str(FFPROBE), "-v", "quiet", "-print_format", "json",
           "-show_format", "-show_streams", str(path)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    data = json.loads(r.stdout)
    vs = next(s for s in data["streams"] if s["codec_type"] == "video")
    fps_parts = vs["r_frame_rate"].split("/")
    fps = float(fps_parts[0]) / float(fps_parts[1])
    duration = float(data["format"]["duration"])
    has_audio = any(s["codec_type"] == "audio" for s in data["streams"])
    return {
        "width": int(vs["width"]),
        "height": int(vs["height"]),
        "fps": fps,
        "duration": duration,
        "frame_count": round(fps * duration),
        "has_audio": has_audio,
    }

def _factor_scales(total: float) -> list[int]:
    """Break total scale into optimal list of 2|3|4 factors."""
    allowed = [4, 3, 2]
    best = None
    def dfs(rem, path):
        nonlocal best
        if best and len(path) >= len(best):
            return
        if abs(rem - 1) < 0.01:
            best = path[:]
            return
        if rem < 1:
            return
        for s in allowed:
            if s <= rem + 0.01:
                path.append(s)
                dfs(rem / s, path)
                path.pop()
    dfs(total, [])
    return best or [max(2, min(4, int(round(total))))]

def resolve_target(info: dict) -> list[tuple[int, str, str]]:
    raw = cfg.target.lower().replace("p", "")
    tgt_long = TARGET_W_MAP.get(cfg.target.upper())
    if not tgt_long:
        try:
            tgt_long = int(re.search(r"\d+", cfg.target).group())
        except Exception:
            return None
    input_long = max(info["width"], info["height"])
    is_vertical = info["height"] > info["width"]
    if tgt_long <= input_long:
        log.info(f"Target {tgt_long}p <= input long edge {input_long}, no upscale needed")
        return []
    total_scale = tgt_long / input_long
    factors = _factor_scales(total_scale)
    rounds = []
    for s in factors:
        m = SCALE_MODEL_MAP.get(s, "realesr-animevideov3-x2")
        rounds.append((s, m, f"{s}x"))
    out_w = info["width"] * round(total_scale)
    out_h = info["height"] * round(total_scale)
    log.info(f"Target {tgt_long}p ({total_scale:.2f}x) -> "
             f"{' -> '.join(f'{s}x({m})' for s,m,_ in rounds)}"
             f" -> {out_w}x{out_h}{' (vertical)' if is_vertical else ''}")
    return rounds

# ── Core pipeline ──────────────────────────────────────────────────

def extract_frames(video: Path, out_dir: Path):
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [str(FFMPEG), "-i", str(video), "-vsync", "0", "-q:v", "1",
           str(out_dir / "frame_%06d.png")]
    run(cmd, desc="frame extraction")
    frames = sorted(out_dir.glob("frame_*.png"))
    log.info(f"Extracted {len(frames)} frames")
    return frames

def extract_frames_cfr(video: Path, out_dir: Path, fps: float):
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [str(FFMPEG), "-i", str(video), "-vf", f"fps={fps}", "-q:v", "1",
           str(out_dir / "frame_%06d.png")]
    run(cmd, desc="frame extraction (CFR forced)")
    frames = sorted(out_dir.glob("frame_*.png"))
    log.info(f"Extracted {len(frames)} frames (CFR {fps}fps)")
    return frames

def upscale_frame(args):
    """Upscale a single frame — callable by process pool."""
    src, dst, model, models_dir, scale, idx, total = args
    cmd = [
        str(REALESRGAN),
        "-i", str(src),
        "-o", str(dst),
        "-s", str(scale),
        "-n", model,
        "-m", str(models_dir),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        return (idx, False, f"exit={r.returncode}: {r.stderr.strip()[:120]}")
    return (idx, True, None)

def add_progress(current, total, start_time, lock):
    elapsed = time.time() - start_time
    pct = current / total * 100
    if total:
        eta = elapsed / current * (total - current) if current else 0
    else:
        eta = 0
    bar_len = 30
    filled = int(bar_len * current / total) if total else 0
    bar = "#" * filled + "." * (bar_len - filled)
    fps = current / elapsed if elapsed else 0
    eta_str = f"{eta:.0f}s" if eta < 3600 else f"{eta/60:.1f}m"
    sys.stdout.write(
        f"\r  [{bar}] {current}/{total} ({pct:.1f}%) "
        f"{fps:.2f}fps ETA:{eta_str}   "
    )
    sys.stdout.flush()

def upscale_frames(src_frames: list[Path], out_dir: Path, model=None, scale=None, workers=None):
    if model is None: model = cfg.model
    if scale is None: scale = cfg.scale
    if workers is None: workers = cfg.workers
    out_dir.mkdir(parents=True, exist_ok=True)
    total = len(src_frames)
    log.info(f"Upscaling {total} frames ({workers} workers, model={model})")

    dst_frames = [out_dir / f.name for f in src_frames]
    tasks = [(f, d, model, str(MODELS_DIR), scale, i, total)
             for i, (f, d) in enumerate(zip(src_frames, dst_frames))]

    done = [0]
    lock = Lock()
    start_t = time.time()
    pad = " " * 60

    with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(upscale_frame, t): t[5] for t in tasks}
        for fut in concurrent.futures.as_completed(futures):
            idx, ok, err = fut.result()
            with lock:
                done[0] += 1
                add_progress(done[0], total, start_t, lock)
            if not ok:
                log.warning(f"  Frame {idx+1}/{total} failed: {err}")

    sys.stdout.write(f"\r  [{'#' * 30}] {total}/{total} (100%)          \n")

    out_files = list(out_dir.glob("*.png"))
    ok = len(out_files)
    fail = total - ok
    elapsed = time.time() - start_t
    log.info(f"Upscaled {ok}/{total} frames ({elapsed:.1f}s, {ok/elapsed:.2f}fps)"
             + (f", {fail} failed" if fail else ""))
    return out_files

def assemble(video: Path, frames_dir: Path, output: Path, info: dict):
    fps = info["fps"]
    sample_png = next(frames_dir.glob("frame_*.png"), None)
    if sample_png:
        r = subprocess.run(
            [str(FFPROBE), "-v", "quiet", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0",
             str(sample_png)],
            capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            parts = r.stdout.strip().split(",")
            out_w, out_h = int(parts[0]), int(parts[1])
            if max(out_w, out_h) > 7680:
                log.warning(f"Output {out_w}x{out_h} exceeds 8K - may cause playback stutter")
    cmd = [str(FFMPEG), "-framerate", str(fps), "-i",
           str(frames_dir / "frame_%06d.png")]
    if info["has_audio"]:
        cmd += ["-i", str(video)]
    cmd += ["-c:v", cfg.encoder, "-global_quality", str(cfg.enc_quality), "-pix_fmt", "nv12"]
    if cfg.deflicker:
        cmd += ["-vf", f"deflicker=size={cfg.deflicker_size}"]
    cmd += ["-map", "0:v:0"]
    if info["has_audio"]:
        cmd += ["-map", "1:a:0", "-c:a", "copy"]
    cmd += ["-y", str(output)]
    run(cmd, desc="video assembly")
    out_info = ffprobe(output)
    log.info(f"Output: {output} ({out_info['width']}x{out_info['height']}, {out_info['fps']:.2f}fps)")

# ── Main process ───────────────────────────────────────────────────

def upscale_video(video_path: Path, output_path: Path = None):
    video = video_path.resolve()
    if not video.exists():
        log.error(f"File not found: {video}")
        return False

    if output_path is None:
        if cfg.target:
            out_name = f"{video.stem}_{cfg.target}.mp4"
        else:
            out_name = f"{video.stem}_2k.mp4"
        output_path = video.parent / out_name

    rounds = [(cfg.scale, cfg.model, "")]
    if cfg.target:
        rounds = resolve_target(ffprobe(video))
        if rounds is None:
            log.error(f"Invalid target: {cfg.target}")
            return False
        if not rounds:
            return True

    work_dir = TEMP_ROOT / video.stem
    input_dir = work_dir / "input_frames"
    output_dir = work_dir / "output_frames"
    done_file = work_dir / ".done"

    steps_done = set()
    if done_file.exists():
        steps_done = set(done_file.read_text().strip().splitlines())

    info = ffprobe(video)
    log.info(f"Resolution: {info['width']}x{info['height']}, "
             f"{info['fps']:.2f}fps, {info['frame_count']} frames, "
             f"audio={info['has_audio']}")

    actual_fps = info["fps"]
    multi = len(rounds) > 1
    try:
        if multi or "extract" not in steps_done:
            log.info("== Step 1: Frame extraction ==")
            if cfg.force_cfr:
                extract_frames_cfr(video, input_dir, info["fps"])
            else:
                extract_frames(video, input_dir)
            src_frames = sorted(input_dir.glob("frame_*.png"))
            actual_count = len(src_frames)
            expected_count = info["frame_count"]
            if actual_count > 0 and abs(actual_count - expected_count) > max(2, expected_count * 0.005):
                log.warning(f"Frame count mismatch: expected ~{expected_count}, got {actual_count}")
                computed_fps = actual_count / info["duration"]
                log.warning(f"Computed actual FPS = {computed_fps:.3f} (probe reports {info['fps']:.3f})")
                if abs(computed_fps - info["fps"]) > 0.5 and not cfg.force_cfr:
                    log.warning("VFR source detected → re-extracting with forced fps")
                    shutil.rmtree(input_dir, ignore_errors=True)
                    extract_frames_cfr(video, input_dir, info["fps"])
                    src_frames = sorted(input_dir.glob("frame_*.png"))
                    actual_fps = info["fps"]
                else:
                    actual_fps = computed_fps
            done_file.write_text("extract\n")

        prev_out = input_dir
        for i, (scale, model, label) in enumerate(rounds):
            step_key = f"round{i}"
            if step_key in steps_done:
                prev_out = work_dir / f"round{i}_out"
                continue
            log.info(f"== Step 2.{i+1}: Upscale {label} (model={model}, scale={scale}) ==")
            round_out = work_dir / f"round{i}_out"
            src_frames = sorted(prev_out.glob("frame_*.png"))
            if not src_frames:
                log.error(f"No frames in {prev_out}")
                return False
            upscale_frames(src_frames, round_out, model=model, scale=scale)
            prev_out = round_out
            with done_file.open("a") as f:
                f.write(f"{step_key}\n")

        final_dir = prev_out
        if "assemble" not in steps_done:
            log.info(f"== Step 3: Video assembly ==")
            info_copy = dict(info)
            info_copy["fps"] = actual_fps
            assemble(video, final_dir, output_path, info_copy)
            with done_file.open("a") as f:
                f.write("assemble\n")

        if not cfg.keep_frames:
            log.info("Cleaning temp files...")
            shutil.rmtree(work_dir, ignore_errors=True)

        log.info(f"Done: {output_path}")
        return True

    except Exception as e:
        log.error(f"Failed: {e}")
        return False

def process_batch(folder: Path):
    files = sorted([f for f in folder.iterdir() if f.suffix.lower() in VIDEO_EXTS])
    if not files:
        log.info(f"No video files found in {folder}")
        return
    log.info(f"Processing {len(files)} videos in {folder}")
    ok = fail = 0
    for f in files:
        t = time.time()
        log.info(f"\n{'='*60}")
        log.info(f"[{ok+fail+1}/{len(files)}] {f.name}")
        if upscale_video(f):
            ok += 1
        else:
            fail += 1
        log.info(f"Time: {time.time()-t:.1f}s")
    log.info(f"\nBatch done — success: {ok}, failed: {fail}")

# ── CLI ────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="720P to 2K AI Video Upscaler (FFmpeg + Real-ESRGAN)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=r"""
Examples:
  up2k.py myvideo.mp4
  up2k.py C:\videos\batch_folder
  up2k.py myvideo.mp4 -o output.mp4 --model realesrgan-x4plus -w 4
  up2k.py myvideo.mp4 --target 4K          # 720p/1080p→4K
  up2k.py myvideo.mp4 --target 8K          # 720p→2K→4K→8K 自动多轮
  up2k.py myvideo.mp4 --target 1440        # 按宽度目标
        """,
    )
    parser.add_argument("input", help="Video file or folder path")
    parser.add_argument("-o", "--output", help="Output path (single file mode)")
    parser.add_argument("--model", default=cfg.model,
                        help=f"ESRGAN model name (default: {cfg.model})")
    parser.add_argument("--scale", type=int, default=cfg.scale, help="Scale factor")
    parser.add_argument("-w", "--workers", type=int, default=cfg.workers,
                        help="Concurrent workers")
    parser.add_argument("--encoder", default=cfg.encoder,
                        help=f"Video encoder (default: {cfg.encoder})")
    parser.add_argument("--quality", type=int, default=cfg.enc_quality,
                        help="Encoder quality (1-51, lower=better)")
    parser.add_argument("--keep-frames", action="store_true",
                        help="Keep intermediate frame files")
    parser.add_argument("--no-deflicker", action="store_true",
                        help="Disable deflicker filter")
    parser.add_argument("--force-cfr", action="store_true",
                        help="Force constant framerate extraction")
    parser.add_argument("--target", default="",
                        help="Target resolution: 2K/4K/8K/2160p/3840 ...")
    args = parser.parse_args()

    if args.target:
        cfg.target = args.target
    cfg.model = args.model
    cfg.scale = args.scale
    cfg.workers = args.workers
    cfg.encoder = args.encoder
    cfg.enc_quality = args.quality
    cfg.keep_frames = args.keep_frames
    if args.no_deflicker:
        cfg.deflicker = False
    if args.force_cfr:
        cfg.force_cfr = True

    input_path = Path(args.input)
    if not input_path.exists():
        log.error(f"Path not found: {input_path}")
        sys.exit(1)

    for exe in [FFMPEG, FFPROBE, REALESRGAN]:
        if not exe.exists():
            log.error(f"Required tool not found: {exe}")
            sys.exit(1)

    TEMP_ROOT.mkdir(parents=True, exist_ok=True)

    if input_path.is_dir():
        process_batch(input_path)
    else:
        output = Path(args.output) if args.output else None
        upscale_video(input_path, output)

if __name__ == "__main__":
    main()
