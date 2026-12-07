#!/usr/bin/env python3
"""
CCTV-AI — face recognition prototype (known / SCONOSCIUTO)
Lightweight, portable stack (runs identically on a PC and on a Raspberry Pi 4):
  OpenCV YuNet (face detection) + SFace (recognition).

Usage:
  python cctv.py enroll --name Mario       # enroll a known face from the webcam
  python cctv.py watch                     # live surveillance: green=known, red=SCONOSCIUTO
  python cctv.py list                      # list the enrolled faces
  python cctv.py selftest                  # windowless test run (for verification)

Keys in 'watch'/'enroll':  SPACE=capture (enroll)   q/ESC=quit
"""
import argparse, os, pickle, sys, time, threading, json, uuid, glob, subprocess, shutil
import urllib.request, urllib.parse
import numpy as np
import cv2

BASE = os.path.dirname(os.path.abspath(__file__))
MODELS = os.path.join(BASE, "models")
YUNET = os.path.join(MODELS, "face_detection_yunet_2023mar.onnx")
SFACE = os.path.join(MODELS, "face_recognition_sface_2021dec.onnx")
NANODET = os.path.join(MODELS, "object_detection_nanodet_2022nov.onnx")
DB_PATH = os.path.join(BASE, "faces_db.pkl")

# Working folders (shared with hal.py, the WhatsApp bot)
STATE_DIR = os.path.join(BASE, "state")      # state, mode, recent alarms
QUEUE_DIR = os.path.join(BASE, "queue")      # requests from the bot (photo, enroll face)
EVENTS_DIR = os.path.join(BASE, "events")    # event photos/videos, per day
DIARY_DIR = os.path.join(BASE, "diary")      # daily diary (jsonl)
REC_DIR = os.path.join(BASE, "rec")          # continuous recording (cctv-rec.service)
STATUS_FILE = os.path.join(STATE_DIR, "status.json")
MODE_FILE = os.path.join(STATE_DIR, "mode.json")
ALERTS_FILE = os.path.join(STATE_DIR, "alerts.json")


def cfg(name, default):
    """Setting from cctv.env (variable CCTV_<NAME>), cast to the type of the default."""
    v = os.environ.get("CCTV_" + name)
    if v is None or v.strip() == "":
        return default
    try:
        return type(default)(v.strip())
    except ValueError:
        return default


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {} if default is None else default


def write_json(path, data):
    """Atomic write (no half-written file on power loss or while the other process reads)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def get_mode():
    """{'armed': bool, 'pause_until': epoch}. 'armed' = nobody home: alarm for anyone."""
    m = read_json(MODE_FILE)
    return {"armed": bool(m.get("armed", False)), "pause_until": float(m.get("pause_until", 0) or 0)}


def is_paused(now=None):
    return (now or time.time()) < get_mode()["pause_until"]


def is_night(now=None):
    """Night window from CCTV_NIGHT (e.g. '23-6' = from 23:00 to 06:00)."""
    try:
        a, b = (int(x) for x in cfg("NIGHT", "23-6").split("-"))
    except ValueError:
        a, b = 23, 6
    h = time.localtime(now or time.time()).tm_hour
    return (h >= a or h < b) if a > b else (a <= h < b)


def diary_log(ev, **kw):
    """Append a line to the day's diary: diary/YYYY-MM-DD.jsonl"""
    now = time.time()
    rec = {"t": round(now, 1), "h": time.strftime("%H:%M:%S", time.localtime(now)), "ev": ev}
    rec.update(kw)
    os.makedirs(DIARY_DIR, exist_ok=True)
    with open(os.path.join(DIARY_DIR, time.strftime("%Y-%m-%d", time.localtime(now)) + ".jsonl"), "a",
              encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def read_diary(day):
    """day = 'YYYY-MM-DD' -> list of events."""
    out = []
    p = os.path.join(DIARY_DIR, day + ".jsonl")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


# ---------------- recording and video clips ----------------

def _rec_segments(t0, t1):
    """Recorded segments (start_epoch, path) that may cover [t0, t1], sorted."""
    days = {time.strftime("%Y-%m-%d", time.localtime(t)) for t in (t0 - 60, t0, t1, t1 + 60)}
    segs = []
    for d in days:
        for p in glob.glob(os.path.join(REC_DIR, d, "*.mp4")):
            try:
                st = time.mktime(time.strptime(d + " " + os.path.basename(p)[:-4], "%Y-%m-%d %H-%M-%S"))
            except ValueError:
                continue
            if t0 - 120 <= st <= t1 + 120:
                segs.append((st, p))
    return sorted(segs)


def make_clip(t0, t1, out, max_wait=60, width=1280):
    """Create an mp4 video (720p, H.264) of the interval [t0, t1] from the continuous recording.
    Waits (up to max_wait s) for the segment containing t1 to be closed. Returns the path or None."""
    deadline = time.time() + max_wait
    while True:
        segs = _rec_segments(t0, t1)
        if any(st > t1 for st, _ in segs) or time.time() > deadline:
            break
        time.sleep(2)
    use = []
    for i, (st, p) in enumerate(segs):
        if i + 1 >= len(segs):
            break  # last segment: still being written, not readable
        nxt = segs[i + 1][0]
        if st < t1 and nxt > t0:
            use.append((st, p))
    if not use:
        return None
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    lst = out + ".txt"
    with open(lst, "w") as f:
        for _, p in use:
            f.write(f"file '{p}'\n")
    off = max(0.0, t0 - use[0][0])
    dur = max(3.0, t1 - max(t0, use[0][0]))
    cmd = ["nice", "-n", "10", "ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
           "-i", lst, "-ss", f"{off:.1f}", "-t", f"{dur:.1f}", "-vf", f"scale={width}:-2",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "27", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "48k", "-movflags", "+faststart", out]
    try:
        subprocess.run(cmd, timeout=180, capture_output=True)
    except Exception as ex:
        print(f"[clip] errore ffmpeg: {ex}", flush=True)
    finally:
        try:
            os.remove(lst)
        except OSError:
            pass
    return out if os.path.exists(out) and os.path.getsize(out) > 1000 else None

# SFace: same identity if cosine >= ~0.363. Raised slightly to be safe.
COSINE_THRESHOLD = 0.38
CAM_W, CAM_H = 1280, 720


class StreamReader:
    """Network stream reader (RTSP/HTTP) designed to run 24/7:
    - a thread reads continuously and keeps ONLY the latest frame (no lag
      builds up when recognition is slower than 15 fps);
    - if the stream drops (camera reboot, Wi-Fi) it reconnects by itself."""

    def __init__(self, url):
        os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|stimeout;8000000")
        self.url = url
        self.frame, self.seq, self.stop = None, 0, False
        self.cond = threading.Condition()
        self.connected = False
        self.t = threading.Thread(target=self._loop, daemon=True)
        self.t.start()

    STALL_SECS = 10        # no frames for longer than this -> reconnect
    OFFLINE_ALERT_SECS = 300  # camera unreachable for 5 min -> alert

    def _open(self):
        params = []
        for name, ms in (("CAP_PROP_OPEN_TIMEOUT_MSEC", 10000), ("CAP_PROP_READ_TIMEOUT_MSEC", 8000)):
            if hasattr(cv2, name):
                params += [getattr(cv2, name), ms]
        try:
            return cv2.VideoCapture(self.url, cv2.CAP_FFMPEG, params) if params else cv2.VideoCapture(self.url, cv2.CAP_FFMPEG)
        except Exception:
            return cv2.VideoCapture(self.url, cv2.CAP_FFMPEG)

    def _check_offline(self, lost_since, warned):
        """Alert (once) if the camera stays unreachable for too long."""
        if not warned and lost_since is not None and time.time() - lost_since >= self.OFFLINE_ALERT_SECS:
            msg = (f"📷❌ CCTV: la camera non trasmette da {int((time.time() - lost_since) // 60)} minuti "
                   f"({time.strftime('%d/%m %H:%M')}). Staccata, senza corrente o senza Wi-Fi?")
            print("!! " + msg, flush=True)
            try:
                tech_notify(msg)
            except Exception:
                pass
            return True
        return warned

    def _loop(self):
        delay = 2
        lost_since, warned = None, False
        while not self.stop:
            cap = self._open()
            if not cap.isOpened():
                cap.release()
                if lost_since is None:
                    lost_since = time.time()
                warned = self._check_offline(lost_since, warned)
                print(f"[stream] connessione fallita, riprovo tra {delay}s", flush=True)
                time.sleep(delay); delay = min(delay * 2, 30)
                continue
            if not self.connected:
                print("[stream] connesso alla camera", flush=True)
            if warned:
                try:
                    tech_notify(f"📷✅ CCTV: la camera è di nuovo online ({time.strftime('%d/%m %H:%M')}).")
                except Exception:
                    pass
            self.connected, delay, lost_since, warned = True, 2, None, False
            last_ok = time.time()
            while not self.stop:
                ok, fr = cap.read()
                if not ok or fr is None:
                    if time.time() - last_ok > self.STALL_SECS:
                        break
                    time.sleep(0.05)
                    continue
                last_ok = time.time()
                with self.cond:
                    self.frame, self.seq = fr, self.seq + 1
                    self.cond.notify_all()
            cap.release()
            self.connected = False
            if lost_since is None:
                lost_since = last_ok
            if not self.stop:
                print("[stream] stream interrotto, mi riconnetto...", flush=True)
                time.sleep(2)

    def read(self, timeout=10.0):
        with self.cond:
            last = getattr(self, "_last_seq", 0)
            if not self.cond.wait_for(lambda: self.seq != last or self.stop, timeout=timeout):
                return False, None
            self._last_seq = self.seq
            return True, self.frame.copy()

    def isOpened(self):
        return True

    def release(self):
        self.stop = True


def resolve_source(args):
    """--source (URL or index) > CCTV_SOURCE variable > --index."""
    src = getattr(args, "source", None) or os.environ.get("CCTV_SOURCE") or None
    if src is None:
        return getattr(args, "index", 0)
    return int(src) if str(src).isdigit() else src


def is_stream(src):
    return isinstance(src, str) and "://" in src


def open_camera(source=0):
    if is_stream(source):
        r = StreamReader(source)
        ok, _ = r.read(timeout=30)
        if not ok:
            print("[stream] ATTENZIONE: nessun frame dalla camera nei primi 30s (continuo a riprovare)", flush=True)
        return r
    backend = cv2.CAP_DSHOW if sys.platform.startswith("win") else cv2.CAP_ANY
    cap = cv2.VideoCapture(source, backend)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, CAM_W)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, CAM_H)
    if not cap.isOpened():
        raise RuntimeError(f"Impossibile aprire la webcam (indice {source}).")
    return cap


