"""PRIME GHOST video engine: exact trim + intro + moving text watermark + outro.

Everything happens in ONE FFmpeg pass, so the video is encoded at most once.
When only trimming is active (no watermark / intro / outro) a lossless stream-copy
fast path is attempted first (seconds instead of tens of minutes).
Includes real-time `-progress pipe:1` parsing, stall/total timeout protection,
pause/resume (SIGSTOP/SIGCONT), GPU (NVENC) auto-detection, and CPU/RAM-aware
preset/thread scaling.
No Telegram imports here; used through prime_media_ui.MediaService.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import time
try:
    from prime_progress_manager import DEFAULT_PROGRESS_INTERVAL as _V9_PROG_INTERVAL
except Exception:
    _V9_PROG_INTERVAL = 4.0
import uuid

logger = logging.getLogger(__name__)

IMAGE_EXTS = (".jpg", ".jpeg", ".png")
LOOP_EXTS = (".mp4", ".gif")
_COPY_AUDIO = {"aac", "mp3", "ac3", "eac3", "opus"}
_SPEED = {"slow": (0.06, 12), "medium": (0.12, 8), "fast": (0.22, 4)}  # width/s, corner seconds
_SEMAPHORE = None
_SEMAPHORE_LIMIT = None
_NVENC_CACHE = None


class VideoProcessingError(Exception):
    pass


def _even(n):
    n = int(n)
    return max(2, n - (n % 2))


def detect_system_resources(work_path=None):
    """Inspect CPU cores, RAM, disk space, and optional NVENC GPU support."""
    cpu_count = max(1, os.cpu_count() or 1)
    ram_total_mb = 0
    ram_avail_mb = 0
    try:
        with open("/proc/meminfo", "r", encoding="utf-8", errors="ignore") as f:
            info = {}
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    info[parts[0].rstrip(":")] = int(parts[1])
            ram_total_mb = info.get("MemTotal", 0) // 1024
            ram_avail_mb = (info.get("MemAvailable") or info.get("MemFree", 0)) // 1024
    except Exception:
        pass

    disk_free_mb = 0
    try:
        target = work_path if (work_path and os.path.exists(work_path)) else os.getcwd()
        disk_free_mb = shutil.disk_usage(target).free // (1024 * 1024)
    except Exception:
        pass

    has_nvenc = _detect_nvenc_sync()
    low_cpu = cpu_count <= 2 and not has_nvenc
    low_ram = 0 < ram_avail_mb < 1536
    low_disk = 0 < disk_free_mb < 2048
    low_resource = low_cpu or low_ram

    warnings = []
    if low_cpu:
        warnings.append(f"Low CPU ({cpu_count} vCPU, no GPU)")
    if low_ram:
        warnings.append(f"Low RAM ({ram_avail_mb} MB free)")
    if low_disk:
        warnings.append(f"Low Disk ({disk_free_mb} MB free)")

    env_preset = (os.getenv("PG_VIDEO_PRESET") or "").strip().lower()
    if env_preset in ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium"):
        preset = env_preset
    elif has_nvenc:
        preset = "p4"
    elif cpu_count <= 2 or (0 < ram_avail_mb < 2560):
        preset = "ultrafast"
    elif cpu_count <= 4:
        preset = "superfast"
    else:
        preset = "veryfast"

    # Protect tiny VMs, but allow parallel encodes when plenty of RAM/CPU exist.
    env_conc = os.getenv("PG_VIDEO_MAX_CONCURRENT")
    if env_conc and env_conc.isdigit():
        max_concurrent = max(1, min(4, int(env_conc)))
    elif has_nvenc or (cpu_count >= 8 and ram_avail_mb >= 8192):
        max_concurrent = 2
    else:
        max_concurrent = 1

    return {
        "cpu_count": cpu_count,
        "ram_total_mb": ram_total_mb,
        "ram_avail_mb": ram_avail_mb,
        "disk_free_mb": disk_free_mb,
        "has_nvenc": has_nvenc,
        "preset": preset,
        "max_concurrent": max_concurrent,
        "low_resource": low_resource,
        "low_disk": low_disk,
        "warning": " • ".join(warnings),
    }


def _detect_nvenc_sync():
    """Return True only if ffmpeg exposes h264_nvenc AND an NVIDIA device appears present."""
    global _NVENC_CACHE
    if _NVENC_CACHE is not None:
        return _NVENC_CACHE
    _NVENC_CACHE = False
    if os.getenv("PG_VIDEO_DISABLE_GPU", "0") == "1":
        return False
    if not (os.path.exists("/dev/nvidia0") or os.getenv("COLAB_GPU") or shutil.which("nvidia-smi")):
        return False
    if not shutil.which("ffmpeg"):
        return False
    try:
        import subprocess
        out = subprocess.check_output(
            ["ffmpeg", "-hide_banner", "-encoders"],
            stderr=subprocess.DEVNULL, timeout=5,
        ).decode("utf-8", "ignore")
        _NVENC_CACHE = "h264_nvenc" in out
    except Exception:
        _NVENC_CACHE = False
    return _NVENC_CACHE


def _get_semaphore(max_concurrent=1):
    global _SEMAPHORE, _SEMAPHORE_LIMIT
    limit = max(1, int(max_concurrent or 1))
    if _SEMAPHORE is None or _SEMAPHORE_LIMIT != limit:
        _SEMAPHORE = asyncio.Semaphore(limit)
        _SEMAPHORE_LIMIT = limit
    return _SEMAPHORE


async def _run(cmd, cancel_checker=None, pause_checker=None, timeout_s=None):
    """Run a subprocess; kill on cancel or timeout; support pause/resume via SIGSTOP/SIGCONT."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    task = asyncio.ensure_future(proc.communicate())
    started = time.monotonic()
    paused = False
    paused_total = 0.0
    pause_started = 0.0
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=0.5)
            if done:
                out, err = task.result()
                return proc.returncode, out, err[-1500:].decode("utf-8", "ignore")
            if cancel_checker and cancel_checker():
                raise asyncio.CancelledError("Video processing cancelled")
            want_pause = bool(pause_checker and pause_checker())
            if want_pause != paused and hasattr(signal, "SIGSTOP"):
                try:
                    os.kill(proc.pid, signal.SIGSTOP if want_pause else signal.SIGCONT)
                    paused = want_pause
                    if paused:
                        pause_started = time.monotonic()
                    else:
                        paused_total += max(0.0, time.monotonic() - pause_started)
                except ProcessLookupError:
                    pass
            if timeout_s and not paused:
                active = (time.monotonic() - started) - paused_total
                if active > timeout_s:
                    raise VideoProcessingError(f"FFmpeg timed out after {int(timeout_s)}s")
    finally:
        if paused and proc.returncode is None and hasattr(signal, "SIGCONT"):
            try:
                os.kill(proc.pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await task
            except BaseException:
                pass


async def _run_with_progress(
    cmd,
    expected_duration,
    cancel_checker=None,
    pause_checker=None,
    progress_callback=None,
    timeout_s=None,
    stall_timeout_s=180.0,
    stage_label="",
):
    """Run FFmpeg with `-progress pipe:1 -nostats` and stream real-time progress metrics."""
    prog_cmd = list(cmd)
    # Inject -progress pipe:1 -nostats right after ffmpeg binary
    if prog_cmd and os.path.basename(prog_cmd[0]).startswith("ffmpeg"):
        prog_cmd[1:1] = ["-progress", "pipe:1", "-nostats"]

    proc = await asyncio.create_subprocess_exec(
        *prog_cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    err_chunks = []

    async def _drain_stderr():
        total = 0
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            err_chunks.append(chunk)
            total += len(chunk)
            while total > 8192 and err_chunks:
                dropped = err_chunks.pop(0)
                total -= len(dropped)

    stderr_task = asyncio.create_task(_drain_stderr())
    started = time.monotonic()
    last_progress_at = started
    last_emit_at = 0.0
    last_out_time = 0.0
    paused = False
    paused_total = 0.0
    pause_started = 0.0
    speed_x = 0.0
    expected = max(0.0, float(expected_duration or 0.0))

    async def _emit(pct, out_s, spd, eta_s, force=False):
        nonlocal last_emit_at
        if not progress_callback:
            return
        now = time.monotonic()
        if not force and (now - last_emit_at) < _V9_PROG_INTERVAL:
            return
        last_emit_at = now
        try:
            try:
                res = progress_callback(pct, out_s, expected, spd, eta_s, stage_label=stage_label)
            except TypeError:
                res = progress_callback(pct, out_s, expected, spd, eta_s)
            if asyncio.iscoroutine(res):
                await res
        except Exception:
            pass

    await _emit(0.0, 0.0, 0.0, None, force=True)

    try:
        while True:
            if cancel_checker and cancel_checker():
                raise asyncio.CancelledError("Video processing cancelled")

            want_pause = bool(pause_checker and pause_checker())
            if want_pause != paused and hasattr(signal, "SIGSTOP"):
                try:
                    os.kill(proc.pid, signal.SIGSTOP if want_pause else signal.SIGCONT)
                    paused = want_pause
                    if paused:
                        pause_started = time.monotonic()
                    else:
                        paused_total += max(0.0, time.monotonic() - pause_started)
                        last_progress_at = time.monotonic()
                except ProcessLookupError:
                    pass

            if paused:
                await asyncio.sleep(0.4)
                continue

            now = time.monotonic()
            active_elapsed = (now - started) - paused_total
            if timeout_s and active_elapsed > timeout_s:
                raise VideoProcessingError(f"FFmpeg timed out after {int(timeout_s)}s")
            if stall_timeout_s and (now - last_progress_at) > stall_timeout_s:
                raise VideoProcessingError(f"FFmpeg stalled (no progress for {int(stall_timeout_s)}s)")

            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), timeout=0.6)
            except asyncio.TimeoutError:
                continue

            if not raw:
                break

            line = raw.decode("utf-8", "ignore").strip()
            if not line or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()

            if k in ("out_time_us", "out_time_ms"):
                try:
                    val = float(v)
                    if val >= 0:
                        out_s = val / 1_000_000.0
                        if out_s > last_out_time:
                            last_out_time = out_s
                            last_progress_at = time.monotonic()
                except ValueError:
                    pass
            elif k == "speed":
                m = re.match(r"([0-9]+(?:\.[0-9]+)?)x", v)
                if m:
                    try:
                        speed_x = float(m.group(1))
                    except ValueError:
                        pass
            elif k == "progress":
                if expected > 0:
                    pct = min(99.9 if v != "end" else 100.0, (last_out_time * 100.0) / expected)
                    eff_speed = speed_x if speed_x > 0.01 else (
                        last_out_time / max(0.001, (time.monotonic() - started) - paused_total)
                        if last_out_time > 0 else 0.0
                    )
                    eta_s = max(0.0, (expected - last_out_time) / eff_speed) if eff_speed > 0.01 else None
                else:
                    pct, eff_speed, eta_s = (100.0 if v == "end" else 0.0), speed_x, None
                await _emit(pct, last_out_time, eff_speed, eta_s, force=(v == "end"))
                if v == "end":
                    last_progress_at = time.monotonic()

        rc = await proc.wait()
        await stderr_task
        err_text = b"".join(err_chunks)[-1500:].decode("utf-8", "ignore")
        return rc, err_text
    finally:
        if paused and proc.returncode is None and hasattr(signal, "SIGCONT"):
            try:
                os.kill(proc.pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except BaseException:
                pass
        if not stderr_task.done():
            stderr_task.cancel()
            try:
                await stderr_task
            except BaseException:
                pass


async def probe(path):
    """-> {duration, width, height, fps, audio: [codec, ...]} (width/height as displayed)."""
    rc, out, err = await _run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path], timeout_s=30)
    if rc != 0:
        raise VideoProcessingError("unreadable media file")
    data = json.loads(out.decode("utf-8", "ignore") or "{}")
    info = {"duration": 0.0, "width": 0, "height": 0, "fps": 30.0, "audio": []}
    try:
        info["duration"] = float((data.get("format") or {}).get("duration") or 0)
    except ValueError:
        pass
    for st in data.get("streams") or []:
        if st.get("codec_type") == "audio":
            info["audio"].append(st.get("codec_name") or "")
        elif (st.get("codec_type") == "video" and not info["width"]
              and not (st.get("disposition") or {}).get("attached_pic")):
            w, h = int(st.get("width") or 0), int(st.get("height") or 0)
            rot = (st.get("tags") or {}).get("rotate", 0)
            for side in st.get("side_data_list") or []:
                rot = side.get("rotation", rot)
            if abs(int(float(rot or 0))) % 180 == 90:      # FFmpeg autorotates on decode
                w, h = h, w
            info["width"], info["height"] = w, h
            info["video_index"] = st.get("index")
            try:
                n, d = (st.get("avg_frame_rate") or "30/1").split("/")
                fps = float(n) / float(d)
                if 1 <= fps <= 120:
                    info["fps"] = min(fps, 60.0)
            except (ValueError, ZeroDivisionError):
                pass
    return info


