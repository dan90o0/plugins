#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
全库媒体信息补全：
  1. 扫描 /media-cloud 下所有 .strm，找出缺 {stem}-mediainfo.json 的条目
  2. ffprobe 探测（低 probesize，缩短读取量），单条失败重试
  3. 生成 Strm Assistant 可反序列化的 mediainfo.json
  4. 断点续跑：已存在的 json 自动跳过

用法：
  python3 mediainfo_all.py --workers 4 [--limit 100] [--dry]
"""
import json, os, subprocess, sys, time, threading, argparse
from math import gcd
import queue

FFPROBE = "/opt/emby/bin/ffprobe"
ENV = dict(os.environ, LD_LIBRARY_PATH="/opt/emby/lib")
ROOT = "/media-cloud"
LOG = "/opt/mediainfo_all.log"
LOCK = threading.Lock()
COUNTER = {"ok": 0, "fail": 0, "skip": 0}

PROBESIZE = "2000000"
TIMEOUT = 90
RETRIES = 5


def log(msg):
    line = time.strftime("%m-%d %H:%M:%S ") + msg
    with LOCK:
        print(line, flush=True)
        try:
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


def frac(x):
    try:
        a, b = str(x).split("/")
        return float(a) / float(b) if float(b) else 0.0
    except Exception:
        try:
            return float(x)
        except Exception:
            return 0.0


def aspect(w, h):
    if not w or not h:
        return ""
    g = gcd(int(w), int(h))
    a, b = int(w) // g, int(h) // g
    if a > 30 or b > 30:
        return "%.2f:1" % (w / h)
    return "%d:%d" % (a, b)


def display_title_video(s):
    h = s.get("height") or 0
    tag = "4K" if h >= 2000 else ("1080p" if h >= 1000 else ("720p" if h >= 700 else "%dp" % h))
    codec = (s.get("codec_name") or "").upper()
    dv = ""
    for sd in (s.get("side_data_list") or []):
        if "DOVI" in str(sd.get("side_data_type", "")):
            dv = " DoVi"
    return "%s%s %s" % (tag, dv, codec)


def conv_video(s):
    w, h = s.get("width") or 0, s.get("height") or 0
    return {
        "Codec": s.get("codec_name"), "CodecTag": s.get("codec_tag_string") or "",
        "Language": (s.get("tags") or {}).get("language", "und"),
        "ColorTransfer": s.get("color_transfer") or "", "ColorPrimaries": s.get("color_primaries") or "",
        "ColorSpace": s.get("color_space") or "", "TimeBase": s.get("time_base") or "",
        "VideoRange": "HDR" if (s.get("color_transfer") in ("smpte2084", "arib-std-b67")) else "SDR",
        "DisplayTitle": display_title_video(s),
        "IsInterlaced": (s.get("field_order") or "progressive") not in ("progressive", "unknown"),
        "BitRate": int(s.get("bit_rate") or 0),
        "BitDepth": int(s.get("bits_per_raw_sample") or 8),
        "RefFrames": int(s.get("refs") or 0),
        "IsDefault": bool((s.get("disposition") or {}).get("default")),
        "IsForced": bool((s.get("disposition") or {}).get("forced")),
        "IsHearingImpaired": False, "Height": h, "Width": w,
        "AverageFrameRate": frac(s.get("avg_frame_rate")), "RealFrameRate": frac(s.get("r_frame_rate")),
        "Profile": s.get("profile") or "", "Type": "Video",
        "AspectRatio": aspect(w, h), "Index": int(s.get("index") or 0),
        "IsExternal": False, "IsTextSubtitleStream": False, "SupportsExternalStream": False,
        "Protocol": "File", "PixelFormat": s.get("pix_fmt") or "",
        "Level": int(s.get("level") or 0), "IsAnamorphic": False,
        "ExtendedVideoType": "None", "ExtendedVideoSubType": "None",
        "ExtendedVideoSubTypeDescription": "None", "AttachmentSize": 0,
    }


def conv_audio(s):
    ch = int(s.get("channels") or 2)
    layout = s.get("channel_layout") or ("stereo" if ch == 2 else ("mono" if ch == 1 else "%d ch" % ch))
    return {
        "Codec": s.get("codec_name"), "CodecTag": s.get("codec_tag_string") or "",
        "Language": (s.get("tags") or {}).get("language", "und"),
        "TimeBase": s.get("time_base") or "",
        "DisplayTitle": "%s %s%s" % ((s.get("codec_name") or "").upper(), layout,
                                     " (默认)" if (s.get("disposition") or {}).get("default") else ""),
        "IsInterlaced": False, "ChannelLayout": layout,
        "BitRate": int(s.get("bit_rate") or 0), "Channels": ch,
        "SampleRate": int(s.get("sample_rate") or 0),
        "IsDefault": bool((s.get("disposition") or {}).get("default")),
        "IsForced": bool((s.get("disposition") or {}).get("forced")),
        "IsHearingImpaired": False, "Profile": s.get("profile") or "", "Type": "Audio",
        "Index": int(s.get("index") or 0), "IsExternal": False,
        "IsTextSubtitleStream": False, "SupportsExternalStream": False, "Protocol": "File",
        "ExtendedVideoType": "None", "ExtendedVideoSubType": "None",
        "ExtendedVideoSubTypeDescription": "None", "AttachmentSize": 0,
    }


def conv_sub(s):
    return {
        "Codec": s.get("codec_name"),
        "Language": (s.get("tags") or {}).get("language", "und"),
        "DisplayTitle": "%s (%s)" % ((s.get("codec_name") or "").upper(),
                                     (s.get("tags") or {}).get("language", "und")),
        "IsInterlaced": False,
        "IsDefault": bool((s.get("disposition") or {}).get("default")),
        "IsForced": bool((s.get("disposition") or {}).get("forced")),
        "Type": "Subtitle", "Index": int(s.get("index") or 0),
        "IsExternal": False, "Protocol": "File", "AttachmentSize": 0,
    }


def head_size(url):
    """取远端文件总字节数：一次 Range 请求，优先解析 Content-Range，退回 200 的 Content-Length。"""
    for attempt in range(2):
        try:
            p = subprocess.run(["curl", "-sL", "-m", "45", "-r", "0-0", "-D", "-", "-o", "/dev/null", url],
                               capture_output=True, text=True, timeout=70)
            status = 0
            total = 0
            clen = 0
            is_hls = False
            for line in p.stdout.splitlines():
                low = line.lower().strip()
                if low.startswith("http/"):
                    try:
                        status = int(low.split()[1])
                    except Exception:
                        status = 0
                elif low.startswith("content-range:"):
                    tail = low.split("/")[-1].strip()
                    if tail.isdigit():
                        total = int(tail)
                elif low.startswith("content-type:") and "mpegurl" in low:
                    is_hls = True
                elif low.startswith("content-length:"):
                    try:
                        v = int(low.split(":", 1)[1].strip())
                        if v > 1000:
                            clen = v
                    except Exception:
                        pass
            if is_hls:
                return 0          # HLS 播放列表没有"文件大小"概念
            if total:
                return total
            if status == 200 and clen:
                return clen
        except Exception:
            pass
    return 0


def probe(url, probesize=None):
    cmd = [FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
           "-probesize", probesize or PROBESIZE, "-analyzeduration", "0", "-rw_timeout", "20000000", url]
    p = subprocess.run(cmd, env=ENV, capture_output=True, text=True, timeout=TIMEOUT)
    if p.returncode != 0 or not p.stdout.strip():
        raise RuntimeError((p.stderr or "ffprobe 无输出").strip().replace("\n", " ")[:180])
    d = json.loads(p.stdout)
    if not d.get("streams"):
        raise RuntimeError("无流")
    return d


def build(stem, size, info):
    fmt = info.get("format") or {}
    dur = float(fmt.get("duration") or 0)
    streams = []
    for s in info.get("streams") or []:
        t = s.get("codec_type")
        if t == "video" and not (s.get("disposition") or {}).get("attached_pic"):
            streams.append(conv_video(s))
        elif t == "audio":
            streams.append(conv_audio(s))
        elif t == "subtitle":
            streams.append(conv_sub(s))
    if not any(s.get("Type") == "Video" for s in streams):
        raise RuntimeError("无视频流")
    if not dur or dur < 30:
        raise RuntimeError("时长异常(%s)" % dur)
    streams[0]["IsDefault"] = True
    if not size:
        size = int(fmt.get("size") or 0)
    bitrate = int(size * 8 / dur) if size and dur else int(fmt.get("bit_rate") or 0)
    src = {
        "Protocol": "File", "Type": "Default",
        "Container": (fmt.get("format_name") or "mp4").split(",")[0],
        "Size": size, "Name": stem, "IsRemote": True, "HasMixedProtocols": False,
        "RunTimeTicks": int(dur * 10000000),
        "SupportsTranscoding": True, "SupportsDirectStream": True, "SupportsDirectPlay": True,
        "IsInfiniteStream": False, "RequiresOpening": False, "RequiresClosing": False,
        "RequiresLooping": False, "SupportsProbing": False, "MediaStreams": streams,
        "Formats": {}, "Bitrate": bitrate, "RequiredHttpHeaders": {},
        "AddApiKeyToDirectStreamUrl": False, "ReadAtNativeFramerate": False,
    }
    return [{"MediaSourceInfo": src, "Chapters": [], "ZeroFingerprintConfidence": 0}]


def collect():
    todo = []
    for dp, dn, fn in os.walk(ROOT):
        for f in fn:
            if f.lower().endswith(".strm"):
                base = f[:-5]
                jf = os.path.join(dp, base + "-mediainfo.json")
                if os.path.exists(jf):
                    try:
                        if json.load(open(jf))[0]["MediaSourceInfo"].get("MediaStreams"):
                            COUNTER["skip"] += 1
                            continue
                    except Exception:
                        pass
                todo.append(os.path.join(dp, f))
    return todo


def work(item):
    strm = item
    name = os.path.basename(strm)
    title = os.path.splitext(name)[0]
    out = os.path.join(os.path.dirname(strm), title + "-mediainfo.json")
    url = open(strm, encoding="utf-8").read().strip()
    if not url.startswith("http"):
        log("SKIP 非URL %s" % name)
        with LOCK:
            COUNTER["fail"] += 1
        return
    last = ""
    for i in range(1, RETRIES + 1):
        try:
            # 前几轮用小 probesize 抢速度，后几轮放宽窗口以吃下大头部文件
            info = probe(url, PROBESIZE if i <= RETRIES - 2 else "6000000")
            size = head_size(url)
            data = build(title, size, info)
            tmp = out + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, out)
            v = [s for s in data[0]["MediaSourceInfo"]["MediaStreams"] if s["Type"] == "Video"][0]
            a = [s for s in data[0]["MediaSourceInfo"]["MediaStreams"] if s["Type"] == "Audio"]
            with LOCK:
                COUNTER["ok"] += 1
                n = COUNTER["ok"] + COUNTER["fail"]
            log("OK   #%d %s | %s %dx%d %dkbps | %s %dch | try%d"
                % (n, name[:44], v["Codec"], v["Width"], v["Height"], v["BitRate"] // 1000,
                   a[0]["Codec"] if a else "-", a[0]["Channels"] if a else 0, i))
            return
        except Exception as e:
            last = str(e)
            if i < RETRIES:
                time.sleep(min(2 * i, 10))
    with LOCK:
        COUNTER["fail"] += 1
        n = COUNTER["ok"] + COUNTER["fail"]
    log("FAIL #%d %s | %s" % (n, name[:44], last[:110]))


def main():
    global PROBESIZE, TIMEOUT
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--probesize", default=PROBESIZE)
    ap.add_argument("--timeout", type=int, default=TIMEOUT)
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()

    PROBESIZE = a.probesize
    TIMEOUT = a.timeout
    todo = collect()
    log("==== 待处理 %d 条（已有 json 跳过 %d）workers=%d ====" % (len(todo), COUNTER["skip"], a.workers))
    if a.limit:
        todo = todo[:a.limit]
        log("限制本次处理 %d 条" % len(todo))
    if a.dry:
        for t in todo[:20]:
            print(t)
        return

    q = queue.Queue()
    for t in todo:
        q.put(t)
    t0 = time.time()

    def runner():
        while True:
            try:
                it = q.get_nowait()
            except queue.Empty:
                return
            try:
                work(it)
            except Exception as e:
                log("ERR %s %s" % (it, e))
            finally:
                q.task_done()

    ths = [threading.Thread(target=runner, daemon=True) for _ in range(a.workers)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    dt = time.time() - t0
    log("==== 完成 成功 %d / 失败 %d，耗时 %.0f 分钟 ====" % (COUNTER["ok"], COUNTER["fail"], dt / 60))


if __name__ == "__main__":
    main()