# ---------------- Telegram alarms ----------------

def telegram_send(text, jpeg_bytes=None):
    """Send a message (with optional photo) via the Bot API. Token/chat from env:
    CCTV_TG_TOKEN, CCTV_TG_CHAT. If missing, does nothing ('dormant' alarm)."""
    token, chat = os.environ.get("CCTV_TG_TOKEN", "").strip(), os.environ.get("CCTV_TG_CHAT", "").strip()
    if not token or not chat:
        return False
    try:
        if jpeg_bytes is None:
            data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
            req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
        else:
            boundary = uuid.uuid4().hex
            parts = []
            for k, v in (("chat_id", chat), ("caption", text)):
                parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
            parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="alert.jpg"\r\n'
                          f'Content-Type: image/jpeg\r\n\r\n').encode() + jpeg_bytes + b"\r\n")
            parts.append(f"--{boundary}--\r\n".encode())
            req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendPhoto", data=b"".join(parts),
                                         headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode()).get("ok", False)
    except Exception as ex:
        print(f"[telegram] invio fallito: {ex}", flush=True)
        return False


# ---------------- WhatsApp alarms (OpenWA self-hosted on the Pi) ----------------

def _wa_cfg():
    url = os.environ.get("CCTV_WA_URL", "http://127.0.0.1:2785/api").strip().rstrip("/")
    key = os.environ.get("CCTV_WA_KEY", "").strip()
    sess = os.environ.get("CCTV_WA_SESSION", "").strip()
    chats = [c.strip() for c in os.environ.get("CCTV_WA_CHAT", "").split(",") if c.strip()]
    return url, key, sess, chats


def _msg_ids(obj):
    """Extract the WhatsApp message ids from the OpenWA response (undocumented format: search everywhere)."""
    ids = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and k in ("waMessageId", "messageId", "id", "_serialized"):
                ids.append(v)
            elif isinstance(v, (dict, list)):
                ids += _msg_ids(v)
    elif isinstance(obj, list):
        for v in obj:
            ids += _msg_ids(v)
    return ids


OUTBOX_DIR = os.path.join(STATE_DIR, "outbox")


def outbox_put(chat, text, jpeg_bytes=None, video_path=None):
    """Undelivered message (internet/WhatsApp down): save it, hal.py resends it as soon as possible."""
    os.makedirs(OUTBOX_DIR, exist_ok=True)
    oid = f"{time.time():.3f}-{uuid.uuid4().hex[:6]}"
    item = {"t": time.time(), "chat": chat, "text": text, "jpg": None, "video": video_path}
    if jpeg_bytes is not None:
        item["jpg"] = os.path.join(OUTBOX_DIR, oid + ".jpg")
        with open(item["jpg"], "wb") as f:
            f.write(jpeg_bytes)
    write_json(os.path.join(OUTBOX_DIR, oid + ".json"), item)
    print(f"[whatsapp] messaggio messo in coda: verra' rispedito appena WhatsApp risponde", flush=True)


def whatsapp_send(text, jpeg_bytes=None, video_path=None, chats=None, outbox=False):
    """Send text, photo+caption or video+caption via OpenWA to the chatIds in CCTV_WA_CHAT
    (or to 'chats'). Env: CCTV_WA_URL, CCTV_WA_KEY, CCTV_WA_SESSION, CCTV_WA_CHAT.
    outbox=True: if sending fails the message is queued (alarms must not get lost).
    Returns the list of ids of the sent messages (empty = nothing sent)."""
    import base64
    url, key, sess, all_chats = _wa_cfg()
    chats = chats or all_chats
    if not (key and sess and chats):
        return []
    media = None
    if video_path:
        data = open(video_path, "rb").read()
        if len(data) > 15 * 1024 * 1024:
            print(f"[whatsapp] video troppo grande ({len(data) // 1048576} MB), non inviato", flush=True)
            return []
        media = ("send-video", data, "video/mp4")
    elif jpeg_bytes is not None:
        media = ("send-image", jpeg_bytes, "image/jpeg")
    ids = []
    for chat in chats:
        if media is None:
            ep, body = "send-text", {"chatId": chat, "text": text}
        else:
            ep, body = media[0], {"chatId": chat, "base64": base64.b64encode(media[1]).decode(),
                                  "mimetype": media[2], "caption": text[:1024]}
        req = urllib.request.Request(f"{url}/sessions/{sess}/messages/{ep}", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "X-API-Key": key})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
            try:
                got = _msg_ids(json.loads(raw or b"{}"))
            except ValueError:
                got = []
            ids += got or ["ok"]
        except Exception as ex:
            print(f"[whatsapp] invio {ep} a {chat} fallito: {ex}", flush=True)
            if outbox:
                outbox_put(chat, text, jpeg_bytes, video_path)
    return ids


POLL_NEW = "🆕 Persona nuova"
POLL_IGNORE = "🤷 Non lo so"


def whatsapp_poll(question, options, chats=None):
    """WhatsApp poll = tappable 'buttons' (real buttons no longer work on regular numbers).
    Single choice. Returns the message ids; votes reach hal.py via webhook."""
    url, key, sess, all_chats = _wa_cfg()
    chats = chats or all_chats
    ids = []
    if not (key and sess and chats):
        return ids
    for chat in chats:
        body = {"chatId": chat, "name": question[:255], "options": [o[:100] for o in options][:12],
                "allowMultipleAnswers": False}
        req = urllib.request.Request(f"{url}/sessions/{sess}/messages/send-poll", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "X-API-Key": key})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                ids += _msg_ids(json.loads(r.read() or b"{}")) or ["ok"]
        except Exception as ex:
            print(f"[whatsapp] sondaggio a {chat} fallito: {ex}", flush=True)
    return ids


def tech_notify(text, jpeg_bytes=None):
    """Technical alert (camera covered/moved/offline...). By default it does NOT go to the family group
    (2026-12-07: the family wants only unknown faces there) but by email to the administrator,
    via watchdog.py's mail settings. CCTV_ALERT_TECH=1 sends it to the group as before."""
    print("[tecnico] " + text.replace(chr(10), " "), flush=True)
    if cfg("ALERT_TECH", 0):
        notify(text, jpeg_bytes)
        return

    def mail():
        try:
            import watchdog as wd  # local watchdog.py (same folder), not the PyPI package
            wd.send_mail("HAL 9000: " + text.split(chr(10))[0][:90], text)
        except Exception as ex:
            print(f"[tecnico] email non inviata: {ex}", flush=True)
    threading.Thread(target=mail, daemon=True).start()


def notify(text, jpeg_bytes=None):
    """Send the alert on all configured channels (Telegram and/or WhatsApp), in the background.
    On WhatsApp, if sending fails, the message stays queued and is resent."""
    threading.Thread(target=telegram_send, args=(text, jpeg_bytes), daemon=True).start()
    threading.Thread(target=whatsapp_send, args=(text, jpeg_bytes), kwargs={"outbox": True}, daemon=True).start()


def make_detector(score=0.9):
    d = cv2.FaceDetectorYN.create(YUNET, "", (320, 320),
                                  score_threshold=score, nms_threshold=0.3, top_k=5000)
    return d