def render_text_png(text, out_path, video_w, video_h, opacity, rotation, size_pct, font_path=None):
    """Watermark text -> transparent PNG (rendered once, then only overlaid)."""
    from PIL import Image, ImageDraw, ImageFont

    def font(sz):
        if font_path:
            try:
                return ImageFont.truetype(str(font_path), sz)
            except OSError:
                pass
        try:
            return ImageFont.load_default(sz)
        except TypeError:                                 # Pillow < 10.1
            raise VideoProcessingError("no usable font for the text watermark")

    probe_draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    size = 100
    left, top, right, bottom = probe_draw.textbbox((0, 0), text, font=font(size), stroke_width=4)
    target = video_w * max(5, min(90, int(size_pct))) / 100.0
    size = max(10, min(int(size * target / max(1, right - left)), int(video_h * 0.2)))
    f = font(size)
    stroke = max(1, size // 18)
    left, top, right, bottom = probe_draw.textbbox((0, 0), text, font=f, stroke_width=stroke)
    img = Image.new("RGBA", (right - left + 4, bottom - top + 4), (0, 0, 0, 0))
    alpha = int(255 * max(5, min(100, int(opacity))) / 100.0)
    ImageDraw.Draw(img).text((2 - left, 2 - top), text, font=f, fill=(255, 255, 255, alpha),
                             stroke_width=stroke, stroke_fill=(0, 0, 0, alpha))
    if rotation:
        img = img.rotate(int(rotation), expand=True, resample=Image.BICUBIC)
    img.thumbnail((int(video_w * 0.95), int(video_h * 0.95)))
    img.save(out_path, "PNG")
    return out_path


def overlay_position(motion, position, speed, video_w):
    """-> (x, y) FFmpeg overlay expressions."""
    rate, hold = _SPEED.get(speed, _SPEED["medium"])
    v = max(1, int(video_w * rate))
    m = max(4, video_w // 50)
    if motion == "bounce":
        x = f"abs(mod(t*{v}+(W-w),2*max(1,W-w))-(W-w))"
        y = f"abs(mod(t*{int(v * 0.7) or 1}+(H-h),2*max(1,H-h))-(H-h))"
        return x, y
    if motion == "corners":
        k = f"mod(floor(t/{hold}),4)"                      # TL -> TR -> BR -> BL
        return (f"if(between({k},1,2),W-w-{m},{m})", f"if(gte({k},2),H-h-{m},{m})")
    row = position[:1]
    y = {"T": str(m), "C": "(H-h)/2", "B": f"H-h-{m}"}.get(row, f"H-h-{m}")
    if motion == "scroll":                                 # right -> left ticker
        return f"W-mod(t*{v},W+w)", y
    x = {"L": str(m), "C": "(W-w)/2", "R": f"W-w-{m}"}.get(position[-1:], f"W-w-{m}")
    return x, y


async def build_command(src, out, cfg, workdir, font_path=None, resources=None, use_gpu=None):
    """-> (ffmpeg argv, expected_duration, is_trim_only_copy) or (None, None, False)."""
    info = await probe(src)
    if not info["width"] or info["duration"] <= 0:
        raise VideoProcessingError("no video stream / unknown duration")
    head, tail = max(0.0, float(cfg.get("trim_start") or 0)), max(0.0, float(cfg.get("trim_end") or 0))
    wm_text = (cfg.get("wm_text") or "").strip() if cfg.get("wm_on") else ""
    extras = {}
    for key in ("intro", "outro"):
        if cfg.get(key + "_on"):
            path = cfg.get(key + "_path") or ""
            if not os.path.isfile(path):
                raise VideoProcessingError(f"{key} media file is missing - upload it again or turn {key} OFF")
            extras[key] = (path, max(0.5, float(cfg.get(key + "_secs") or 3)))
    if not (head or tail or wm_text or extras):
        return None, None, False

    keep = info["duration"] - head - tail
    if keep < 0.5:
        raise VideoProcessingError(
            f"trim ({head:g}s + {tail:g}s) leaves nothing of a {info['duration']:.1f}s video")

    res = resources or detect_system_resources(workdir)
    # Fast lossless copy path for trim-only jobs (no watermark, no intro/outro)
    if not wm_text and not extras:
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
        if head:
            cmd += ["-ss", f"{head:.3f}"]
        cmd += ["-t", f"{keep:.3f}", "-i", src, "-map", "0:v:0", "-map", "0:a?",
                "-c", "copy", "-map_metadata", "0", "-sn", "-movflags", "+faststart", out]
        return cmd, keep, True

    w, h, fps = _even(info["width"]), _even(info["height"]), info["fps"]
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
           "-threads", "0", "-filter_complex_threads", "0"]
    if head:
        cmd += ["-ss", f"{head:.3f}"]                      # input seek + re-encode = frame accurate
    cmd += ["-t", f"{keep:.3f}", "-i", src]
    inputs = 1
    graph = []

    main = f"[0:{info['video_index']}]scale={w}:{h},setsar=1"
    if extras:
        main += f",fps={fps:.3f}"
    if wm_text:
        png = os.path.join(workdir, "wm.png")
        render_text_png(wm_text, png, w, h, cfg.get("wm_opacity", 70), cfg.get("wm_rotate", 0),
                        cfg.get("wm_size", 25), font_path)
        cmd += ["-i", png]
        motion = cfg.get("wm_motion", "bounce")
        x, y = overlay_position(motion, cfg.get("wm_pos", "BR"), cfg.get("wm_speed", "medium"), w)
        eval_mode = "init" if motion == "static" else "frame"
        graph.append(main + "[base]")
        graph.append(f"[base][{inputs}:v]overlay=x='{x}':y='{y}':eval={eval_mode},format=yuv420p[vmain]")
        inputs += 1
    else:
        graph.append(main + ",format=yuv420p[vmain]")

    expected = keep
    if not extras:
        cmd += ["-filter_complex", ";".join(graph), "-map", "[vmain]", "-map", "0:a?"]
        copy_audio = all(c in _COPY_AUDIO for c in info["audio"])
        audio_args = ["-c:a", "copy"] if copy_audio else ["-c:a", "aac", "-b:a", "160k"]
    else:
        seg = {}
        for key, (path, secs) in extras.items():
            meta = await probe(path)
            if not meta["width"]:
                raise VideoProcessingError(f"{key} media is not a readable picture/video")
            ext = os.path.splitext(path)[1].lower()
            if ext in IMAGE_EXTS:
                cmd += ["-loop", "1", "-framerate", f"{fps:.3f}", "-t", f"{secs:.3f}", "-i", path]
            else:                                          # MP4 / GIF: loop, then cut to the duration
                cmd += ["-stream_loop", "-1", "-t", f"{secs:.3f}", "-i", path]
            seg[key] = (inputs, secs, bool(meta["audio"]))
            graph.append(
                f"[{inputs}:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps:.3f},format=yuv420p,"
                f"trim=duration={secs:.3f},setpts=PTS-STARTPTS[v{key}]")
            inputs += 1
            expected += secs

        tracks = len(info["audio"]) or (1 if any(s[2] for s in seg.values()) else 0)
        norm = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"

        def silence(secs, label):
            graph.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={secs:.3f},{norm}[{label}]")

        for k in range(tracks):
            if info["audio"]:
                graph.append(f"[0:a:{k}]{norm},apad,atrim=duration={keep:.3f}[amain{k}]")
            else:
                silence(keep, f"amain{k}")
        for key, (idx, secs, has_audio) in seg.items():
            if not tracks:
                break
            if has_audio:
                split = f",asplit={tracks}" if tracks > 1 else ""
                labels = "".join(f"[a{key}{k}]" for k in range(tracks))
                graph.append(f"[{idx}:a:0]{norm},apad,atrim=duration={secs:.3f}{split}{labels}")
            else:
                for k in range(tracks):
                    silence(secs, f"a{key}{k}")

        order = [k for k in ("intro", "main", "outro") if k == "main" or k in seg]
        pads = "".join(f"[v{k}]" + "".join(f"[a{k}{t}]" for t in range(tracks)) for k in order)
        outs = "[vout]" + "".join(f"[aout{t}]" for t in range(tracks))
        graph.append(f"{pads}concat=n={len(order)}:v=1:a={tracks}{outs}")
        cmd += ["-filter_complex", ";".join(graph), "-map", "[vout]"]
        for t in range(tracks):
            cmd += ["-map", f"[aout{t}]"]
        audio_args = ["-c:a", "aac", "-b:a", "160k"] if tracks else []

    gpu = bool(res["has_nvenc"]) if use_gpu is None else bool(use_gpu)
    if gpu:
        vcodec_args = ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "25", "-rc", "vbr"]
    else:
        cpu_preset = res["preset"] if res["preset"] in (
            "ultrafast", "superfast", "veryfast", "faster", "fast", "medium"
        ) else "ultrafast"
        vcodec_args = ["-c:v", "libx264", "-preset", cpu_preset, "-crf", "23", "-threads", "0"]

    cmd += [*vcodec_args, *audio_args, "-map_metadata", "0", "-sn", "-movflags", "+faststart", out]
    return cmd, expected, False


