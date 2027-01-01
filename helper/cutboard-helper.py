#!/usr/bin/env python3
"""
カットボード ローカルヘルパー

ブラウザは YouTube の映像ピクセルに触れない（クロスオリジン iframe / CORS）。
このヘルパーが動画を手元に落とし、localhost から配信することで、
カットボード側の解析をそのまま使えるようにする。

標準ライブラリのみ。追加インストールは yt-dlp だけ。

起動:  python cutboard-helper.py
停止:  Ctrl+C

API:
  GET  /health            稼働確認 + yt-dlp の有無
  POST /fetch  {url}      ダウンロード開始 -> job
  GET  /jobs              進行中・完了したジョブ一覧
  GET  /library           手元にある動画一覧
  DELETE /library/<id>    動画を削除
  GET  /media/<file>      動画本体（Range 対応）
"""

import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

# cutboard.html の APP_VER と揃える。食い違うと画面に警告が出る。
VERSION = "2027.01.01-4"

HOST = "127.0.0.1"
PORT = 8787
ROOT = Path(__file__).resolve().parent
MEDIA = ROOT / "media"
MEDIA.mkdir(exist_ok=True)
EXPORTS = ROOT / "exports"

# 解析にかけるので、H.264 の mp4 を最優先で取りに行く。
# WebCodecs + MP4Box の精密解析が効くのは mp4 コンテナのため。
FORMAT = (
    "bv*[ext=mp4][vcodec^=avc1][height<=1080]+ba[ext=m4a]/"
    "b[ext=mp4][vcodec^=avc1][height<=1080]/"
    "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b"
)

JOBS = {}
JOBS_LOCK = threading.Lock()


def find_ytdlp():
    """yt-dlp を探す。PATH / 同じフォルダの exe / python -m yt_dlp の順。"""
    exe = shutil.which("yt-dlp") or shutil.which("yt-dlp.exe")
    if exe:
        return [exe]
    for name in ("yt-dlp.exe", "yt-dlp"):
        local = ROOT / name
        if local.exists():
            return [str(local)]
    try:
        r = subprocess.run(
            [sys.executable, "-m", "yt_dlp", "--version"],
            capture_output=True, timeout=20,
        )
        if r.returncode == 0:
            return [sys.executable, "-m", "yt_dlp"]
    except Exception:
        pass
    return None


def ytdlp_version(cmd):
    try:
        r = subprocess.run(cmd + ["--version"], capture_output=True, text=True, timeout=20)
        return r.stdout.strip() or None
    except Exception:
        return None


def safe_name(s, fallback="video"):
    """ファイル名に使えない文字を落とす。"""
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s or "")
    s = s.strip(" .") or fallback
    return s[:120]


def sidecar_path(media_file: Path) -> Path:
    return media_file.with_suffix(media_file.suffix + ".json")