class PersonDetector:
    """PERSON detector (even from behind / without a visible face): NanoDet-Plus 416 from OpenCV Zoo
    (COCO, Apache-2.0). Only class 0 = 'person' is used. ~0.1 s per frame on the Pi 4."""
    SIZE, STRIDES, REG_MAX = 416, (8, 16, 32, 64), 7

    def __init__(self, conf=0.5):
        self.net = cv2.dnn.readNet(NANODET)
        self.conf = conf
        self.project = np.arange(self.REG_MAX + 1, dtype=np.float32)
        self.mean = np.array([103.53, 116.28, 123.675], np.float32).reshape(1, 1, 3)
        self.std = np.array([57.375, 57.12, 58.395], np.float32).reshape(1, 1, 3)
        self.anchors = {}
        for s in self.STRIDES:
            n = int(self.SIZE / s)
            xv, yv = np.meshgrid(np.arange(n) * s, np.arange(n) * s)
            self.anchors[n * n] = (s, np.column_stack((xv.flatten() + 0.5 * (s - 1), yv.flatten() + 0.5 * (s - 1))))
        self.outnames = self.net.getUnconnectedOutLayersNames()

    def detect(self, frame):
        """Return a list of (x, y, w, h, conf) in frame coordinates."""
        h, w = frame.shape[:2]
        sc = self.SIZE / max(h, w)
        nw, nh = int(w * sc), int(h * sc)
        img = cv2.resize(frame, (nw, nh), interpolation=cv2.INTER_AREA)
        top, left = (self.SIZE - nh) // 2, (self.SIZE - nw) // 2
        img = cv2.copyMakeBorder(img, top, self.SIZE - nh - top, left, self.SIZE - nw - left,
                                 cv2.BORDER_CONSTANT, value=0)
        self.net.setInput(cv2.dnn.blobFromImage((img.astype(np.float32) - self.mean) / self.std))
        outs = self.net.forward(self.outnames)
        cls_by_n, box_by_n = {}, {}
        for o in outs:  # split by shape: 80 columns = classes, 32 = box
            o = o.reshape(-1, o.shape[-1])
            (cls_by_n if o.shape[1] == 80 else box_by_n)[o.shape[0]] = o
        boxes, scores = [], []
        for n, (s, anc) in self.anchors.items():
            if n not in cls_by_n or n not in box_by_n:
                continue
            sc_p = cls_by_n[n][:, 0]
            keep = sc_p >= self.conf
            if not keep.any():
                continue
            bp = box_by_n[n][keep].reshape(-1, self.REG_MAX + 1)
            e = np.exp(bp - bp.max(axis=1, keepdims=True))
            d = ((e / e.sum(axis=1, keepdims=True)) @ self.project).reshape(-1, 4) * s
            a = anc[keep]
            boxes.append(np.column_stack([a[:, 0] - d[:, 0], a[:, 1] - d[:, 1], a[:, 0] + d[:, 2], a[:, 1] + d[:, 3]]))
            scores.append(sc_p[keep])
        if not boxes:
            return []
        b, c = np.concatenate(boxes), np.concatenate(scores)
        wh = b.copy(); wh[:, 2:] -= wh[:, :2]
        idx = cv2.dnn.NMSBoxes(wh.tolist(), c.tolist(), self.conf, 0.6)
        res = []
        for i in np.array(idx).flatten():
            x1, y1, x2, y2 = b[i]
            x1, x2 = (np.clip([x1, x2], left, left + nw) - left) / sc
            y1, y2 = (np.clip([y1, y2], top, top + nh) - top) / sc
            if x2 - x1 > 4 and y2 - y1 > 4:
                res.append((int(x1), int(y1), int(x2 - x1), int(y2 - y1), float(c[i])))
        return res


def detect_best_rot(detector, img, min_size=100, min_conf=0.7, rotations=1):
    """Detect the face in the photo, picking the LARGEST one that passes the thresholds.
    rotations=1 (default): original orientation only — phone photos are
    already upright, and trying 90/180/270 makes spurious faces (nose/mouth) get "invented" in
    upside-down images. Raise to 4 only if you know the photos are rotated.
    Multi-scale + border: in close-up selfies the face fills the photo (or is cut off
    at the edges) and YuNet misses it; so the downscaled image and one with a
    margin around it are also tried, keeping the most confident detection.
    Returns (image, face_row, conf) or None."""
    best = None
    for k in range(rotations):
        base = np.ascontiguousarray(np.rot90(img, k)) if k else img
        h0, w0 = base.shape[:2]
        for target in (None, 960, 640, 420):
            if target is None:
                im = base
            else:
                s = target / max(h0, w0)
                if s >= 1:
                    continue
                im = cv2.resize(base, (int(w0 * s), int(h0 * s)), interpolation=cv2.INTER_AREA)
            for pad in (0.0, 0.25):
                cand = im
                if pad:
                    p = int(max(im.shape[:2]) * pad)
                    cand = cv2.copyMakeBorder(im, p, p, p, p, cv2.BORDER_CONSTANT, value=(0, 0, 0))
                for f in detect_faces(detector, cand):
                    fw, fh, conf = int(f[2]), int(f[3]), float(f[-1])
                    if fw >= min_size and fh >= min_size and conf >= min_conf:
                        if best is None or conf > best[2]:
                            best = (cand, f, conf)
        if best is not None:
            return best
    return None


def make_recognizer():
    return cv2.FaceRecognizerSF.create(SFACE, "")


def detect_faces(detector, frame):
    h, w = frame.shape[:2]
    detector.setInputSize((w, h))
    _, faces = detector.detect(frame)
    return faces if faces is not None else np.empty((0, 15), dtype=np.float32)


def match_track(tracks, x, y, w, h, now, used, max_gap=1.0):
    """Very small face tracker: link a face to the nearest face seen at almost the same place
    less than max_gap s ago, so the same person keeps one track id while the head turns.
    Two faces in the same frame never share a track."""
    cx, cy = x + w / 2.0, y + h / 2.0
    best, best_d = None, None
    for tr in tracks:
        if tr["id"] in used or now - tr["t"] > max_gap:
            continue
        d = ((tr["cx"] - cx) ** 2 + (tr["cy"] - cy) ** 2) ** 0.5
        if d <= 0.8 * max(w, tr["w"]) and (best_d is None or d < best_d):
            best, best_d = tr, d
    if best is None:
        best = {"id": (max((t["id"] for t in tracks), default=0) + 1), "known_t": -1e9}
        tracks.append(best)
    best.update(cx=cx, cy=cy, w=float(w), t=now)
    used.add(best["id"])
    tracks[:] = [t for t in tracks if now - t["t"] <= 10.0]
    return best


def embed(recognizer, frame, face_row):
    aligned = recognizer.alignCrop(frame, face_row)
    feat = recognizer.feature(aligned)
    return feat.copy()


def load_db(path=DB_PATH):
    """name -> list[np.ndarray (1x128) float32]. Also accepts the portable format
    (lists of floats), so the DB moves between PC and Pi without depending on the numpy version."""
    if os.path.exists(path):
        with open(path, "rb") as f:
            raw = pickle.load(f)
        return {name: [np.asarray(v, dtype=np.float32).reshape(1, -1) for v in feats]
                for name, feats in raw.items()}
    return {}


def save_db(db, path=DB_PATH):
    portable = {name: [np.asarray(v, dtype=np.float32).ravel().tolist() for v in feats]
                for name, feats in db.items()}
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        pickle.dump(portable, f, protocol=4)
    os.replace(tmp, path)  # atomic write: no corrupted DB on power loss


def best_match(recognizer, feat, db):
    """Return (name, score) of the best match, or (None, best_score)."""
    best_name, best_score = None, -1.0
    for name, feats in db.items():
        for ref in feats:
            s = recognizer.match(feat, ref, cv2.FaceRecognizerSF_FR_COSINE)
            if s > best_score:
                best_score, best_name = s, name
    if best_score >= COSINE_THRESHOLD:
        return best_name, best_score
    return None, best_score


def largest_face(faces):
    if len(faces) == 0:
        return None
    areas = faces[:, 2] * faces[:, 3]
    return faces[int(np.argmax(areas))]


# ---------------- commands ----------------

