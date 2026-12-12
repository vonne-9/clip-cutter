"""Clip Cutter: drop in audio/video, get a timestamped transcript, highlight lines, export the cut.

Runs only on this Mac (127.0.0.1). Transcription uses Whisper via mlx-whisper; cutting uses ffmpeg.
"""
import json, os, re, shutil, subprocess, sys, threading, time, uuid, webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import unquote, urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
PROJECTS = os.path.join(ROOT, "projects")
PORT = int(os.environ.get("CLIP_CUTTER_PORT", "8770"))
MODEL = os.environ.get("CLIP_CUTTER_MODEL", "mlx-community/whisper-large-v3-turbo")
# Whisper tidies speech by default and drops "um"/"uh". An example prompt full of fillers
# makes it write them out. Set CLIP_CUTTER_FILLERS=0 for the tidy version.
KEEP_FILLERS = os.environ.get("CLIP_CUTTER_FILLERS", "1") != "0"
FILLER_PROMPT = "Um, uh, so, um, I- I think, uh, we, um, you know, uh, like, um... Uh, yeah. Mm-hmm. Um, so, uh,"
FFMPEG = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
FFPROBE = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
os.makedirs(PROJECTS, exist_ok=True)

JOBS = {}          # project id -> {"stage", "progress", "error"}
TX_LOCK = threading.Lock()   # one transcription at a time


# ---------- helpers ----------
def pdir(pid):
    if not re.fullmatch(r"[a-z0-9-]{6,40}", pid or ""):
        raise ValueError("bad project id")
    return os.path.join(PROJECTS, pid)

def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default

def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)

def probe(path):
    out = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration:stream=codec_type",
                          "-of", "json", path], capture_output=True, text=True)
    info = json.loads(out.stdout or "{}")
    kinds = {s.get("codec_type") for s in info.get("streams", [])}
    return float(info.get("format", {}).get("duration", 0) or 0), "video" in kinds, "audio" in kinds

def safe_name(name):
    base = re.sub(r"[^\w.\- ]+", "_", os.path.basename(name)).strip() or "media"
    return base[:120]


# ---------- transcription job ----------
def remap_selection(old_words, old_sel, new_words):
    """Highlighted word numbers from an old transcript -> the same moments in a new one."""
    spans = []
    for i in sorted(old_sel):
        if 0 <= i < len(old_words):
            st, en = old_words[i][0], old_words[i][1]
            if spans and i == spans[-1][2] + 1:
                spans[-1][1], spans[-1][2] = en, i
            else:
                spans.append([st, en, i])
    def inside(w):
        mid = (w[0] + w[1]) / 2
        return any(a - 0.01 <= mid <= b + 0.01 or a - 0.1 <= w[0] < b - 0.05 for a, b, _ in spans)
    return [j for j, w in enumerate(new_words) if inside(w)]


def run_job(pid):
    d = pdir(pid); meta = read_json(os.path.join(d, "meta.json"), {})
    job = JOBS[pid] = {"stage": "Preparing audio", "progress": 0.0, "error": None}
    try:
        src = os.path.join(d, meta["source"])
        dur, has_video, has_audio = probe(src)
        if not has_audio:
            raise RuntimeError("This file has no audio track.")
        meta.update(duration=dur, has_video=has_video); write_json(os.path.join(d, "meta.json"), meta)
        # playback copy: small mono AAC (fast seeking in the browser)
        subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-i", src, "-vn", "-ac", "1", "-c:a", "aac",
                        "-b:a", "64k", "-movflags", "+faststart", os.path.join(d, "preview.m4a")], check=True)
        job.update(stage="Waiting for another transcription to finish", progress=0.0)
        with TX_LOCK:
            job.update(stage="Loading Whisper (first run downloads ~1.6 GB)")
            import mlx_whisper
            import tqdm as _tqdm
            base = getattr(_tqdm, "_original_tqdm", _tqdm.tqdm)
            _tqdm._original_tqdm = base

            class Progress(base):
                def update(self, n=1):
                    r = super().update(n)
                    if self.total:
                        job.update(stage="Transcribing", progress=min(0.999, self.n / self.total))
                    return r
            _tqdm.tqdm = Progress   # mlx_whisper calls tqdm.tqdm(...) at run time
            job.update(stage="Transcribing", progress=0.0)
            r = mlx_whisper.transcribe(os.path.join(d, "preview.m4a"), path_or_hf_repo=MODEL,
                                       word_timestamps=True, verbose=False,
                                       initial_prompt=FILLER_PROMPT if KEEP_FILLERS else None)
        segs = []
        for s in r.get("segments", []):
            # drop zero-length words and words past the end: Whisper invents "Um." there
            ws = [[round(w["start"], 2), round(w["end"], 2), w["word"]] for w in s.get("words", [])
                  if w.get("word", "").strip() and w["end"] - w["start"] >= 0.02 and w["start"] < dur - 0.05]
            if ws:
                segs.append(ws)
        tpath, spath = os.path.join(d, "transcript.json"), os.path.join(d, "selection.json")
        old_t, old_sel = read_json(tpath), read_json(spath)
        if old_t and old_sel:   # re-transcribing: keep the highlights by time, not by word number
            write_json(spath, remap_selection([w for sg in old_t["segs"] for w in sg], old_sel,
                                              [w for sg in segs for w in sg]))
        write_json(tpath, {"language": r.get("language"), "segs": segs})
        meta["status"] = "ready"; write_json(os.path.join(d, "meta.json"), meta)
        job.update(stage="Done", progress=1.0)
    except Exception as e:
        job.update(stage="Failed", error=str(e))
        meta["status"] = "failed"; meta["error"] = str(e); write_json(os.path.join(d, "meta.json"), meta)