def write_sidecar(media_file: Path, info: dict):
    try:
        sidecar_path(media_file).write_text(
            json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    except Exception:
        pass


PROGRESS_RE = re.compile(r"\[download\]\s+([\d.]+)%")
DEST_RE = re.compile(r"\[(?:download|Merger)\]\s+(?:Destination:|Merging formats into)\s+\"?(.+?)\"?$")


UPDATE_CMD = '"%s" -m pip install -U yt-dlp' % sys.executable

# yt-dlp の生のエラーは原因が読み取りにくいので、よくある型に説明を付ける。
FAILURE_HINTS = [
    (("403", "forbidden", "nsig", "signature", "unable to download video data",
      "player response", "precondition check failed"),
     "yt-dlp が古い可能性が高いです。次を実行して更新してください:\n    " + UPDATE_CMD),
    (("sign in", "login required", "age", "confirm your age", "cookies"),
     "年齢制限またはログインが必要な動画の可能性があります。"),
    (("not available in your country", "geo", "region"),
     "地域制限で再生できない動画の可能性があります。"),
    (("private video", "members-only", "members only"),
     "非公開・メンバー限定の動画です。"),
    (("ffmpeg", "ffprobe"),
     "ffmpeg が必要です:  winget install --id Gyan.FFmpeg -e"),
    (("unable to resolve", "getaddrinfo", "connection", "timed out", "tunnel"),
     "ネットワークに届いていません。回線とプロキシ設定を確認してください。"),
]


def explain_failure(text):
    low = (text or "").lower()
    for keys, hint in FAILURE_HINTS:
        if any(k in low for k in keys):
            return "\n\n→ " + hint
    return ""


def run_download(job_id, url, cmd):
    """yt-dlp を回し、進捗を JOBS に書き戻す。"""

    def upd(**kw):
        with JOBS_LOCK:
            JOBS[job_id].update(kw)

    upd(status="starting", progress=0.0, message="情報を取得しています")

    out_tpl = str(MEDIA / "%(title).80B-%(id)s.%(ext)s")
    argv = cmd + [
        "--newline",
        "--no-playlist",
        "--no-part",
        "--restrict-filenames",
        "--no-color",
        "--merge-output-format", "mp4",
        "-f", FORMAT,
        "-o", out_tpl,
        "--print", "after_move:FINAL\t%(filepath)s\t%(id)s\t%(title)s\t%(duration)s\t%(webpage_url)s",
        url,
    ]

    final = None
    tail = []
    try:
        proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
    except Exception as e:
        upd(status="error", message="yt-dlp を起動できません: %s" % e)
        return

    with JOBS_LOCK:
        JOBS[job_id]["_proc"] = proc

    for line in proc.stdout:
        line = line.rstrip("\n")
        tail.append(line)
        if len(tail) > 40:
            tail.pop(0)

        if line.startswith("FINAL\t"):
            final = line.split("\t")
            continue

        m = PROGRESS_RE.search(line)
        if m:
            try:
                upd(status="downloading", progress=float(m.group(1)) / 100.0,
                    message="ダウンロード中")
            except ValueError:
                pass
            continue

        if "[Merger]" in line or "Merging formats" in line:
            upd(status="merging", message="映像と音声を結合しています")
        elif line.startswith("[info]"):
            upd(message="情報を取得しています")
        elif "has already been downloaded" in line:
            upd(message="すでに取得済みのファイルがあります")

    proc.wait()

    if proc.returncode != 0:
        why = "\n".join(l for l in tail if "ERROR" in l or "error" in l)[:500]
        upd(status="error", progress=0.0,
            message=(why or "ダウンロードに失敗しました（URL と回線を確認してください）")
                    + explain_failure(why))
        return

    if not final or len(final) < 3:
        upd(status="error", message="ダウンロードは終わりましたが、ファイルを特定できませんでした")
        return

    path = Path(final[1])
    if not path.exists():
        vid = final[2] if len(final) > 2 else ""
        cand = [
            c for c in MEDIA.iterdir()
            if c.is_file() and c.suffix != ".json" and vid and vid in c.name
        ]
        if not cand:
            upd(status="error", message="保存先のファイルが見つかりません")
            return
        path = cand[0]

    try:
        duration = float(final[4]) if len(final) > 4 and final[4] not in ("NA", "", "None") else 0.0
    except ValueError:
        duration = 0.0

    info = {
        "id": final[2] if len(final) > 2 else path.stem,
        "title": final[3] if len(final) > 3 else path.stem,
        "duration": duration,
        "source_url": final[5] if len(final) > 5 else url,
        "file": path.name,
        "size": path.stat().st_size,
        "added": time.time(),
    }
    write_sidecar(path, info)
    upd(status="done", progress=1.0, message="完了", media=library_entry(path))


def media_path(name: str):
    """media フォルダ内のファイルだけを返す。範囲外は None。"""
    try:
        target = (MEDIA / name).resolve()
    except Exception:
        return None
    if MEDIA.resolve() not in target.parents or not target.is_file():
        return None
    return target


def grab_frame(src: Path, t: float, width: int = 0):
    """指定時刻のフレームを JPEG で取り出す。width=0 なら元の解像度のまま。

    -ss を -i より前に置くとキーフレームまで高速シークしてから
    デコードするので、長い動画でも一瞬で返る。
    """
    ff = shutil.which("ffmpeg")
    if not ff:
        return None, "ffmpeg が見つかりません"
    cmd = [ff, "-v", "error", "-ss", "%.3f" % max(0.0, t), "-i", str(src),
           "-frames:v", "1"]
    if width and width > 0:
        cmd += ["-vf", "scale=%d:-2" % width]
    cmd += ["-q:v", "2", "-f", "image2", "-c:v", "mjpeg", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=90)
    except subprocess.TimeoutExpired:
        return None, "フレームの取り出しが時間切れになりました"
    if r.returncode != 0 or not r.stdout:
        return None, (r.stderr or b"").decode("utf-8", "replace")[:300] or "取り出しに失敗しました"
    return r.stdout, None


_FPS_CACHE = {}


def probe_fps(src: Path):
    """クリップの切り出し位置をフレーム幅で補正するために使う。"""
    key = str(src)
    if key in _FPS_CACHE:
        return _FPS_CACHE[key]
    fps = 0.0
    ffp = shutil.which("ffprobe")
    if ffp:
        try:
            r = subprocess.run(
                [ffp, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=avg_frame_rate", "-of", "csv=p=0", str(src)],
                capture_output=True, text=True, timeout=30)
            a, _, b = (r.stdout or "").strip().partition("/")
            if a and b and float(b):
                fps = float(a) / float(b)
        except Exception:
            fps = 0.0
    fps = fps if 1 <= fps <= 1000 else 30.0
    _FPS_CACHE[key] = fps
    return fps


def make_clip(src: Path, t: float, dur: float, pad: float = 0.0, audio: bool = True):
    """カットの区間を mp4 で切り出す。

    -c copy はキーフレーム境界でしか切れず、実測で尺が 2.0s 指定に対し
    2.21s になった（次のカットが 0.2 秒混入する）。観察用途では使えないので
    常に再エンコードする。

    また ffmpeg の -ss は指定時刻の「手前」のフレームを拾うため、カット頭を
    そのまま渡すと前のカットの最終フレームが 1 コマ入る。フレーム幅の 0.4 だけ
    内側にずらして回避する。
    """
    ff = shutil.which("ffmpeg")
    if not ff:
        return None, "ffmpeg が見つかりません"
    fps = probe_fps(src)
    fr = 1.0 / fps

    start = max(0.0, t - max(0.0, pad) + 0.4 * fr)
    length = dur + 2 * max(0.0, pad) - 0.8 * fr
    length = max(length, 1.5 * fr)
    if length > 600:
        return None, "区間が長すぎます（10分まで）"

    tmp = EXPORTS / ("_tmp_%s.mp4" % uuid.uuid4().hex[:10])
    tmp.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ff, "-v", "error", "-y", "-ss", "%.4f" % start, "-i", str(src),
           "-t", "%.4f" % length,
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
           "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
    cmd += (["-c:a", "aac", "-b:a", "192k"] if audio else ["-an"])
    cmd += [str(tmp)]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=600)
        if r.returncode != 0 or not tmp.exists():
            return None, (r.stderr or b"").decode("utf-8", "replace")[:300] or "切り出しに失敗しました"
        return tmp.read_bytes(), None
    except subprocess.TimeoutExpired:
        return None, "切り出しが時間切れになりました"
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def safe_dirname(s):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s or "").strip(" .")
    return (s or "export")[:80]