def cmd_enroll(args):
    detector, recognizer = make_detector(), make_recognizer()
    db = load_db()
    cap = open_camera(resolve_source(args))

    # GUI window if available and automatic capture is not forced
    gui = False
    if not getattr(args, "auto", False):
        try:
            cv2.namedWindow("Enroll - CCTV-AI", cv2.WINDOW_AUTOSIZE)
            gui = True
        except cv2.error:
            gui = False

    shots = []
    if gui:
        print(f"[enroll] '{args.name}': inquadra il viso. SPACE=cattura ({args.shots} scatti), q/ESC=fine.")
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            face = largest_face(detect_faces(detector, frame))
            disp = frame.copy()
            if face is not None:
                x, y, w, h = face[:4].astype(int)
                cv2.rectangle(disp, (x, y), (x + w, y + h), (0, 200, 255), 2)
                cv2.putText(disp, "SPACE per catturare", (x, max(0, y - 10)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 200, 255), 2)
            cv2.putText(disp, f"{args.name}: {len(shots)}/{args.shots}", (10, 30),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
            cv2.imshow("Enroll - CCTV-AI", disp)
            k = cv2.waitKey(1) & 0xFF
            if k in (ord('q'), 27):
                break
            if k == 32 and face is not None:  # SPACE
                shots.append(embed(recognizer, frame, face))
                print(f"  catturato {len(shots)}/{args.shots}")
                if len(shots) >= args.shots:
                    break
    else:
        secs = getattr(args, "seconds", 10) or 10
        print(f"[enroll] '{args.name}': cattura AUTOMATICA per ~{secs}s (modalita' headless).")
        print("[enroll] Mettiti davanti alla webcam e gira LENTAMENTE la testa:")
        print("[enroll]   su/giu, sinistra/destra, con e senza sorriso, con/senza occhiali.")
        t0 = time.time()
        last = 0.0
        while (time.time() - t0) < secs:
            ok, frame = cap.read()
            if not ok:
                break
            now = time.time()
            face = largest_face(detect_faces(detector, frame))
            if face is not None and (now - last) >= 0.4:
                fw, fh = int(face[2]), int(face[3])
                ms = getattr(args, "min_size", 100)
                if fw >= ms and fh >= ms:
                    shots.append(embed(recognizer, frame, face))
                    last = now
                    print(f"  catturato campione {len(shots)} (volto {fw}x{fh}px)")
    cap.release()
    try:
        cv2.destroyAllWindows()
    except Exception:
        pass
    # Anti-intruder: if the person already has samples, keep only new ones that resemble them
    # (avoids accidentally enrolling someone who walks through the frame during capture).
    if shots and db.get(args.name):
        ref = db[args.name]
        kept = []
        for s in shots:
            sim = max(float(recognizer.match(s, r, cv2.FaceRecognizerSF_FR_COSINE)) for r in ref)
            if sim >= 0.30:
                kept.append(s)
        if len(kept) < len(shots):
            print(f"[enroll] scartati {len(shots) - len(kept)} campioni poco somiglianti a '{args.name}' (altra persona?)")
        shots = kept
    if shots:
        db.setdefault(args.name, [])
        db[args.name].extend(shots)
        save_db(db)
        print(f"[enroll] salvati {len(shots)} volti per '{args.name}'. Totale in DB: {len(db[args.name])}.")
    else:
        print("[enroll] nessuno scatto: niente salvato.")


def cmd_enroll_folder(args):
    import glob
    detector = make_detector(0.6)
    recognizer = make_recognizer()
    db = load_db()
    exts = ('.jpg', '.jpeg', '.png', '.bmp', '.webp')
    files = sorted([f for f in glob.glob(os.path.join(args.folder, '*')) if f.lower().endswith(exts)])
    if not files:
        print(f"[enroll-folder] nessuna immagine in {args.folder}")
        return
    print(f"[enroll-folder] '{args.name}': {len(files)} immagini in {args.folder}")
    feats = []
    for p in files:
        img = cv2.imread(p)
        if img is None:
            print(f"  {os.path.basename(p)}: non leggibile (saltata)")
            continue
        b = detect_best_rot(detector, img, args.min_size, args.min_conf)
        if b is None:
            print(f"  {os.path.basename(p)}: nessun volto valido (saltata)")
            continue
        im, face, conf = b
        feats.append((os.path.basename(p), embed(recognizer, im, face)))
        print(f"  {os.path.basename(p)}: volto OK (conf {conf:.2f})")
    if not feats:
        print("[enroll-folder] nessun volto valido: niente salvato.")
        return
    # Consistency filter: discard faces too dissimilar from the others (different person / background)
    if len(feats) >= 3:
        keep = []
        for i, (ni, fi) in enumerate(feats):
            sims = [float(recognizer.match(fi, fj, cv2.FaceRecognizerSF_FR_COSINE))
                    for j, (nj, fj) in enumerate(feats) if j != i]
            avg = sum(sims) / len(sims)
            if avg >= 0.15:
                keep.append((ni, fi))
            else:
                print(f"  [coerenza] scarto {ni}: media somiglianza {avg:.2f} (probabile volto errato)")
        if keep:
            feats = keep
    db.setdefault(args.name, [])
    db[args.name].extend([f for _, f in feats])
    save_db(db)
    print(f"[enroll-folder] salvati {len(feats)} volti per '{args.name}'. Totale in DB: {len(db[args.name])}.")


def detect_motion(frame, state, min_area):
    """Cheap motion detector: comparison against an adaptive background.
    'state' is a dict with key 'bg'. Returns (has_motion, area_px)."""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    gray = cv2.GaussianBlur(gray, (21, 21), 0)
    if state.get("bg") is None:
        state["bg"] = gray.astype("float32")
        return False, 0
    cv2.accumulateWeighted(gray, state["bg"], 0.05)
    delta = cv2.absdiff(gray, cv2.convertScaleAbs(state["bg"]))
    th = cv2.threshold(delta, 20, 255, cv2.THRESH_BINARY)[1]
    th = cv2.dilate(th, None, iterations=2)
    state["mask"] = th
    area = cv2.countNonZero(th)
    return area > min_area, area


class TamperDetector:
    """Camera covered, turned, blurred or dazzled. Every 2 s compares the image EDGES (160x90)
    with a reference frame that updates slowly (lighting does not matter); colour and night-vision
    (black and white) views each have their own reference.
    Measurements (calibrated on real images): normal = similarity 0.9+, turned 10% = ~0, covered = contrast ~0,
    blurred = edges < 30% of normal. Alerts if it lasts CCTV_TAMPER_SECS (60 s) with nobody in front."""
    REF = os.path.join(STATE_DIR, "tamper_ref.npy")
    REF_IMG = os.path.join(STATE_DIR, "tamper_ref.jpg")  # last known-good view, for the "before | now" photo

    def __init__(self):
        self.secs = cfg("TAMPER_SECS", 60.0)
        # Two references: colour ("day") and Tapo night vision ("ir", black and white). When the camera
        # switches, the view is compared with the reference of the same kind (2026-12-06 16:54: the switch
        # at dusk, compared with the colour reference, gave a false "camera moved" alert).
        self.mode, self.mode_t = None, 0.0
        self._load("day")
        self.mask = np.ones((90, 160), np.float32)
        self.mask[:6, :] = 0       # date/time overlaid by the camera
        self.mask[78:, :20] = 0    # logo
        self.last = self.last_save = 0.0
        self.bad_since, self.alerted, self.reason, self.sim = None, False, "", 1.0
        self.change = None  # last measure_change() result, for the alert text

    def _paths(self, mode):
        if mode == "ir":
            return self.REF.replace(".npy", "_ir.npy"), self.REF_IMG.replace(".jpg", "_ir.jpg")
        return self.REF, self.REF_IMG

    def _load(self, mode):
        self._npy, self._jpg = self._paths(mode)
        self.ref = np.load(self._npy) if os.path.exists(self._npy) else None
        self.good = cv2.imread(self._jpg) if os.path.exists(self._jpg) else None
        self.good_t = os.path.getmtime(self._jpg) if self.good is not None else 0.0

    @staticmethod
    def is_ir(frame):
        """Night vision = grey image (colour saturation ~0; normal colour image ~60)."""
        hsv = cv2.cvtColor(cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2HSV)
        return float(hsv[..., 1].mean()) < 6.0

    def _feat(self, frame):
        g = cv2.cvtColor(cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(np.float32)
        mag = cv2.magnitude(cv2.Sobel(g, cv2.CV_32F, 1, 0), cv2.Sobel(g, cv2.CV_32F, 0, 1)) * self.mask
        return g, mag

    def _keep_good(self, frame, now, save=False):
        self.good, self.good_t = cv2.resize(frame, (640, 360), interpolation=cv2.INTER_AREA), now
        if save:
            cv2.imwrite(self._jpg, self.good, [cv2.IMWRITE_JPEG_QUALITY, 85])

    def measure_change(self, frame):
        """How much the view moved compared to the last good one (ORB features + partial affine).
        Returns None if it cannot tell (too few matches = view very different), otherwise a dict.
        Calibrated on real frames: a 45 s camera reboot that re-framed slightly = 5.7% shift, 88% overlap;
        a simulated 25% pan = 75% overlap, 40% pan = 60%."""
        import math
        if self.good is None:
            return None
        W, H = 640, 360
        mask = np.full((H, W), 255, np.uint8)
        mask[:30, :] = 0       # timestamp
        mask[320:, :120] = 0   # logo
        orb = cv2.ORB_create(1500)
        ga = cv2.cvtColor(self.good, cv2.COLOR_BGR2GRAY)
        gb = cv2.cvtColor(cv2.resize(frame, (W, H), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
        ka, da = orb.detectAndCompute(ga, mask)
        kb, db = orb.detectAndCompute(gb, mask)
        if da is None or db is None:
            return None
        m = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True).match(da, db)
        if len(m) < 15:
            return None
        pa = np.float32([ka[x.queryIdx].pt for x in m])
        pb = np.float32([kb[x.trainIdx].pt for x in m])
        M, inl = cv2.estimateAffinePartial2D(pa, pb, method=cv2.RANSAC, ransacReprojThreshold=4)
        if M is None or int(inl.sum()) < 15 or inl.mean() < 0.3:
            return None
        scale = math.hypot(M[0, 0], M[1, 0])
        rot = math.degrees(math.atan2(M[1, 0], M[0, 0]))
        c = cv2.transform(np.float32([[[W / 2, H / 2]]]), M)[0, 0]
        shift = math.hypot(c[0] - W / 2, c[1] - H / 2) / W * 100
        poly = cv2.transform(np.float32([[0, 0], [W, 0], [W, H], [0, H]]).reshape(-1, 1, 2), M).reshape(-1, 2)
        canvas = np.zeros((H, W), np.uint8)
        cv2.fillPoly(canvas, [np.int32(poly)], 1)
        overlap = float(canvas.mean()) * 100
        lim = cfg("TAMPER_SHIFT", 25.0)  # % of the frame width
        minor = shift <= lim and overlap >= 100 - lim - 5 and abs(rot) <= 15 and 0.75 <= scale <= 1.33
        return {"shift": round(shift, 1), "overlap": round(overlap), "rot": round(rot, 1),
                "scale": round(scale, 2), "inliers": int(inl.sum()), "minor": minor}

    def compare_image(self, frame, now):
        """Side-by-side 'BEFORE | NOW' image (labels in Italian, for the family), or the frame alone."""
        cur = cv2.resize(frame, (640, 360), interpolation=cv2.INTER_AREA)
        if self.good is None:
            return frame
        tiles = []
        for img, label in ((self.good, "PRIMA " + time.strftime("%d/%m %H:%M", time.localtime(self.good_t))),
                           (cur, "ORA " + time.strftime("%d/%m %H:%M", time.localtime(now)))):
            img = img.copy()
            cv2.rectangle(img, (0, 300), (640, 360), (0, 0, 0), -1)
            cv2.putText(img, label, (12, 343), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (0, 255, 255), 3)
            tiles.append(img)
        return np.hstack([tiles[0], np.full((360, 8, 3), 255, np.uint8), tiles[1]])

    def check(self, frame, now, person_recent):
        """Return None, ('allarme', reason), ('lieve', details), ('ok', '') or ('nuovo', '').
        'lieve' = the view only shifted/zoomed a little (door still in frame): accepted silently, no message."""
        if now - self.last < 2.0:
            return None
        self.last = now
        mode = "ir" if self.is_ir(frame) else "day"
        if mode != self.mode:
            if self.mode is not None:
                if self.ref is not None:
                    np.save(self._npy, self.ref)
                print(f".. camera passata a {'visione notturna' if mode == 'ir' else 'colori'}: "
                      f"confronto con il riferimento {'notturno' if mode == 'ir' else 'a colori'}", flush=True)
            if self.mode is not None or mode != "day":  # __init__ loaded "day": reload if we start at night
                self._load(mode)
            self.mode, self.mode_t = mode, now
            if not self.alerted:
                self.bad_since = None
        if now - self.mode_t < 20:
            return None  # exposure settles for a few seconds after a switch
        g, mag = self._feat(frame)
        if self.ref is None:
            if float(g[self.mask > 0].std()) >= 12:  # first time in this mode: this view becomes the reference
                self.ref = mag
                np.save(self._npy, self.ref)
                self._keep_good(frame, now, save=True)
            return None
        a, b = mag - mag.mean(), self.ref - self.ref.mean()
        self.sim = float((a * b).sum() / (np.sqrt((a * a).sum() * (b * b).sum()) + 1e-6))
        contrast = float(g[self.mask > 0].std())
        energy = float(mag.mean() / (self.ref.mean() + 1e-6))
        reason = ("coperta o abbagliata" if contrast < 12 else
                  "coperta o sfocata" if energy < 0.3 else
                  "spostata o girata" if self.sim < 0.5 else "")
        if not reason:
            if self.sim > 0.8:
                cv2.accumulateWeighted(mag, self.ref, 0.01)
                save = now - self.last_save > 600
                if now - self.good_t > 60 or save:
                    self._keep_good(frame, now, save)
                if save:
                    self.last_save = now
                    np.save(self._npy, self.ref)
            self.bad_since = None
            if self.alerted:
                self.alerted = False
                return ("ok", "")
            return None
        if person_recent and not self.alerted:
            self.bad_since = None  # someone in front of the lens: normal
            return None
        if self.bad_since is None:
            self.bad_since, self.reason = now, reason
        if not self.alerted and now - self.bad_since >= self.secs:
            self.change = None
            if self.reason == "spostata o girata":
                self.change = ch = self.measure_change(frame)
                if ch and ch["minor"]:  # small shift/zoom: the door is still in view, accept it silently
                    self.ref, self.bad_since = mag, None
                    np.save(self._npy, self.ref)
                    self._keep_good(frame, now, save=True)
                    return ("lieve", f"spostamento {ch['shift']}%, ancora visibile {ch['overlap']}%")
            self.alerted = True
            return ("allarme", self.reason)
        if self.alerted and now - self.bad_since >= 900 and reason == "spostata o girata":
            self.ref, self.alerted, self.bad_since = mag, False, None  # new stable framing
            np.save(self._npy, self.ref)
            return ("nuovo", "")  # the caller sends compare_image() and then calls accept_view()
        return None

    def accept_view(self, frame, now):
        """After 'nuovo': the current view becomes the known-good one."""
        self._keep_good(frame, now, save=True)


def box_moving(mstate, box, min_frac=0.03):
    """True if there is motion inside the box (x,y,w,h): discards fake, static 'people'
    (hanging coat, poster) that the detector might see."""
    m = mstate.get("mask")
    if m is None:
        return True
    x, y, w, h = [int(v) for v in box[:4]]
    roi = m[max(0, y):y + h, max(0, x):x + w]
    return roi.size > 0 and cv2.countNonZero(roi) / roi.size >= min_frac


class EventManager:
    """Save the events (photos, faces, video) in events/YYYY-MM-DD/ and send the alerts
    in the background, so recognition never blocks."""

    def __init__(self):
        self.lock = threading.Lock()

    def _edit(self, fn):
        with self.lock:
            al = read_json(ALERTS_FILE, [])
            al = fn(al if isinstance(al, list) else [])
            write_json(ALERTS_FILE, al[-80:])

    def event(self, kind, text, frame, t_from, feats=None, send=True, clip=True, video_caption=None, poll=None):
        now = time.time()
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        d = os.path.join(EVENTS_DIR, day)
        os.makedirs(d, exist_ok=True)
        base = os.path.join(d, time.strftime("%H%M%S", time.localtime(now)) + "_" + kind)
        cv2.imwrite(base + ".jpg", frame)
        npy = None
        if feats:
            npy = base + ".npy"
            np.save(npy, np.vstack(feats).astype(np.float32))
        eid = f"{day}_{os.path.basename(base)}"
        rec = {"id": eid, "t": now, "kind": kind, "jpg": base + ".jpg", "npy": npy, "wa": [], "sent": bool(send)}
        self._edit(lambda al: al + [rec])
        threading.Thread(target=self._deliver, daemon=True,
                         args=(eid, text, frame, t_from, now, base, send, clip, video_caption, poll)).start()
        return eid

    def _add_ids(self, eid, ids, **kw):
        def f(al):
            for r in al:
                if r.get("id") == eid:
                    r["wa"] = r.get("wa", []) + list(ids)
                    r.update(kw)
            return al
        self._edit(f)

    def _deliver(self, eid, text, frame, t_from, now, base, send, clip, video_caption, poll=None):
        try:
            if send:
                ok, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
                threading.Thread(target=telegram_send, args=(text, jpg.tobytes()), daemon=True).start()
                self._add_ids(eid, whatsapp_send(text, jpg.tobytes(), outbox=True))
                if poll:  # "Chi e'?" with tappable names (answers are handled by hal.py)
                    self._add_ids(eid, [], poll=whatsapp_poll(poll[0], poll[1]))
            if clip:
                out = make_clip(max(t_from - 5, now - 40), now + 12, base + ".mp4")
                if out:
                    self._add_ids(eid, [], mp4=out)
                    if send:
                        self._add_ids(eid, whatsapp_send(video_caption or "🎥 Video dell'evento", video_path=out, outbox=True))
                else:
                    print("[clip] video non disponibile (registrazione ferma?)", flush=True)
        except Exception as ex:
            print(f"[evento] errore invio {eid}: {ex}", flush=True)


def process_queue(frame, db):
    """Requests from the WhatsApp bot (hal.py). ONLY this process writes the DB."""
    try:
        names = sorted(os.listdir(QUEUE_DIR))
    except FileNotFoundError:
        return
    bk = os.path.join(STATE_DIR, "faces_db.before-enroll.pkl")
    for f in names:
        p = os.path.join(QUEUE_DIR, f)
        try:
            if f.startswith("snap-") and f.endswith(".req"):
                ok, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 88])
                with open(p[:-4] + ".part", "wb") as fh:
                    fh.write(jpg.tobytes())
                os.replace(p[:-4] + ".part", p[:-4] + ".jpg")
                os.remove(p)
            elif f.startswith("enroll-") and f.endswith(".json"):
                req = read_json(p)
                name = req["name"]
                feats = np.load(req["npy"]).astype(np.float32).reshape(-1, 128)
                save_db(db, bk)  # for the 'annulla' command
                db.setdefault(name, []).extend([feats[i:i + 1] for i in range(len(feats))])
                save_db(db)
                write_json(p[:-5] + ".done", {"ok": True, "added": int(len(feats)), "total": len(db[name])})
                os.remove(p)
                print(f"[queue] registrati {len(feats)} campioni per '{name}' (da WhatsApp)", flush=True)
            elif f.startswith("undo-") and f.endswith(".json"):
                if os.path.exists(bk):
                    old = load_db(bk)
                    db.clear(); db.update(old); save_db(db); os.remove(bk)
                    write_json(p[:-5] + ".done", {"ok": True, "db": {n: len(v) for n, v in db.items()}})
                    print("[queue] ultima registrazione annullata (da WhatsApp)", flush=True)
                else:
                    write_json(p[:-5] + ".done", {"ok": False})
                os.remove(p)
        except Exception as ex:
            print(f"[queue] errore su {f}: {ex}", flush=True)
            try:
                if f.endswith(".json"):
                    write_json(p[:-5] + ".done", {"ok": False, "error": str(ex)})
                os.remove(p)
            except OSError:
                pass


def cmd_watch(args):
    detector, recognizer = make_detector(), make_recognizer()
    db = load_db()
    if not db:
        print("[watch] ATTENZIONE: nessun volto registrato. Tutti risulteranno SCONOSCIUTO. "
              "Registra prima con:  python cctv.py enroll-folder --name NOME --folder CARTELLA")
    for d in (STATE_DIR, QUEUE_DIR, EVENTS_DIR, DIARY_DIR):
        os.makedirs(d, exist_ok=True)
    pdet = None
    if not getattr(args, "no_person", False) and os.path.exists(NANODET):
        try:
            pdet = PersonDetector(cfg("PERSON_CONF", 0.45))
        except Exception as ex:
            print(f"[watch] rilevatore persone NON disponibile: {ex}", flush=True)
    events = EventManager()
    tamper = TamperDetector()
    prev_status = read_json(STATUS_FILE)
    src = resolve_source(args)
    stream = is_stream(src)
    cap = open_camera(src)

    # Alarm with DEBOUNCE: never on a single frame. Fires if a face stays SCONOSCIUTO for alert_secs,
    # EVEN IF a family member is there too (2026-12-07: "could be a burglar walking in with them").
    # Only the SAME face (same track) recognized as family cancels it: that is a relative at a bad angle.
    alert_secs = getattr(args, "alert_secs", 3.0)
    alert_cooldown = getattr(args, "alert_cooldown", 120.0)
    unknown_since, last_unknown_seen, last_known_seen, last_alert = None, -1e9, -1e9, -1e9
    unknown_hits = 0
    face_tracks, alarm_tracks, with_known = [], set(), set()
    QUICK_HITS, QUICK_WAIT = cfg("QUICK_HITS", 3), 5.0  # quick passer-by: see the alarm block below
    alert_frame, alert_score = None, 0.0
    unknown_feats, last_feat_t = [], 0.0
    tg_on = bool(os.environ.get("CCTV_TG_TOKEN") and os.environ.get("CCTV_TG_CHAT"))
    _u, _k, _s, _c = _wa_cfg()
    wa_on = bool(_k and _s and _c)
    print(f"[watch] allarmi Telegram: {'ATTIVI' if tg_on else 'no'} | WhatsApp: "
          f"{('ATTIVI -> ' + str(len(_c)) + ' chat') if wa_on else 'no'} | eventi in events/"
          f" | debounce {alert_secs:.0f}s, pausa {alert_cooldown:.0f}s | rilevatore persone: "
          f"{'SI' if pdet else 'no'} | notte {cfg('NIGHT', '23-6')}", flush=True)
    # Startup message only after a real outage (Pi reboot/power loss), not on every update
    if (tg_on or wa_on) and time.time() - float(prev_status.get("t", 0) or 0) > 600:
        tech_notify("✅ HAL 9000: sorveglianza attiva (riavvio dopo un'interruzione).")

    # GUI window if available; otherwise TEXT mode (OpenCV headless, as on the Pi).
    use_window = not getattr(args, "no_window", False)
    if use_window:
        try:
            cv2.namedWindow("CCTV-AI", cv2.WINDOW_AUTOSIZE)
        except cv2.error:
            use_window = False
    snapdir = os.path.join(BASE, "live")
    if not use_window:
        os.makedirs(snapdir, exist_ok=True)

    # Motion gate: (heavy) recognition runs only when there is motion.
    motion_on = getattr(args, "motion", False)
    min_area = getattr(args, "motion_area", 3000)
    cooldown = getattr(args, "cooldown", 3.0)
    mstate = {"bg": None}
    last_motion = -1e9

    # Self-learning: adds samples ONLY at high confidence (anti-drift)
    learn_on = getattr(args, "learn", False)
    learn_min = getattr(args, "learn_min", 0.50)
    learn_cap = getattr(args, "learn_cap", 50)
    learn_interval = getattr(args, "learn_interval", 15.0)
    last_learn = -1e9

    # People, diary, night/armed
    seen_last = dict(prev_status.get("last_seen") or {})   # name -> last time seen
    info_last = {}                                          # name -> last informational alert
    person_last = float(prev_status.get("last_person", -1e9) or -1e9)
    nf_since, nf_last, nf_logged, nf_frame = None, -1e9, False, None  # person WITHOUT a face (from behind)
    last_pdet, last_presence_log = 0.0, -1e9
    mode, mode_t = get_mode(), 0.0
    last_status = last_queue = 0.0
    frames, fps, t_fps = 0, 0.0, time.time()

    def write_status(now, connected):
        write_json(STATUS_FILE, {
            "t": now, "started": t_start, "connected": bool(connected), "fps": round(fps, 1),
            "person_detector": pdet is not None, "db": {n: len(v) for n, v in db.items()},
            "last_motion": last_motion, "last_person": person_last, "last_seen": seen_last,
            "tamper_sim": round(tamper.sim, 2)})

    mode_txt = "A MOVIMENTO" if motion_on else "continua"
    if use_window:
        print(f"[watch] sorveglianza {mode_txt} (finestra). q/ESC per uscire.")
    else:
        print(f"[watch] sorveglianza {mode_txt} -> MODALITA' TESTO. Istantanea: {os.path.join(snapdir, 'live.jpg')}")
        print("[watch] Ctrl+C per fermare" + (f" (stop automatico dopo {args.seconds}s)." if getattr(args, 'seconds', 0) else "."))

    t_start = time.time()
    last_print = last_snap = 0.0
    prev_active = None
    down_since, last_outage = None, None  # camera stream outages (start, end)
    try:
        while True:
            ok, frame = cap.read()
            now = time.time()
            if not ok:
                if stream:
                    if down_since is None:
                        down_since = now
                    if now - last_status >= 10:
                        last_status = now
                        write_status(now, False)
                    continue  # the StreamReader is reconnecting by itself
                break
            if down_since is not None:  # stream back: remember the outage (the tamper alert mentions it)
                last_outage, down_since = (down_since, now), None
            frames += 1
            if now - t_fps >= 10:
                fps, frames, t_fps = frames / (now - t_fps), 0, now
            if now - mode_t >= 2:
                mode, mode_t = get_mode(), now
            paused = now < mode["pause_until"]
            night = is_night(now)
            if now - last_queue >= 1.0:
                last_queue = now
                process_queue(frame, db)  # frame still "clean" (no boxes drawn)

            # --- motion gate (cheap) ---
            if motion_on:
                moving, _ = detect_motion(frame, mstate, min_area)
                if moving:
                    last_motion = now
                active = (now - last_motion) <= cooldown
            else:
                active = True

            # --- face + person recognition ONLY when "active" ---
            results, persons = [], []
            if active:
                if pdet is not None and (now - last_pdet) >= 0.4:
                    last_pdet = now
                    persons = [p for p in pdet.detect(frame) if not motion_on or box_moving(mstate, p)]
                faces = detect_faces(detector, frame)
                face_info, used_tracks = [], set()
                for face in faces:
                    x, y, w, h = face[:4].astype(int)
                    feat = embed(recognizer, frame, face)
                    name, score = best_match(recognizer, feat, db)
                    if name:
                        color, label = (0, 200, 0), f"{name} ({score:.2f})"
                    else:
                        color, label = (0, 0, 255), f"SCONOSCIUTO ({score:.2f})"
                    results.append((name, score))
                    face_info.append((name, score, match_track(face_tracks, x, y, w, h, now, used_tracks), feat))
                    # safe self-learning: only very confident matches, at intervals, with a cap
                    if (learn_on and name and score >= learn_min
                            and (now - last_learn) >= learn_interval
                            and len(db.get(name, [])) < learn_cap):
                        db[name].append(feat.copy())
                        save_db(db)
                        last_learn = now
                        print(f"   [learn] +1 campione per {name} (ora {len(db[name])}, score {score:.2f})")
                    cv2.rectangle(frame, (x, y), (x + w, y + h), color, 2)
                    cv2.rectangle(frame, (x, y - 24), (x + w, y), color, -1)
                    cv2.putText(frame, label, (x + 3, y - 6),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2)
                for (px, py, pw, ph, pc) in persons:
                    cv2.rectangle(frame, (px, py), (px + pw, py + ph), (0, 200, 255), 1)

                if results or persons:
                    person_last = now

                # --- known people: diary + informational alert at night / in away mode ---
                for n, s in results:
                    if not n:
                        continue
                    if now - seen_last.get(n, -1e9) > 120:
                        diary_log("visto", who=n, score=round(float(s), 2), night=night)
                        if (cfg("ALERT_KNOWN", 0) and (night or mode["armed"]) and not paused
                                and now - info_last.get(n, -1e9) > 600):  # off by default: no messages for family
                            info_last[n] = now
                            hhmm = time.strftime("%H:%M", time.localtime(now))
                            txt = (f"🌙 {n} alla porta alle {hhmm}." if night else
                                   f"🏠 {n} è entrato/a in casa alle {hhmm}. Se siete di nuovo a casa scrivete: disarmato")
                            events.event("noto", txt, frame.copy(), now, send=True, clip=False)
                    seen_last[n] = now

                # --- unknown-person alarm debounce (per face track) ---
                known_now = sorted({n for n, _, _, _ in face_info if n})
                for n, _, tr, _ in face_info:
                    if n:
                        tr["known_t"] = now
                        if tr["id"] in alarm_tracks:  # that "unknown" face turned and was recognized: cancel
                            unknown_since, unknown_feats, alarm_tracks = None, [], set()
                if known_now:
                    last_known_seen = now
                # an unknown face on a track recognized as family less than alert_secs ago is the same
                # relative at a bad angle; any other unknown face counts, even next to a family member
                unk = [(s, tr, f) for n, s, tr, f in face_info if not n and now - tr["known_t"] > alert_secs]
                if unk:
                    if unknown_since is None:
                        unknown_since, alert_score, unknown_hits = now, -1.0, 0
                        alarm_tracks, with_known = set(), set()
                    last_unknown_seen = now
                    unknown_hits += len(unk)
                    alarm_tracks.update(tr["id"] for _, tr, _ in unk)
                    with_known.update(known_now)
                    if len(unknown_feats) < 20 and (now - last_feat_t) >= 0.3:
                        unknown_feats.append(unk[0][2].copy())
                        last_feat_t = now
                    s_max = max(s for s, _, _ in unk)
                    if s_max >= alert_score or alert_frame is None:
                        alert_frame, alert_score = frame.copy(), s_max

                # --- person WITHOUT a face (from behind, hood, dark) ---
                if results:
                    nf_since = None
                elif persons:
                    if nf_since is None:
                        nf_since, nf_logged = now, False
                    nf_last = now
                    nf_frame = frame.copy()
            if nf_since is not None and now - nf_last > 3.0:
                nf_since = None
            if (nf_since is not None and not nf_logged and now - nf_since >= 1.5
                    and now - last_known_seen > 60 and unknown_since is None):
                nf_logged = True
                armed = mode["armed"]
                # Off by default: 2026-12-07 at 04:08 a light switching on made the person detector see the
                # dark edge of the hall mirror as a "person" (conf 0.46) -> false alerts at night.
                send = (cfg("ALERT_NOFACE", 0) and (armed or night) and not paused
                        and (now - last_alert) >= alert_cooldown)
                diary_log("persona", note="senza volto", night=night, armed=armed, alert=send)
                if send:
                    last_alert = now
                    perche = "modalità fuori casa" if armed else "di notte"
                    txt = (f"⚠️ Persona alla porta SENZA volto visibile ({time.strftime('%d/%m %H:%M:%S')}, {perche}). "
                           f"Di spalle, coperta o al buio: guardate il video che arriva tra poco.")
                    print("!! ALLARME: persona senza volto", flush=True)
                    events.event("persona", txt, nf_frame, nf_since, send=True, clip=True,
                                 video_caption=f"🎥 Video dell'avviso delle {time.strftime('%H:%M:%S')}")
                else:
                    events.event("persona", "", nf_frame, nf_since, send=False, clip=False)

            # --- camera covered / turned / blurred / dazzled ---
            tev = tamper.check(frame, now, (now - person_last) < 15)
            if tev:
                kind, why = tev
                diary_log("camera_" + kind, motivo=why, sim=round(tamper.sim, 2),
                          **({"misura": tamper.change} if kind in ("lieve", "allarme") and tamper.change else {}))
                if kind == "lieve":
                    print(f".. inquadratura leggermente cambiata ({why}): accettata senza avviso", flush=True)
                elif kind == "allarme":
                    print(f"!! ALLARME: camera {why} (somiglianza {tamper.sim:.2f}, misura {tamper.change})", flush=True)
                    after_outage = (last_outage is not None and why == "spostata o girata"
                                    and 0 <= tamper.bad_since - last_outage[1] < 120)
                    if after_outage:
                        o0, o1 = last_outage
                        txt = (f"📷⚠️ La camera si è scollegata per {o1 - o0:.0f} secondi "
                               f"({time.strftime('%H:%M', time.localtime(o0))}) e da quando è tornata inquadra in modo "
                               f"*diverso*. Forse si è riavviata o qualcuno l'ha mossa dall'app Tapo.\n"
                               f"A sinistra com'era prima, a destra come vede ora: controllate che inquadri "
                               f"ancora bene la porta.")
                    else:
                        txt = (f"📷⚠️ La camera sembra *{why}* da più di {tamper.secs:.0f} secondi "
                               f"({time.strftime('%d/%m %H:%M')}). A sinistra com'era prima, a destra come vede ora. "
                               f"Controllate! Tra poco il video del momento in cui è successo.")
                    group = bool(cfg("ALERT_TECH", 0))
                    events.event("manomissione", txt, tamper.compare_image(frame, now), tamper.bad_since - 20,
                                 send=group and not paused, clip=True,
                                 video_caption="🎥 Video di quando la camera è cambiata")
                    if not group and not paused:
                        tech_notify(txt.replace("A sinistra com'era prima, a destra come vede ora", "Foto e video "
                                                "nella cartella events/ del Raspberry"))
                elif kind == "ok" and not paused:
                    tech_notify("📷✅ L'inquadratura della camera è tornata normale.")
                elif kind == "nuovo":
                    if not paused:
                        ok_jpg, buf = cv2.imencode(".jpg", tamper.compare_image(frame, now))
                        tech_notify("ℹ️ L'inquadratura della camera è diversa da 15 minuti: la prendo come nuova "
                                    "normalità. Se qualcuno l'ha spostata per sbaglio, rimettetela com'era.",
                                    buf.tobytes() if ok_jpg else None)
                    tamper.accept_view(frame, now)

            # "presenza" every 10 min (needed for the "no motion for many hours" check)
            if now - person_last < 1.0 and now - last_presence_log >= 600:
                last_presence_log = now
                diary_log("presenza", who=", ".join(sorted({n for n, _ in results if n})) or "persona")

            # Two ways to raise the alarm: (1) the face stays SCONOSCIUTO for alert_secs in a row;
            # (2) someone walks past quickly (2026-12-06: a visitor in profile gave only 3 unknown detections
            # in 1.1 s and no alert): once the face is gone, wait QUICK_WAIT s and alert if it was unknown at
            # least QUICK_HITS times and either it was seen in the same frame as a family member (so surely
            # someone else) or no family member was recognized from 5 s before until now (a relative's
            # profile while walking out is often briefly unknown on a new track).
            # (A relative turning towards the camera is often unknown for a moment and then recognized:
            # the recognition of that same face track resets unknown_since above, which cancels the alarm.)
            fire = False
            if unknown_since is not None:
                gap = now - last_unknown_seen
                passed_by = (gap > 2.0 and unknown_hits >= QUICK_HITS
                             and (with_known or last_known_seen < unknown_since - 5.0))
                if gap > 2.0 and not passed_by:
                    unknown_since, alert_frame, unknown_feats = None, None, []  # the unknown person is gone: reset
                elif passed_by and gap >= QUICK_WAIT:
                    fire = (now - last_alert) >= alert_cooldown and alert_frame is not None
                    if not fire:
                        unknown_since, alert_frame, unknown_feats = None, None, []
                elif not passed_by:
                    fire = ((now - unknown_since) >= alert_secs
                            and (now - last_alert) >= alert_cooldown and alert_frame is not None)
            if fire:
                last_alert = now
                send = not paused
                diary_log("sconosciuto", score=round(float(alert_score), 2), night=night, alert=send,
                          insieme=", ".join(sorted(with_known)) or None)
                insieme = f", insieme a {' e '.join(sorted(with_known))}" if with_known else ""
                msg = (f"⚠️ Persona NON riconosciuta alla porta{insieme} ({time.strftime('%d/%m %H:%M:%S')}). "
                       f"Se la conoscete scrivete /nome e il suo nome (es. /nome Mario)")
                print(f"!! ALLARME: sconosciuto (score {alert_score:.2f}){'' if send else ' [in pausa]'}", flush=True)
                poll = None  # ("Chi e'?" poll disabled: the user prefers / commands)
                events.event("sconosciuto", msg, alert_frame, unknown_since, feats=unknown_feats[:], send=send,
                             clip=True, video_caption=f"🎥 Video dell'allarme delle {time.strftime('%H:%M:%S')}",
                             poll=poll)
                unknown_since, alert_frame, unknown_feats = None, None, []

            if now - last_status >= 10:
                last_status = now
                write_status(now, True)

            if use_window:
                tag = "ATTIVO" if active else "idle"
                col = (50, 220, 50) if active else (130, 130, 130)
                cv2.putText(frame, f"[{tag}] volti:{len(results)} persone:{len(persons)} noti:{len(db)}",
                            (10, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.7, col, 2)
                cv2.imshow("CCTV-AI", frame)
                if (cv2.waitKey(1) & 0xFF) in (ord('q'), 27):
                    break
            else:
                if active:
                    if prev_active is False:
                        print(">> MOVIMENTO rilevato: riconoscimento attivo")
                    if now - last_print >= 0.5:
                        if results:
                            parts = [(f"[OK] {n} {s:.2f}" if n else f"[?] SCONOSCIUTO {s:.2f}") for n, s in results]
                            print("   " + "   ".join(parts))
                            last_print = now
                        elif persons:
                            print(f"   [persona senza volto] x{len(persons)} ({max(p[4] for p in persons):.2f})")
                            last_print = now
                    if now - last_snap >= 1.0:
                        cv2.imwrite(os.path.join(snapdir, "live.jpg"), frame)
                        last_snap = now
                elif prev_active is not False:
                    print(".. in attesa di movimento (riconoscimento in pausa)")
                prev_active = active

            if getattr(args, "seconds", 0) and (now - t_start) >= args.seconds:
                break
    except KeyboardInterrupt:
        print("\n[watch] interrotto.")
    cap.release()
    try:
        cv2.destroyAllWindows()
    except Exception:
        pass


def cmd_list(args):
    db = load_db()
    if not db:
        print("Nessun volto registrato.")
        return
    print("Volti registrati:")
    for name, feats in db.items():
        print(f"  - {name}: {len(feats)} campioni")


def cmd_selftest(args):
    print("[selftest] carico modelli...")
    detector, recognizer = make_detector(), make_recognizer()
    db = load_db()
    cap = open_camera(resolve_source(args))
    print(f"[selftest] webcam aperta. DB: {len(db)} persone. Analizzo ~20 frame...")
    seen = 0
    for i in range(20):
        ok, frame = cap.read()
        if not ok:
            continue
        faces = detect_faces(detector, frame)
        if len(faces):
            seen += 1
            face = largest_face(faces)
            feat = embed(recognizer, frame, face)
            name, score = best_match(recognizer, feat, db)
            res = name if name else "SCONOSCIUTO"
            if i % 5 == 0:
                print(f"  frame {i}: {len(faces)} volto/i, miglior match = {res} (score {score:.2f})")
    cap.release()
    print(f"[selftest] OK: pipeline funzionante. Frame con volto: {seen}/20.")
    if seen == 0:
        print("  (nessun volto rilevato: normale se non c'era nessuno davanti alla webcam)")


def cmd_person_test(args):
    """Try the person detector on images: print and save *_persone.jpg alongside."""
    pdet = PersonDetector(args.conf)
    for p in args.images:
        img = cv2.imread(p)
        if img is None:
            print(f"{p}: non leggibile"); continue
        t = time.time(); res = pdet.detect(img); dt = time.time() - t
        print(f"{p}: {len(res)} persone in {dt * 1000:.0f} ms " + " ".join(f"[{w}x{h} {c:.2f}]" for _, _, w, h, c in res))
        for (x, y, w, h, c) in res:
            cv2.rectangle(img, (x, y), (x + w, y + h), (0, 200, 255), 3)
        cv2.imwrite(os.path.splitext(p)[0] + "_persone.jpg", img)


def cmd_clip(args):
    """Create a video of the last N seconds from the recording (make_clip test)."""
    now = time.time()
    out = make_clip(now - args.secs, now, args.out)
    print("video:", out)


def cmd_notify_test(args):
    """Send a test alert (with the latest live snapshot, if any) on all configured channels."""
    snap = os.path.join(BASE, "live", "live.jpg")
    jpeg = open(snap, "rb").read() if os.path.exists(snap) else None
    text = args.text or f"🔔 Prova avviso CCTV ({time.strftime('%d/%m %H:%M:%S')})"
    print("Telegram:", telegram_send(text, jpeg))
    print("WhatsApp:", whatsapp_send(text, jpeg))


def main():
    p = argparse.ArgumentParser(description="CCTV-AI face recognition prototype")
    sub = p.add_subparsers(dest="cmd", required=True)
    tp = sub.add_parser("notify-test", help="send a test alert on Telegram/WhatsApp")
    tp.add_argument("--text", default=None)
    pp = sub.add_parser("person-test", help="try the person detector on some images")
    pp.add_argument("images", nargs="+")
    pp.add_argument("--conf", type=float, default=0.5)
    cp = sub.add_parser("clip", help="create a video of the last N seconds from the recording")
    cp.add_argument("--secs", type=float, default=20)
    cp.add_argument("--out", default="/tmp/clip.mp4")
    for name in ("enroll", "enroll-folder", "watch", "list", "selftest"):
        sp = sub.add_parser(name)
        sp.add_argument("--index", type=int, default=0, help="webcam index (default 0)")
        sp.add_argument("--source", default=None,
                        help="video source: rtsp://... URL or webcam index (default: env CCTV_SOURCE, then --index)")
        if name == "enroll":
            sp.add_argument("--name", required=True, help="name of the person")
            sp.add_argument("--shots", type=int, default=6, help="number of shots (window mode)")
            sp.add_argument("--auto", action="store_true", help="automatic capture without a window (headless)")
            sp.add_argument("--seconds", type=int, default=10, help="automatic capture duration (s)")
            sp.add_argument("--min-size", type=int, default=100, help="minimum face side in px")
        if name == "enroll-folder":
            sp.add_argument("--name", required=True, help="name of the person")
            sp.add_argument("--folder", required=True, help="folder with the photos")
            sp.add_argument("--min-size", type=int, default=100, help="minimum face side in px")
            sp.add_argument("--min-conf", type=float, default=0.7, help="minimum detection confidence")
        if name == "watch":
            sp.add_argument("--no-window", action="store_true", help="text mode without a window (OpenCV headless)")
            sp.add_argument("--seconds", type=int, default=0, help="auto-stop after N seconds (0=infinite)")
            sp.add_argument("--motion", action="store_true", help="run recognition only when there is motion")
            sp.add_argument("--motion-area", type=int, default=3000, help="minimum motion pixels to trigger")
            sp.add_argument("--cooldown", type=float, default=3.0, help="seconds of recognition after the last motion")
            sp.add_argument("--learn", action="store_true", help="self-learning: save high-confidence samples")
            sp.add_argument("--learn-min", type=float, default=0.50, help="HIGH threshold for self-learning (anti-drift)")
            sp.add_argument("--learn-cap", type=int, default=50, help="maximum number of samples per person")
            sp.add_argument("--learn-interval", type=float, default=15.0, help="minimum seconds between two learning steps")
            sp.add_argument("--alert-secs", type=float, default=3.0,
                            help="seconds of continuous SCONOSCIUTO before the alarm (debounce)")
            sp.add_argument("--alert-cooldown", type=float, default=120.0,
                            help="minimum pause between two alarms (s)")
            sp.add_argument("--no-person", action="store_true", help="disable the person detector (NanoDet)")
    args = p.parse_args()
    {"enroll": cmd_enroll, "enroll-folder": cmd_enroll_folder, "watch": cmd_watch,
     "list": cmd_list, "selftest": cmd_selftest, "notify-test": cmd_notify_test,
     "person-test": cmd_person_test, "clip": cmd_clip}[args.cmd](args)


if __name__ == "__main__":
    main()