# ---------- export ----------
def padded(clips):
    clips = sorted(clips); out = []
    for i, (s, e) in enumerate(clips):
        lo = clips[i - 1][1] if i else 0.0
        hi = clips[i + 1][0] if i + 1 < len(clips) else 1e9
        out.append((max(0.0, s - 0.06, (lo + s) / 2), min(e + 0.15, (e + hi) / 2)))
    return out

def export(pid, clips, kind):
    d = pdir(pid); meta = read_json(os.path.join(d, "meta.json"))
    src = os.path.join(d, meta["source"]); P = padded(clips)
    if not P:
        raise ValueError("Nothing highlighted.")
    video = kind == "video" and meta.get("has_video")
    parts, labels = [], ""
    for i, (s, e) in enumerate(P):
        dd = e - s; fd = min(0.015, dd / 4)
        parts.append(f"[0:a]atrim={s:.3f}:{e:.3f},asetpts=PTS-STARTPTS,afade=t=in:d={fd:.3f},"
                     f"afade=t=out:st={dd - fd:.3f}:d={fd:.3f}[a{i}]")
        if video:
            parts.append(f"[0:v]trim={s:.3f}:{e:.3f},setpts=PTS-STARTPTS[v{i}]")
            labels += f"[v{i}][a{i}]"
        else:
            labels += f"[a{i}]"
    parts.append(f"{labels}concat=n={len(P)}:v={1 if video else 0}:a=1" + ("[v][a]" if video else "[a]"))
    fc = os.path.join(d, "filter.txt")
    with open(fc, "w") as f:
        f.write(";\n".join(parts))
    stem = os.path.splitext(meta["name"])[0] + "_cut"
    if video:
        out = os.path.join(d, stem + ".mp4")
        cmd = [FFMPEG, "-y", "-loglevel", "error", "-i", src, "-filter_complex_script", fc, "-map", "[v]", "-map", "[a]",
               "-c:v", "h264_videotoolbox", "-b:v", "8M", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out]
    elif kind == "wav":
        out = os.path.join(d, stem + ".wav")
        cmd = [FFMPEG, "-y", "-loglevel", "error", "-i", src, "-filter_complex_script", fc, "-map", "[a]", out]
    else:
        out = os.path.join(d, stem + ".m4a")
        cmd = [FFMPEG, "-y", "-loglevel", "error", "-i", src, "-filter_complex_script", fc, "-map", "[a]",
               "-c:a", "aac", "-b:a", "192k", out]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0 and video:   # hardware encoder unavailable: fall back to software
        cmd[cmd.index("h264_videotoolbox")] = "libx264"
        i = cmd.index("-b:v"); cmd[i:i + 2] = ["-preset", "veryfast", "-crf", "20"]
        p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip()[-500:] or "ffmpeg failed")
    return out