def describe_stages(cfg, is_copy=False, use_gpu=False, cpu_preset="ultrafast"):
    """Return a concise human-readable label of active video editing steps."""
    steps = []
    head = max(0.0, float((cfg or {}).get("trim_start") or 0))
    tail = max(0.0, float((cfg or {}).get("trim_end") or 0))
    if head > 0 or tail > 0:
        parts = []
        if head > 0:
            parts.append(f"+{head:g}s")
        if tail > 0:
            parts.append(f"-{tail:g}s")
        steps.append(f"Trim ({'/'.join(parts)})")
    if (cfg or {}).get("intro") and os.path.isfile(str(cfg["intro"])):
        steps.append("Add Intro")
    if (cfg or {}).get("outro") and os.path.isfile(str(cfg["outro"])):
        steps.append("Add Outro")
    if (cfg or {}).get("watermark_enabled") or (cfg or {}).get("wm_text") or (cfg or {}).get("wm_image") or (cfg or {}).get("watermark"):
        steps.append("Watermark")
    if is_copy:
        steps.append("Lossless Copy")
    elif use_gpu:
        steps.append("Encode [GPU NVENC]")
    else:
        steps.append(f"Encode [CPU {cpu_preset}]")
    return " • ".join(steps) if steps else "Processing Video"


