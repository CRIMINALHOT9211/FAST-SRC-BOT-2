"""PRIME GHOST video engine: exact trim + intro + moving text watermark + outro.

Everything happens in ONE FFmpeg pass, so the video is encoded at most once.
When only trimming / watermarking is active the original audio is stream-copied.
No Telegram imports here; used through prime_media_ui.MediaService.
"""

import asyncio
import json
import logging
import os
import shutil
import signal
import time
import uuid

import prime_job_control as jobs

logger = logging.getLogger(__name__)

IMAGE_EXTS = (".jpg", ".jpeg", ".png")
LOOP_EXTS = (".mp4", ".gif")
_COPY_AUDIO = {"aac", "mp3", "ac3", "eac3", "opus"}
_SPEED = {"slow": (0.06, 12), "medium": (0.12, 8), "fast": (0.22, 4)}  # width/s, corner seconds
_SEMAPHORE = None
_NVENC = None


def _env_int(name, default):
    try:
        return max(1, int(os.environ.get(name, "")))
    except ValueError:
        return default


def max_encode_secs():
    return _env_int("PG_VIDEO_TIMEOUT_SECS", 6 * 3600)     # safety net only; slow jobs are not killed


def stall_secs():
    return _env_int("PG_VIDEO_STALL_SECS", 300)            # no progress at all for this long


def _ffmpeg_threads():
    # use every core; `nice` still lets downloads / uploads take the CPU first
    try:
        cores = len(os.sched_getaffinity(0))
    except AttributeError:
        cores = os.cpu_count() or 2
    return _env_int("PG_FFMPEG_THREADS", cores)


class ProcessingSkipped(Exception):
    """The user asked to send the file without processing."""


async def nvenc_available():
    """True when an NVIDIA GPU encoder really works here (e.g. a Colab GPU runtime)."""
    global _NVENC
    if _NVENC is None:
        try:
            rc, _, _ = await _run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-f", "lavfi",
                                   "-i", "color=s=256x256:d=0.2", "-c:v", "h264_nvenc", "-f", "null", "-"])
        except OSError:
            rc = 1
        _NVENC = rc == 0
        logger.info("Video encoder: %s", "NVIDIA GPU (h264_nvenc)" if _NVENC else "CPU (libx264)")
    return _NVENC


def codec_args(mode, gpu, kbps):
    """Encoder settings. The bitrate cap keeps the output close to the source size."""
    if gpu:
        args = ["-c:v", "h264_nvenc", "-preset", "fast", "-rc", "vbr", "-cq", "28", "-b:v", f"{kbps}k"]
    else:
        args = ["-c:v", "libx264", "-preset", "veryfast" if mode == "quality" else "ultrafast", "-crf", "23"]
    return args + ["-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k", "-threads", str(_ffmpeg_threads())]


async def _notify(on_progress, info):
    try:
        await asyncio.wait_for(on_progress(info), timeout=15)
    except asyncio.CancelledError:
        raise
    except Exception as e:                                 # a status edit must never break the job
        logger.debug("progress callback failed: %r", e)


async def _encode(cmd, expected, cancel_checker=None, on_progress=None):
    """Run FFmpeg with real progress, stall and total-time limits. Returns (rc, stderr tail)."""
    cmd = [cmd[0], "-progress", "pipe:1", "-nostats", *cmd[1:]]
    if shutil.which("nice"):
        cmd = ["nice", "-n", "10", *cmd]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    start = time.monotonic()
    state = {"done": 0.0, "moved": start}
    tail = bytearray()

    async def read_progress():
        async for line in proc.stdout:
            key, _, value = line.decode("ascii", "ignore").strip().partition("=")
            if key == "out_time_us" and value.isdigit():
                secs = int(value) / 1e6
                if secs > state["done"]:
                    state["done"], state["moved"] = secs, time.monotonic()

    async def read_errors():
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            tail.extend(chunk)
            del tail[:-1500]

    readers = [asyncio.ensure_future(read_progress()), asyncio.ensure_future(read_errors())]
    job, frozen_at = jobs.CURRENT.get(), None
    waiter = asyncio.ensure_future(proc.wait())
    report = None
    try:
        while True:
            done, _ = await asyncio.wait({waiter}, timeout=0.5)
            now = time.monotonic()
            if job is not None and not done:
                if job.skip_processing:
                    raise ProcessingSkipped()
                if job.paused and frozen_at is None and os.name == "posix":
                    proc.send_signal(signal.SIGSTOP)
                    frozen_at = now
                if frozen_at is not None:
                    if job.paused:
                        continue
                    proc.send_signal(signal.SIGCONT)
                    start += now - frozen_at                # paused time does not count
                    state["moved"] += now - frozen_at
                    frozen_at = None
            elapsed = now - start
            if on_progress and (report is None or report.done()):
                speed = state["done"] / elapsed if elapsed > 0 else 0.0
                report = asyncio.ensure_future(_notify(on_progress, {
                    "state": "encoding", "pct": min(99.0, state["done"] * 100 / max(0.1, expected)),
                    "speed": speed, "elapsed": elapsed, "done": state["done"], "total": expected,
                    "eta": (expected - state["done"]) / speed if speed > 0 else None}))
            if done:
                await asyncio.gather(*readers)
                return proc.returncode, bytes(tail).decode("utf-8", "ignore")
            if cancel_checker and cancel_checker():
                raise asyncio.CancelledError("Video processing cancelled")
            if elapsed > max_encode_secs():
                pct = int(state["done"] * 100 / max(0.1, expected))
                raise VideoProcessingError(
                    f"timed out after {max_encode_secs() // 60} min at {pct}% - video too long for this server")
            if now - state["moved"] > stall_secs():
                raise VideoProcessingError(f"FFmpeg made no progress for {stall_secs()}s - stopped")
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        for task in (waiter, *readers):
            if proc.returncode is None or not task.done():
                try:
                    await asyncio.wait_for(task, timeout=10)
                except BaseException:
                    pass
        if report is not None and not report.done():
            report.cancel()


