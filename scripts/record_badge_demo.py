"""
录制 WishForge `--demo badge` 端到端全流程演示视频与 >=5 张关键阶段截图。

仅抓取嘉立创 EDA Pro 窗口句柄（Win32 PrintWindow），避免采集无关桌面内容。
用法（用 Python 3.14 运行以使用 Pillow 缩放 + Playwright ffmpeg）:
    py -u scripts/record_badge_demo.py
"""

from __future__ import annotations

import glob
import io
import os
import shutil
import subprocess
import sys
import threading
import time

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from capture_lceda_window import capture_window_bgra
from src.config import redact_local_paths

DEMO_DIR = os.path.join(ROOT, "demo")
os.makedirs(DEMO_DIR, exist_ok=True)


def find_ffmpeg() -> str:
    local_app = os.environ.get("LOCALAPPDATA", "")
    pattern = os.path.join(local_app, "ms-playwright", "ffmpeg-*", "ffmpeg-win64.exe")
    matches = sorted(glob.glob(pattern))
    if matches:
        return matches[-1]
    sys_ff = shutil.which("ffmpeg")
    if sys_ff:
        return sys_ff
    raise FileNotFoundError(f"未找到 ffmpeg（Playwright: {pattern} 或 PATH）")


def main() -> int:
    ffmpeg_exe = find_ffmpeg()
    video_path = os.path.join(DEMO_DIR, "badge_demo.webm")
    log_path = os.path.join(DEMO_DIR, "badge_script.log")

    stop_evt = threading.Event()
    frame_count = [0]

    ff_cmd = [
        ffmpeg_exe,
        "-y",
        "-f", "image2pipe",
        "-vcodec", "mjpeg",
        "-r", "4",
        "-i", "pipe:0",
        "-vf", "scale=1280:800",
        "-c:v", "libvpx-vp9",
        "-crf", "34",
        "-b:v", "0",
        "-deadline", "realtime",
        "-cpu-used", "8",
        "-pix_fmt", "yuv420p",
        video_path,
    ]
    ff_proc = subprocess.Popen(
        ff_cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )

    placeholder = Image.new("RGB", (1280, 800), (18, 22, 30))

    def _capture_loop() -> None:
        last_img = placeholder
        while not stop_evt.is_set():
            t0 = time.time()
            try:
                cap = capture_window_bgra(maximize=False, project_hint="badge")
                if cap:
                    w, h, bgra = cap
                    img = Image.frombuffer("RGBA", (w, h), bgra, "raw", "BGRA", 0, 1).convert("RGB")
                    last_img = img.resize((1280, 800))
                buf = io.BytesIO()
                last_img.save(buf, format="JPEG", quality=78)
                if ff_proc.stdin:
                    ff_proc.stdin.write(buf.getvalue())
                    ff_proc.stdin.flush()
                frame_count[0] += 1
            except Exception as exc:
                print(f"[录屏] 采帧异常: {exc}", file=sys.stderr)
                break
            elapsed = time.time() - t0
            stop_evt.wait(max(0.05, 0.25 - elapsed))

    rec_thread = threading.Thread(target=_capture_loop, daemon=True)
    rec_thread.start()

    env = os.environ.copy()
    env["WISHFORGE_EDA_VISIBLE"] = "1"
    env["WISHFORGE_CAPTURE_DIR"] = DEMO_DIR
    env["PYTHONUNBUFFERED"] = "1"

    project_name = os.environ.get("WISHFORGE_DEMO_PROJECT", "badge_v16").strip() or "badge_v16"
    for old_png in glob.glob(os.path.join(DEMO_DIR, "*.png")):
        try:
            os.remove(old_png)
        except OSError:
            pass
    cmd = [
        "python", "-u", "wish.py",
        "--demo", "badge",
        "--project", project_name,
        "--work-dir", "./work_badge",
    ]
    print(f"[录屏] 开始执行并录制: {' '.join(cmd)}")
    proc = subprocess.Popen(
        cmd,
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    lines = []
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        lines.append(line)
    ret = proc.wait()

    time.sleep(1.5)
    stop_evt.set()
    rec_thread.join(timeout=5)
    if ff_proc.stdin:
        try:
            ff_proc.stdin.close()
        except OSError as exc:
            print(f"[录屏] 关闭管道警告: {exc}", file=sys.stderr)
    _out, ff_err = ff_proc.communicate(timeout=60)

    with open(log_path, "w", encoding="utf-8") as f:
        for ln in lines:
            f.write(redact_local_paths(ln))

    shots = sorted(f for f in os.listdir(DEMO_DIR) if f.endswith(".png"))
    vsize = os.path.getsize(video_path) if os.path.isfile(video_path) else 0
    print(f"[录屏] 完成: exit={ret}, frames={frame_count[0]}, video={video_path} ({vsize}B), shots={shots}")
    if ff_proc.returncode != 0:
        print(f"[录屏] ffmpeg stderr: {ff_err.decode('utf-8', errors='replace')}", file=sys.stderr)
    return ret


if __name__ == "__main__":
    raise SystemExit(main())