async def process_video(
    src,
    cfg,
    font_path=None,
    cancel_checker=None,
    progress_callback=None,
    pause_checker=None,
    timeout_s=None,
    stall_timeout_s=180.0,
):
    """Return the path of the processed .mp4 (in its own folder next to `src`), or `src`
    itself when nothing is enabled. Never returns a partial file."""
    workdir = os.path.join(os.path.dirname(os.path.abspath(src)), "pgv_" + uuid.uuid4().hex[:10])
    os.makedirs(workdir, exist_ok=True)
    out = os.path.join(workdir, os.path.splitext(os.path.basename(src))[0] + ".mp4")
    res = detect_system_resources(workdir)
    sem = _get_semaphore(res["max_concurrent"])
    ok = False
    try:
        async with sem:
            if cancel_checker and cancel_checker():
                raise asyncio.CancelledError("Video processing cancelled")
            cmd, expected, is_copy = await build_command(src, out, cfg, workdir, font_path, resources=res)
            if cmd is None:
                return src

            # Adaptive total timeout: minimum 15 min, scales with expected video duration
            eff_timeout = timeout_s
            if eff_timeout is None:
                env_to = os.getenv("PG_VIDEO_TIMEOUT_S")
                if env_to and env_to.isdigit():
                    eff_timeout = float(env_to)
                else:
                    eff_timeout = max(900.0, min(7200.0, float(expected or 600.0) * 6.0))

            _stage_main = describe_stages(
                cfg, is_copy=is_copy,
                use_gpu=("h264_nvenc" in cmd),
                cpu_preset=res.get("preset", "ultrafast"),
            )
            rc, err = await _run_with_progress(
                cmd, expected,
                cancel_checker=cancel_checker,
                pause_checker=pause_checker,
                progress_callback=progress_callback,
                timeout_s=eff_timeout,
                stall_timeout_s=stall_timeout_s,
                stage_label=_stage_main,
            )
            # If trim-only stream copy failed, fall back to re-encode once
            if rc != 0 and is_copy:
                logger.warning("FFmpeg stream-copy trim failed (%s), falling back to re-encode", rc)
                if os.path.exists(out):
                    os.remove(out)
                info_retry = await probe(src)
                head = max(0.0, float(cfg.get("trim_start") or 0))
                tail = max(0.0, float(cfg.get("trim_end") or 0))
                keep = max(0.5, info_retry["duration"] - head - tail)
                fb_cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-threads", "0"]
                if head:
                    fb_cmd += ["-ss", f"{head:.3f}"]
                fb_preset = res["preset"] if res["preset"] in ("ultrafast", "superfast", "veryfast") else "ultrafast"
                fb_cmd += ["-t", f"{keep:.3f}", "-i", src, "-c:v", "libx264", "-preset", fb_preset, "-crf", "23",
                           "-c:a", "aac", "-b:a", "160k", "-map_metadata", "0", "-sn", "-movflags", "+faststart", out]
                _stage_fb = describe_stages(cfg, is_copy=False, use_gpu=False, cpu_preset=fb_preset) + " (Fallback)"
                rc, err = await _run_with_progress(
                    fb_cmd, keep,
                    cancel_checker=cancel_checker,
                    pause_checker=pause_checker,
                    progress_callback=progress_callback,
                    timeout_s=eff_timeout,
                    stall_timeout_s=stall_timeout_s,
                    stage_label=_stage_fb,
                )
            # If GPU NVENC failed at runtime (e.g. driver mismatch), fall back to CPU libx264 once
            elif rc != 0 and res["has_nvenc"] and "h264_nvenc" in cmd:
                logger.warning("FFmpeg NVENC failed (%s), falling back to CPU libx264: %s", rc, err)
                if os.path.exists(out):
                    os.remove(out)
                cpu_res = dict(res, has_nvenc=False, preset="ultrafast" if res["cpu_count"] <= 2 else "superfast")
                cpu_cmd, expected, _ = await build_command(
                    src, out, cfg, workdir, font_path, resources=cpu_res, use_gpu=False
                )
                _stage_cpu = describe_stages(cfg, is_copy=False, use_gpu=False, cpu_preset=cpu_res["preset"]) + " (CPU Fallback)"
                rc, err = await _run_with_progress(
                    cpu_cmd, expected,
                    cancel_checker=cancel_checker,
                    pause_checker=pause_checker,
                    progress_callback=progress_callback,
                    timeout_s=eff_timeout,
                    stall_timeout_s=stall_timeout_s,
                    stage_label=_stage_cpu,
                )

        if rc != 0:
            logger.warning("ffmpeg failed (%s): %s", rc, err)
            raise VideoProcessingError("FFmpeg failed: " + (err.strip().splitlines() or ["unknown error"])[-1][:160])
        result = await probe(out)
        if not result["width"] or abs(result["duration"] - expected) > max(1.5, expected * 0.02):
            raise VideoProcessingError(
                f"output check failed (expected {expected:.1f}s, got {result['duration']:.1f}s)")
        ok = True
        return out
    finally:
        if not ok or not os.path.exists(out):
            _remove_dir(workdir)
        else:
            png = os.path.join(workdir, "wm.png")
            if os.path.exists(png):
                try:
                    os.remove(png)
                except OSError:
                    pass


def _remove_dir(path):
    try:
        for name in os.listdir(path):
            os.remove(os.path.join(path, name))
        os.rmdir(path)
    except OSError:
        pass