def run_clip_export(job_id, name, items, pad, audio):
    def upd(**kw):
        with JOBS_LOCK:
            JOBS[job_id].update(kw)

    out = EXPORTS / (safe_dirname(name) + "_clips")
    out.mkdir(parents=True, exist_ok=True)
    total = min(len(items), 500)
    done, failed = 0, []

    for n, it in enumerate(items[:total], 1):
        upd(status="working", progress=(n - 1) / total,
            message="%d / %d 本目を切り出し中" % (n, total))
        src = media_path(str(it.get("file") or ""))
        if not src:
            failed.append("%d: 動画が見つかりません" % n)
            continue
        try:
            t = float(it.get("t") or 0)
            d = float(it.get("dur") or 0)
        except (TypeError, ValueError):
            failed.append("%d: 時刻が不正です" % n)
            continue
        if d <= 0:
            failed.append("%d: 区間の長さが不正です" % n)
            continue
        data, err = make_clip(src, t, d, pad, audio)
        if err:
            failed.append("%d: %s" % (n, err[:80]))
            continue
        stem = safe_dirname(it.get("label") or src.stem)[:60]
        try:
            (out / ("%03d_%s_%07.2fs.mp4" % (n, stem, t))).write_bytes(data)
            done += 1
        except Exception as e:
            failed.append("%d: %s" % (n, e))

    msg = "%d本を保存しました： %s" % (done, out)
    if failed:
        msg += "（%d本失敗）\n" % len(failed) + "\n".join(failed[:3])
    upd(status="done" if done else "error", progress=1.0, message=msg, dir=str(out))


def library_entry(path: Path):
    info = {}
    sc = sidecar_path(path)
    if sc.exists():
        try:
            info = json.loads(sc.read_text(encoding="utf-8"))
        except Exception:
            info = {}
    st = path.stat()
    return {
        "id": info.get("id") or path.stem,
        "title": info.get("title") or path.stem,
        "file": path.name,
        # コマ送りの刻み幅に使う。probe_fps は結果を覚えるので毎回は測らない。
        "fps": round(probe_fps(path), 4),
        "url": "http://%s:%d/media/%s" % (HOST, PORT, quote(path.name)),
        "size": st.st_size,
        "duration": info.get("duration") or 0,
        "source_url": info.get("source_url") or "",
        "added": info.get("added") or st.st_mtime,
    }