class VideoProcessingError(Exception):
    pass


def _even(n):
    n = int(n)
    return max(2, n - (n % 2))


async def _run(cmd, cancel_checker=None):
    """Run a subprocess; kill it on cancel. Returns (returncode, stdout, stderr tail)."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    task = asyncio.ensure_future(proc.communicate())
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=0.5)
            if done:
                out, err = task.result()
                return proc.returncode, out, err[-1500:].decode("utf-8", "ignore")
            if cancel_checker and cancel_checker():
                raise asyncio.CancelledError("Video processing cancelled")
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await task
            except BaseException:
                pass


async def probe(path):
    """-> {duration, width, height, fps, audio: [codec, ...]} (width/height as displayed)."""
    rc, out, err = await _run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path])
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


async def build_command(src, out, cfg, workdir, font_path=None, gpu=False):
    """-> (ffmpeg argv, expected_duration) or (None, None) when nothing is enabled."""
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
        return None, None

    keep = info["duration"] - head - tail
    if keep < 0.5:
        raise VideoProcessingError(
            f"trim ({head:g}s + {tail:g}s) leaves nothing of a {info['duration']:.1f}s video")

    w, h, fps = _even(info["width"]), _even(info["height"]), info["fps"]
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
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
        x, y = overlay_position(cfg.get("wm_motion", "bounce"), cfg.get("wm_pos", "BR"),
                                cfg.get("wm_speed", "medium"), w)
        graph.append(main + "[base]")
        graph.append(f"[base][{inputs}:v]overlay=x='{x}':y='{y}':eval=frame,format=yuv420p[vmain]")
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

    kbps = max(600, int(os.path.getsize(src) * 8 / info["duration"] / 1000 * 1.1))
    cmd += [*codec_args(cfg.get("enc_mode", "fast"), gpu, kbps), *audio_args,
            "-map_metadata", "0", "-sn", "-movflags", "+faststart", out]
    return cmd, expected


async def process_video(src, cfg, font_path=None, cancel_checker=None, on_progress=None):
    """Return the path of the processed .mp4 (in its own folder next to `src`), or `src`
    itself when nothing is enabled. Never returns a partial file."""
    global _SEMAPHORE
    if _SEMAPHORE is None:
        _SEMAPHORE = asyncio.Semaphore(1)                  # one encode at a time: protects RAM/CPU
    workdir = os.path.join(os.path.dirname(os.path.abspath(src)), "pgv_" + uuid.uuid4().hex[:10])
    os.makedirs(workdir)
    out = os.path.join(workdir, os.path.splitext(os.path.basename(src))[0] + ".mp4")
    ok = False
    try:
        if on_progress and _SEMAPHORE.locked():
            await _notify(on_progress, {"state": "queued"})
        while _SEMAPHORE.locked():                         # waiting must stay cancellable
            job = jobs.CURRENT.get()
            if job is not None and job.skip_processing:
                shutil.rmtree(workdir, ignore_errors=True)
                return src
            if cancel_checker and cancel_checker():
                raise asyncio.CancelledError("Video processing cancelled")
            await asyncio.sleep(0.5)
        async with _SEMAPHORE:
            if cancel_checker and cancel_checker():
                raise asyncio.CancelledError("Video processing cancelled")
            gpu = await nvenc_available()
            cmd, expected = await build_command(src, out, cfg, workdir, font_path, gpu)
            if cmd is None:
                return src
            rc, err = await _encode(cmd, expected, cancel_checker, on_progress)
            if rc != 0 and gpu:                            # GPU refused this file: CPU fallback
                logger.warning("GPU encode failed, retrying on CPU: %s", err)
                cmd, expected = await build_command(src, out, cfg, workdir, font_path, False)
                rc, err = await _encode(cmd, expected, cancel_checker, on_progress)
        if rc != 0:
            logger.warning("ffmpeg failed (%s): %s", rc, err)
            raise VideoProcessingError("FFmpeg failed: " + (err.strip().splitlines() or ["unknown error"])[-1][:160])
        result = await probe(out)
        if not result["width"] or abs(result["duration"] - expected) > max(1.5, expected * 0.02):
            raise VideoProcessingError(
                f"output check failed (expected {expected:.1f}s, got {result['duration']:.1f}s)")
        ok = True
        return out
    except ProcessingSkipped:
        return src
    finally:
        if not ok or not os.path.exists(out):
            _remove_dir(workdir)
        else:
            png = os.path.join(workdir, "wm.png")
            if os.path.exists(png):
                os.remove(png)


def _remove_dir(path):
    try:
        for name in os.listdir(path):
            os.remove(os.path.join(path, name))
        os.rmdir(path)
    except OSError:
        pass