# ---------- HTTP ----------
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send(self, code, body=b"", ctype="application/json", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def body_json(self):
        return json.loads(getattr(self, "_body", b"") or b"{}")

    def send_file(self, path, ctype, download_name=None):
        size = os.path.getsize(path); start, end = 0, size - 1
        rng = self.headers.get("Range"); code = 200
        m = re.match(r"bytes=(\d*)-(\d*)", rng or "")
        if m:
            if m.group(1):
                start = int(m.group(1)); end = int(m.group(2)) if m.group(2) else end
            else:
                start = size - int(m.group(2))
            end = min(end, size - 1); code = 206
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as f:
            f.seek(start); left = end - start + 1
            while left > 0:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        try:
            if path in ("/", "/index.html"):
                with open(os.path.join(ROOT, "index.html"), "rb") as f:
                    return self.send(200, f.read(), "text/html; charset=utf-8")
            if path == "/api/projects":
                out = []
                for pid in os.listdir(PROJECTS):
                    m = read_json(os.path.join(PROJECTS, pid, "meta.json"))
                    if m:
                        m["id"] = pid; m["job"] = JOBS.get(pid); out.append(m)
                out.sort(key=lambda m: m.get("created", 0), reverse=True)
                return self.send(200, out)
            m = re.fullmatch(r"/api/project/([a-z0-9-]+)", path)
            if m:
                d = pdir(m.group(1))
                meta = read_json(os.path.join(d, "meta.json"))
                if not meta:
                    return self.send(404, {"error": "not found"})
                return self.send(200, {"id": m.group(1), "meta": meta, "job": JOBS.get(m.group(1)),
                                       "transcript": read_json(os.path.join(d, "transcript.json")),
                                       "selection": read_json(os.path.join(d, "selection.json"))})
            m = re.fullmatch(r"/media/([a-z0-9-]+)/preview\.m4a", path)
            if m:
                return self.send_file(os.path.join(pdir(m.group(1)), "preview.m4a"), "audio/mp4")
            m = re.fullmatch(r"/download/([a-z0-9-]+)/([^/]+)", path)
            if m:
                f = os.path.join(pdir(m.group(1)), os.path.basename(m.group(2)))
                if os.path.isfile(f) and f.rsplit(".", 1)[-1] in ("m4a", "wav", "mp4"):
                    ct = {"m4a": "audio/mp4", "wav": "audio/wav", "mp4": "video/mp4"}[f.rsplit(".", 1)[-1]]
                    return self.send_file(f, ct, os.path.basename(f))
            return self.send(404, {"error": "not found"})
        except Exception as e:
            return self.send(500, {"error": str(e)})

    def do_POST(self):
        path = unquote(urlparse(self.path).path)
        if path != "/api/upload":   # always consume the body so keep-alive connections stay in sync
            self._body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            if path == "/api/upload":
                name = safe_name(unquote(self.headers.get("X-Filename", "media")))
                n = int(self.headers.get("Content-Length") or 0)
                pid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
                d = pdir(pid); os.makedirs(d)
                ext = os.path.splitext(name)[1].lower() or ".bin"
                src = "source" + ext
                with open(os.path.join(d, src), "wb") as f:
                    left = n
                    while left > 0:
                        chunk = self.rfile.read(min(1 << 20, left))
                        if not chunk:
                            break
                        f.write(chunk); left -= len(chunk)
                write_json(os.path.join(d, "meta.json"), {"name": name, "source": src, "created": time.time(),
                                                          "status": "processing"})
                JOBS[pid] = {"stage": "Queued", "progress": 0.0, "error": None}
                threading.Thread(target=run_job, args=(pid,), daemon=True).start()
                return self.send(200, {"id": pid})
            m = re.fullmatch(r"/api/project/([a-z0-9-]+)/selection", path)
            if m:
                sel = self.body_json().get("selection", [])
                write_json(os.path.join(pdir(m.group(1)), "selection.json"), sorted({int(i) for i in sel}))
                return self.send(200, {"ok": True})
            m = re.fullmatch(r"/api/project/([a-z0-9-]+)/rename", path)
            if m:
                d = pdir(m.group(1)); meta = read_json(os.path.join(d, "meta.json"))
                meta["name"] = safe_name(self.body_json().get("name") or meta["name"])
                write_json(os.path.join(d, "meta.json"), meta)
                return self.send(200, {"ok": True})
            m = re.fullmatch(r"/api/project/([a-z0-9-]+)/(retry|retranscribe)", path)
            if m:
                pid = m.group(1); d = pdir(pid); meta = read_json(os.path.join(d, "meta.json"))
                if m.group(2) == "retranscribe" and os.path.exists(os.path.join(d, "selection.json")):
                    shutil.copy(os.path.join(d, "selection.json"), os.path.join(d, "selection.before-retranscribe.json"))
                    shutil.copy(os.path.join(d, "transcript.json"), os.path.join(d, "transcript.before-retranscribe.json"))
                meta["status"] = "processing"; meta.pop("error", None); write_json(os.path.join(d, "meta.json"), meta)
                JOBS[pid] = {"stage": "Queued", "progress": 0.0, "error": None}
                threading.Thread(target=run_job, args=(pid,), daemon=True).start()
                return self.send(200, {"ok": True})
            m = re.fullmatch(r"/api/project/([a-z0-9-]+)/delete", path)
            if m:
                shutil.rmtree(pdir(m.group(1)), ignore_errors=True); JOBS.pop(m.group(1), None)
                return self.send(200, {"ok": True})
            m = re.fullmatch(r"/api/project/([a-z0-9-]+)/export", path)
            if m:
                b = self.body_json()
                clips = [(float(s), float(e)) for s, e in b.get("clips", []) if float(e) > float(s)]
                out = export(m.group(1), clips, b.get("kind", "m4a"))
                return self.send(200, {"url": f"/download/{m.group(1)}/{os.path.basename(out)}",
                                       "name": os.path.basename(out)})
            return self.send(404, {"error": "not found"})
        except Exception as e:
            return self.send(500, {"error": str(e)})


def main():
    # resume interrupted jobs
    for pid in os.listdir(PROJECTS):
        m = read_json(os.path.join(PROJECTS, pid, "meta.json"))
        if m and m.get("status") == "processing":
            JOBS[pid] = {"stage": "Queued", "progress": 0.0, "error": None}
            threading.Thread(target=run_job, args=(pid,), daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    url = f"http://127.0.0.1:{PORT}/"
    print(f"Clip Cutter is running at {url}  (close this window or press Ctrl+C to quit)")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