def library():
    out = []
    for p in sorted(MEDIA.iterdir()):
        if p.is_file() and p.suffix.lower() in (".mp4", ".webm", ".mkv", ".mov", ".m4v"):
            out.append(library_entry(p))
    out.sort(key=lambda e: e["added"], reverse=True)
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "CutboardHelper/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if "/media/" not in (self.path or ""):
            sys.stderr.write("  %s\n" % (fmt % args))

    # ---- helpers ----
    def cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Range")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Expose-Headers", "Content-Range, Content-Length, Accept-Ranges")

    def reply(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---- routes ----
    def do_GET(self):
        route = urlparse(self.path).path

        if route == "/health":
            cmd = find_ytdlp()
            return self.reply({
                "ok": True,
                "version": VERSION,
                "ytdlp": bool(cmd),
                "ytdlp_version": ytdlp_version(cmd) if cmd else None,
                "media_dir": str(MEDIA),
                "count": len(library()),
            })

        if route == "/jobs":
            with JOBS_LOCK:
                jobs = [
                    {k: v for k, v in j.items() if not k.startswith("_")}
                    for j in JOBS.values()
                ]
            jobs.sort(key=lambda j: j.get("created", 0), reverse=True)
            return self.reply({"jobs": jobs[:50]})

        if route == "/library":
            return self.reply({"items": library()})

        if route == "/frame":
            return self.serve_frame(parse_qs(urlparse(self.path).query))

        if route == "/clip":
            return self.serve_clip(parse_qs(urlparse(self.path).query))

        if route.startswith("/media/"):
            return self.serve_media(unquote(route[len("/media/"):]))

        if route == "/":
            return self.reply({"ok": True, "hint": "カットボードから利用してください"})

        return self.reply({"error": "not found"}, 404)

    def do_POST(self):
        route = urlparse(self.path).path
        try:
            n = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self.reply({"error": "リクエストを解釈できません"}, 400)

        if route == "/fetch":
            url = (payload.get("url") or "").strip()
            if not re.match(r"^https?://", url):
                return self.reply({"error": "http(s) の URL を入れてください"}, 400)

            cmd = find_ytdlp()
            if not cmd:
                return self.reply({
                    "error": "yt-dlp が見つかりません。`pip install yt-dlp` で入れるか、"
                             "yt-dlp.exe をこのヘルパーと同じフォルダに置いてください"
                }, 503)

            job_id = uuid.uuid4().hex[:12]
            with JOBS_LOCK:
                JOBS[job_id] = {
                    "id": job_id, "url": url, "status": "queued",
                    "progress": 0.0, "message": "待機中", "created": time.time(),
                }
            threading.Thread(
                target=run_download, args=(job_id, url, cmd), daemon=True
            ).start()
            return self.reply({"job": job_id})

        if route == "/export_clips":
            """再エンコードするので時間がかかる。ダウンロードと同じジョブ機構に乗せ、
               画面に進捗を出す。"""
            items = payload.get("items") or []
            if not isinstance(items, list) or not items:
                return self.reply({"error": "書き出す対象がありません"}, 400)
            name = payload.get("name") or "export"
            pad = float(payload.get("pad") or 0)
            audio = payload.get("audio") is not False

            job_id = uuid.uuid4().hex[:12]
            with JOBS_LOCK:
                JOBS[job_id] = {
                    "id": job_id, "url": "クリップ書き出し：" + name, "status": "queued",
                    "progress": 0.0, "message": "待機中", "created": time.time(),
                }
            threading.Thread(target=run_clip_export,
                             args=(job_id, name, items, pad, audio), daemon=True).start()
            return self.reply({"job": job_id})

        if route == "/export":
            """フォルダ分をまとめて書き出す。ブラウザの保存ダイアログを
               何十回も出さずに済むよう、ヘルパーが直接ファイルへ書く。"""
            items = payload.get("items") or []
            if not isinstance(items, list) or not items:
                return self.reply({"error": "書き出す対象がありません"}, 400)
            width = int(payload.get("width") or 0)
            out = EXPORTS / safe_dirname(payload.get("name") or "export")
            out.mkdir(parents=True, exist_ok=True)

            done, failed = [], []
            for n, it in enumerate(items[:2000], 1):
                src = media_path(str(it.get("file") or ""))
                if not src:
                    failed.append({"i": n, "why": "動画が見つかりません"})
                    continue
                try:
                    t = float(it.get("t") or 0)
                except (TypeError, ValueError):
                    failed.append({"i": n, "why": "時刻が不正です"})
                    continue
                data, err = grab_frame(src, t, width)
                if err:
                    failed.append({"i": n, "why": err})
                    continue
                stem = safe_dirname(it.get("label") or src.stem)[:60]
                fp = out / ("%03d_%s_%07.2fs.jpg" % (n, stem, t))
                try:
                    fp.write_bytes(data)
                    done.append(fp.name)
                except Exception as e:
                    failed.append({"i": n, "why": str(e)})

            return self.reply({
                "dir": str(out), "saved": len(done),
                "failed": len(failed), "errors": failed[:5],
            })

        return self.reply({"error": "not found"}, 404)

    def do_DELETE(self):
        route = urlparse(self.path).path
        if route.startswith("/library/"):
            name = unquote(route[len("/library/"):])
            target = (MEDIA / name).resolve()
            if MEDIA.resolve() not in target.parents or not target.exists():
                return self.reply({"error": "not found"}, 404)
            try:
                target.unlink()
                sc = sidecar_path(target)
                if sc.exists():
                    sc.unlink()
            except Exception as e:
                return self.reply({"error": str(e)}, 500)
            return self.reply({"ok": True})
        return self.reply({"error": "not found"}, 404)

    # ---- frame grab ----
    def serve_frame(self, q):
        """元動画の解像度のまま 1 フレームを JPEG で返す。"""
        name = (q.get("file") or [""])[0]
        try:
            t = float((q.get("t") or ["0"])[0])
            width = int((q.get("w") or ["0"])[0])
        except ValueError:
            return self.reply({"error": "t と w は数値で指定してください"}, 400)

        src = media_path(name)
        if not src:
            return self.reply({"error": "動画が見つかりません"}, 404)

        data, err = grab_frame(src, t, width)
        if err:
            return self.reply({"error": err}, 500)

        self.send_response(200)
        self.cors()
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def serve_clip(self, q):
        """カットの区間を mp4 で返す。"""
        name = (q.get("file") or [""])[0]
        try:
            t = float((q.get("t") or ["0"])[0])
            d = float((q.get("d") or ["0"])[0])
            pad = float((q.get("pad") or ["0"])[0])
            audio = (q.get("audio") or ["1"])[0] != "0"
        except ValueError:
            return self.reply({"error": "t / d / pad は数値で指定してください"}, 400)
        if d <= 0:
            return self.reply({"error": "区間の長さが不正です"}, 400)

        src = media_path(name)
        if not src:
            return self.reply({"error": "動画が見つかりません"}, 404)

        data, err = make_clip(src, t, d, pad, audio)
        if err:
            return self.reply({"error": err}, 500)

        self.send_response(200)
        self.cors()
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ---- media with Range ----
    def serve_media(self, name):
        """Range 対応。これがないと <video> のシークが効かない。"""
        target = (MEDIA / name).resolve()
        try:
            if MEDIA.resolve() not in target.parents or not target.is_file():
                return self.reply({"error": "not found"}, 404)
        except Exception:
            return self.reply({"error": "not found"}, 404)

        size = target.stat().st_size
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        partial = False

        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
            if m:
                g1, g2 = m.group(1), m.group(2)
                if g1 == "" and g2:                 # bytes=-500 (末尾から)
                    start = max(0, size - int(g2))
                else:
                    start = int(g1 or 0)
                    if g2:
                        end = min(int(g2), size - 1)
                if start > end or start >= size:
                    self.send_response(416)
                    self.cors()
                    self.send_header("Content-Range", "bytes */%d" % size)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                partial = True

        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.cors()
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if partial:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()

        if self.command == "HEAD":
            return
        try:
            with target.open("rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(256 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass  # ブラウザがシークで接続を切るのは正常

    def do_HEAD(self):
        route = urlparse(self.path).path
        if route.startswith("/media/"):
            return self.serve_media(unquote(route[len("/media/"):]))
        self.send_response(200)
        self.cors()
        self.send_header("Content-Length", "0")
        self.end_headers()


def main():
    cmd = find_ytdlp()
    print("カットボード ローカルヘルパー  版 %s" % VERSION)
    print("  保存先 : %s" % MEDIA)
    if cmd:
        print("  yt-dlp : %s (%s)" % (" ".join(cmd), ytdlp_version(cmd) or "?"))
    else:
        print("  yt-dlp : 見つかりません")
        print("           `pip install yt-dlp` で入れるか、yt-dlp.exe をこのフォルダに置いてください")
    print("  待受   : http://%s:%d" % (HOST, PORT))
    print("  終了   : Ctrl+C")
    print()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n停止しました")
        srv.shutdown()


if __name__ == "__main__":
    main()
