#!/usr/bin/env python3
"""
CCTV-AI — prototipo riconoscimento volti (noto / SCONOSCIUTO)
Stack leggero e portabile (gira identico su PC e su Raspberry Pi 4):
  OpenCV YuNet (rilevamento volti) + SFace (riconoscimento).

Uso:
  python cctv.py enroll --name Mario       # registra un volto noto dalla webcam
  python cctv.py watch                     # sorveglianza live: verde=noto, rosso=SCONOSCIUTO
  python cctv.py list                      # elenca i volti registrati
  python cctv.py selftest                  # prova senza finestra (per verifica)

Tasti in 'watch'/'enroll':  SPACE=cattura (enroll)   q/ESC=esci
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

# Cartelle di lavoro (condivise con hal.py, il bot WhatsApp)
STATE_DIR = os.path.join(BASE, "state")      # stato, modalita', allarmi recenti
QUEUE_DIR = os.path.join(BASE, "queue")      # richieste dal bot (foto, registra volto)
EVENTS_DIR = os.path.join(BASE, "events")    # foto/video degli eventi, per giorno
DIARY_DIR = os.path.join(BASE, "diary")      # diario giornaliero (jsonl)
REC_DIR = os.path.join(BASE, "rec")          # registrazione continua (cctv-rec.service)
STATUS_FILE = os.path.join(STATE_DIR, "status.json")
MODE_FILE = os.path.join(STATE_DIR, "mode.json")
ALERTS_FILE = os.path.join(STATE_DIR, "alerts.json")


def cfg(name, default):
    """Impostazione da cctv.env (variabile CCTV_<NAME>), col tipo del default."""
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
    """Scrittura atomica (niente file a meta' se manca la corrente o se l'altro processo legge)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def get_mode():
    """{'armed': bool, 'pause_until': epoch}. 'armed' = nessuno in casa: allarme per chiunque."""
    m = read_json(MODE_FILE)
    return {"armed": bool(m.get("armed", False)), "pause_until": float(m.get("pause_until", 0) or 0)}


def is_paused(now=None):
    return (now or time.time()) < get_mode()["pause_until"]


def is_night(now=None):
    """Fascia notturna da CCTV_NIGHT (es. '23-6' = dalle 23:00 alle 06:00)."""
    try:
        a, b = (int(x) for x in cfg("NIGHT", "23-6").split("-"))
    except ValueError:
        a, b = 23, 6
    h = time.localtime(now or time.time()).tm_hour
    return (h >= a or h < b) if a > b else (a <= h < b)


def diary_log(ev, **kw):
    """Aggiunge una riga al diario del giorno: diary/AAAA-MM-GG.jsonl"""
    now = time.time()
    rec = {"t": round(now, 1), "h": time.strftime("%H:%M:%S", time.localtime(now)), "ev": ev}
    rec.update(kw)
    os.makedirs(DIARY_DIR, exist_ok=True)
    with open(os.path.join(DIARY_DIR, time.strftime("%Y-%m-%d", time.localtime(now)) + ".jsonl"), "a",
              encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def read_diary(day):
    """day = 'AAAA-MM-GG' -> lista di eventi."""
    out = []
    p = os.path.join(DIARY_DIR, day + ".jsonl")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


# ---------------- registrazione e clip video ----------------

def _rec_segments(t0, t1):
    """Spezzoni registrati (start_epoch, path) che possono coprire [t0, t1], ordinati."""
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
    """Crea un video mp4 (720p, H.264) dell'intervallo [t0, t1] dalla registrazione continua.
    Aspetta (fino a max_wait s) che lo spezzone che contiene t1 sia chiuso. Ritorna il path o None."""
    deadline = time.time() + max_wait
    while True:
        segs = _rec_segments(t0, t1)
        if any(st > t1 for st, _ in segs) or time.time() > deadline:
            break
        time.sleep(2)
    use = []
    for i, (st, p) in enumerate(segs):
        if i + 1 >= len(segs):
            break  # ultimo spezzone: ancora in scrittura, non leggibile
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

# SFace: stessa identita' se cosine >= ~0.363. Alziamo un filo per prudenza.
COSINE_THRESHOLD = 0.38
CAM_W, CAM_H = 1280, 720


class StreamReader:
    """Lettore per stream di rete (RTSP/HTTP) pensato per girare 24/7:
    - un thread legge di continuo e tiene SOLO l'ultimo frame (niente ritardo
      che si accumula quando il riconoscimento e' piu' lento dei 15 fps);
    - se lo stream cade (camera riavviata, Wi-Fi) si riconnette da solo."""

    def __init__(self, url):
        os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|stimeout;8000000")
        self.url = url
        self.frame, self.seq, self.stop = None, 0, False
        self.cond = threading.Condition()
        self.connected = False
        self.t = threading.Thread(target=self._loop, daemon=True)
        self.t.start()

    STALL_SECS = 10        # senza frame per piu' di cosi' -> riconnessione
    OFFLINE_ALERT_SECS = 300  # camera irraggiungibile da 5 min -> avviso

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
        """Avvisa (una volta) se la camera resta irraggiungibile troppo a lungo."""
        if not warned and lost_since is not None and time.time() - lost_since >= self.OFFLINE_ALERT_SECS:
            msg = (f"📷❌ CCTV: la camera non trasmette da {int((time.time() - lost_since) // 60)} minuti "
                   f"({time.strftime('%d/%m %H:%M')}). Staccata, senza corrente o senza Wi-Fi?")
            print("!! " + msg, flush=True)
            try:
                notify(msg)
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
                    notify(f"📷✅ CCTV: la camera è di nuovo online ({time.strftime('%d/%m %H:%M')}).")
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
    """--source (URL o indice) > variabile CCTV_SOURCE > --index."""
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


# ---------------- allarmi Telegram ----------------

def telegram_send(text, jpeg_bytes=None):
    """Invia un messaggio (con foto opzionale) via Bot API. Token/chat da env:
    CCTV_TG_TOKEN, CCTV_TG_CHAT. Se mancano, non fa nulla (allarme 'dormiente')."""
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


# ---------------- allarmi WhatsApp (OpenWA self-hosted sul Pi) ----------------

def _wa_cfg():
    url = os.environ.get("CCTV_WA_URL", "http://127.0.0.1:2785/api").strip().rstrip("/")
    key = os.environ.get("CCTV_WA_KEY", "").strip()
    sess = os.environ.get("CCTV_WA_SESSION", "").strip()
    chats = [c.strip() for c in os.environ.get("CCTV_WA_CHAT", "").split(",") if c.strip()]
    return url, key, sess, chats


def _msg_ids(obj):
    """Estrae gli id messaggio WhatsApp dalla risposta di OpenWA (formato non documentato: cerco ovunque)."""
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
    """Messaggio non consegnato (internet/WhatsApp giu'): lo salva, hal.py lo rispedisce appena possibile."""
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
    """Invia testo, foto+didascalia o video+didascalia via OpenWA ai chatId di CCTV_WA_CHAT
    (o a 'chats'). Env: CCTV_WA_URL, CCTV_WA_KEY, CCTV_WA_SESSION, CCTV_WA_CHAT.
    outbox=True: se l'invio fallisce il messaggio va in coda (allarmi: non devono perdersi).
    Ritorna la lista degli id dei messaggi inviati (vuota = niente inviato)."""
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
    """Sondaggio WhatsApp = 'pulsanti' da toccare (i veri pulsanti non funzionano piu' sui numeri normali).
    Una sola scelta. Ritorna gli id dei messaggi; i voti arrivano a hal.py via webhook."""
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


def notify(text, jpeg_bytes=None):
    """Manda l'avviso su tutti i canali configurati (Telegram e/o WhatsApp), in background.
    Su WhatsApp, se l'invio fallisce, il messaggio resta in coda e viene rispedito."""
    threading.Thread(target=telegram_send, args=(text, jpeg_bytes), daemon=True).start()
    threading.Thread(target=whatsapp_send, args=(text, jpeg_bytes), kwargs={"outbox": True}, daemon=True).start()


def make_detector(score=0.9):
    d = cv2.FaceDetectorYN.create(YUNET, "", (320, 320),
                                  score_threshold=score, nms_threshold=0.3, top_k=5000)
    return d


class PersonDetector:
    """Rilevatore di PERSONE (anche di spalle/senza volto): NanoDet-Plus 416 di OpenCV Zoo
    (COCO, Apache-2.0). Usiamo solo la classe 0 = 'person'. ~0.1 s a frame sul Pi 4."""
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
        """Ritorna lista di (x, y, w, h, conf) in coordinate del frame."""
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
        for o in outs:  # separo per forma: 80 colonne = classi, 32 = box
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
    """Rileva il volto nella foto scegliendo il piu' GRANDE che supera le soglie.
    rotations=1 (default): solo orientamento originale — le foto da telefono sono
    gia' dritte, e provare 90/180/270 fa "inventare" volti spuri (naso/bocca) nelle
    immagini capovolte. Aumenta a 4 solo se sai che le foto sono ruotate.
    Multi-scala + bordo: nei selfie ravvicinati il volto riempie la foto (o e' tagliato
    ai bordi) e YuNet lo perde; quindi provo anche l'immagine rimpicciolita e con un
    margine attorno, tenendo il rilevamento piu' sicuro.
    Ritorna (immagine, face_row, conf) oppure None."""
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


def embed(recognizer, frame, face_row):
    aligned = recognizer.alignCrop(frame, face_row)
    feat = recognizer.feature(aligned)
    return feat.copy()


def load_db(path=DB_PATH):
    """nome -> list[np.ndarray (1x128) float32]. Accetta anche il formato portabile
    (liste di float), cosi' il DB passa tra PC e Pi senza dipendere dalla versione di numpy."""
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
    os.replace(tmp, path)  # scrittura atomica: niente DB corrotto se manca la corrente


def best_match(recognizer, feat, db):
    """Ritorna (nome, score) del miglior match, o (None, best_score)."""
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


# ---------------- comandi ----------------

def cmd_enroll(args):
    detector, recognizer = make_detector(), make_recognizer()
    db = load_db()
    cap = open_camera(resolve_source(args))

    # Finestra GUI se disponibile e non forzata la cattura automatica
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
    # Anti-intruso: se la persona ha gia' campioni, tengo solo i nuovi che le somigliano
    # (evita di registrare per sbaglio chi passa nell'inquadratura durante la cattura).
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
    # Filtro coerenza: scarta i volti poco simili agli altri (persona diversa / sfondo)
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
    """Rilevatore di movimento economico: confronto con uno sfondo adattivo.
    'state' e' un dict con chiave 'bg'. Ritorna (c_e_movimento, area_px)."""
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
    """Camera coperta, girata, sfocata o abbagliata. Ogni 2 s confronta i BORDI dell'immagine (160x90)
    con un'inquadratura di riferimento che si aggiorna piano (luci, giorno/notte non contano).
    Misure (calibrate su immagini vere): normale = somiglianza 0.9+, girata 10% = ~0, coperta = contrasto ~0,
    sfocata = bordi < 30% del normale. Avvisa se dura CCTV_TAMPER_SECS (60 s) senza persone davanti."""
    REF = os.path.join(STATE_DIR, "tamper_ref.npy")

    def __init__(self):
        self.secs = cfg("TAMPER_SECS", 60.0)
        self.ref = np.load(self.REF) if os.path.exists(self.REF) else None
        self.mask = np.ones((90, 160), np.float32)
        self.mask[:6, :] = 0       # data/ora sovraimpressa dalla camera
        self.mask[78:, :20] = 0    # logo
        self.last = self.last_save = 0.0
        self.bad_since, self.alerted, self.reason, self.sim = None, False, "", 1.0

    def _feat(self, frame):
        g = cv2.cvtColor(cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(np.float32)
        mag = cv2.magnitude(cv2.Sobel(g, cv2.CV_32F, 1, 0), cv2.Sobel(g, cv2.CV_32F, 0, 1)) * self.mask
        return g, mag

    def check(self, frame, now, person_recent):
        """Ritorna None, ('allarme', motivo), ('ok', '') o ('nuovo', '')."""
        if now - self.last < 2.0:
            return None
        self.last = now
        g, mag = self._feat(frame)
        if self.ref is None:
            self.ref = mag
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
                if now - self.last_save > 600:
                    self.last_save = now
                    np.save(self.REF, self.ref)
            self.bad_since = None
            if self.alerted:
                self.alerted = False
                return ("ok", "")
            return None
        if person_recent and not self.alerted:
            self.bad_since = None  # qualcuno davanti all'obiettivo: normale
            return None
        if self.bad_since is None:
            self.bad_since, self.reason = now, reason
        if not self.alerted and now - self.bad_since >= self.secs:
            self.alerted = True
            return ("allarme", self.reason)
        if self.alerted and now - self.bad_since >= 900 and reason == "spostata o girata":
            self.ref, self.alerted, self.bad_since = mag, False, None  # nuova inquadratura stabile
            np.save(self.REF, self.ref)
            return ("nuovo", "")
        return None


def box_moving(mstate, box, min_frac=0.03):
    """True se dentro il riquadro (x,y,w,h) c'e' movimento: scarta 'persone' finte e ferme
    (cappotto appeso, poster) che il rilevatore potrebbe vedere."""
    m = mstate.get("mask")
    if m is None:
        return True
    x, y, w, h = [int(v) for v in box[:4]]
    roi = m[max(0, y):y + h, max(0, x):x + w]
    return roi.size > 0 and cv2.countNonZero(roi) / roi.size >= min_frac


class EventManager:
    """Salva gli eventi (foto, volti, video) in events/AAAA-MM-GG/ e manda gli avvisi
    in background, cosi' il riconoscimento non si blocca mai."""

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
                if poll:  # "Chi e'?" con i nomi da toccare (le risposte le gestisce hal.py)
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
    """Richieste dal bot WhatsApp (hal.py). Il DB lo scrive SOLO questo processo."""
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
                save_db(db, bk)  # per il comando 'annulla'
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

    # Allarme con DEBOUNCE: mai su un singolo frame. Scatta solo se un volto resta
    # SCONOSCIUTO per alert_secs di fila E nessuna persona nota compare nella finestra.
    alert_secs = getattr(args, "alert_secs", 4.0)
    alert_cooldown = getattr(args, "alert_cooldown", 120.0)
    unknown_since, last_unknown_seen, last_known_seen, last_alert = None, -1e9, -1e9, -1e9
    alert_frame, alert_score = None, 0.0
    unknown_feats, last_feat_t = [], 0.0
    tg_on = bool(os.environ.get("CCTV_TG_TOKEN") and os.environ.get("CCTV_TG_CHAT"))
    _u, _k, _s, _c = _wa_cfg()
    wa_on = bool(_k and _s and _c)
    print(f"[watch] allarmi Telegram: {'ATTIVI' if tg_on else 'no'} | WhatsApp: "
          f"{('ATTIVI -> ' + str(len(_c)) + ' chat') if wa_on else 'no'} | eventi in events/"
          f" | debounce {alert_secs:.0f}s, pausa {alert_cooldown:.0f}s | rilevatore persone: "
          f"{'SI' if pdet else 'no'} | notte {cfg('NIGHT', '23-6')}", flush=True)
    # Messaggio di avvio solo dopo un vero fermo (riavvio Pi/corrente), non ad ogni aggiornamento
    if (tg_on or wa_on) and time.time() - float(prev_status.get("t", 0) or 0) > 600:
        notify("✅ HAL 9000: sorveglianza attiva. Scrivete /aiuto per i comandi.")

    # Finestra GUI se disponibile; altrimenti modalita' TESTO (OpenCV headless, come sul Pi).
    use_window = not getattr(args, "no_window", False)
    if use_window:
        try:
            cv2.namedWindow("CCTV-AI", cv2.WINDOW_AUTOSIZE)
        except cv2.error:
            use_window = False
    snapdir = os.path.join(BASE, "live")
    if not use_window:
        os.makedirs(snapdir, exist_ok=True)

    # Gate di movimento: il riconoscimento (pesante) parte solo quando c'e' movimento.
    motion_on = getattr(args, "motion", False)
    min_area = getattr(args, "motion_area", 3000)
    cooldown = getattr(args, "cooldown", 3.0)
    mstate = {"bg": None}
    last_motion = -1e9

    # Auto-apprendimento: aggiunge campioni SOLO ad alta confidenza (anti-deriva)
    learn_on = getattr(args, "learn", False)
    learn_min = getattr(args, "learn_min", 0.50)
    learn_cap = getattr(args, "learn_cap", 50)
    learn_interval = getattr(args, "learn_interval", 15.0)
    last_learn = -1e9

    # Persone, diario, notte/armato
    seen_last = dict(prev_status.get("last_seen") or {})   # nome -> ultima volta visto
    info_last = {}                                          # nome -> ultimo avviso informativo
    person_last = float(prev_status.get("last_person", -1e9) or -1e9)
    nf_since, nf_last, nf_logged, nf_frame = None, -1e9, False, None  # persona SENZA volto (di spalle)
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
    try:
        while True:
            ok, frame = cap.read()
            now = time.time()
            if not ok:
                if stream:
                    if now - last_status >= 10:
                        last_status = now
                        write_status(now, False)
                    continue  # lo StreamReader si sta riconnettendo da solo
                break
            frames += 1
            if now - t_fps >= 10:
                fps, frames, t_fps = frames / (now - t_fps), 0, now
            if now - mode_t >= 2:
                mode, mode_t = get_mode(), now
            paused = now < mode["pause_until"]
            night = is_night(now)
            if now - last_queue >= 1.0:
                last_queue = now
                process_queue(frame, db)  # frame ancora "pulito" (senza riquadri)

            # --- gate di movimento (economico) ---
            if motion_on:
                moving, _ = detect_motion(frame, mstate, min_area)
                if moving:
                    last_motion = now
                active = (now - last_motion) <= cooldown
            else:
                active = True

            # --- riconoscimento volti + persone SOLO quando "attivo" ---
            results, persons = [], []
            if active:
                if pdet is not None and (now - last_pdet) >= 0.4:
                    last_pdet = now
                    persons = [p for p in pdet.detect(frame) if not motion_on or box_moving(mstate, p)]
                faces = detect_faces(detector, frame)
                for face in faces:
                    x, y, w, h = face[:4].astype(int)
                    feat = embed(recognizer, frame, face)
                    name, score = best_match(recognizer, feat, db)
                    if name:
                        color, label = (0, 200, 0), f"{name} ({score:.2f})"
                    else:
                        color, label = (0, 0, 255), f"SCONOSCIUTO ({score:.2f})"
                        if len(unknown_feats) < 20 and (now - last_feat_t) >= 0.3:
                            unknown_feats.append(feat.copy())
                            last_feat_t = now
                    results.append((name, score))
                    # auto-apprendimento sicuro: solo match molto sicuri, a intervalli, con tetto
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

                # --- persone note: diario + avviso informativo di notte / in modalita' fuori casa ---
                for n, s in results:
                    if not n:
                        continue
                    if now - seen_last.get(n, -1e9) > 120:
                        diary_log("visto", who=n, score=round(float(s), 2), night=night)
                        if (night or mode["armed"]) and not paused and now - info_last.get(n, -1e9) > 600:
                            info_last[n] = now
                            hhmm = time.strftime("%H:%M", time.localtime(now))
                            txt = (f"🌙 {n} alla porta alle {hhmm}." if night else
                                   f"🏠 {n} è entrato/a in casa alle {hhmm}. Se siete di nuovo a casa scrivete: disarmato")
                            events.event("noto", txt, frame.copy(), now, send=True, clip=False)
                    seen_last[n] = now

                # --- debounce allarme sconosciuto ---
                if any(n for n, _ in results):
                    last_known_seen = now
                    unknown_since, unknown_feats = None, []
                elif results:
                    if unknown_since is None:
                        unknown_since, alert_score = now, -1.0
                    last_unknown_seen = now
                    s_max = max(s for _, s in results)
                    if s_max >= alert_score or alert_frame is None:
                        alert_frame, alert_score = frame.copy(), s_max

                # --- persona SENZA volto (di spalle, cappuccio, buio) ---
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
                send = (armed or night) and not paused and (now - last_alert) >= alert_cooldown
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

            # --- camera coperta / girata / sfocata / abbagliata ---
            tev = tamper.check(frame, now, (now - person_last) < 15)
            if tev:
                kind, why = tev
                diary_log("camera_" + kind, motivo=why, sim=round(tamper.sim, 2))
                if kind == "allarme":
                    print(f"!! ALLARME: camera {why} (somiglianza {tamper.sim:.2f})", flush=True)
                    events.event("manomissione", f"📷⚠️ La camera sembra *{why}* da più di {tamper.secs:.0f} secondi "
                                 f"({time.strftime('%d/%m %H:%M')}). Controllate! Qui sotto cosa vede ora; "
                                 f"tra poco il video del momento in cui è successo.",
                                 frame.copy(), tamper.bad_since - 20, send=not paused, clip=True,
                                 video_caption="🎥 Video di quando la camera è stata coperta/spostata")
                elif kind == "ok" and not paused:
                    notify("📷✅ L'inquadratura della camera è tornata normale.")
                elif kind == "nuovo" and not paused:
                    notify("ℹ️ L'inquadratura della camera è diversa da 15 minuti: la prendo come nuova normalità. "
                           "Se qualcuno l'ha spostata, rimettetela com'era.")

            # presenza ogni 10 min (serve al controllo "nessun movimento per molte ore")
            if now - person_last < 1.0 and now - last_presence_log >= 600:
                last_presence_log = now
                diary_log("presenza", who=", ".join(sorted({n for n, _ in results if n})) or "persona")

            if unknown_since is not None and (now - last_unknown_seen) > 2.0:
                unknown_since, alert_frame, unknown_feats = None, None, []  # lo sconosciuto e' sparito: azzera
            if (unknown_since is not None and (now - unknown_since) >= alert_secs
                    and (now - last_known_seen) > alert_secs
                    and (now - last_alert) >= alert_cooldown and alert_frame is not None):
                last_alert = now
                send = not paused
                diary_log("sconosciuto", score=round(float(alert_score), 2), night=night, alert=send)
                msg = (f"⚠️ Persona NON riconosciuta alla porta ({time.strftime('%d/%m %H:%M:%S')}). "
                       f"Se la conoscete scrivete /nome e il suo nome (es. /nome Mario)")
                print(f"!! ALLARME: sconosciuto (score {alert_score:.2f}){'' if send else ' [in pausa]'}", flush=True)
                poll = None  # (sondaggio "Chi e'?" disattivato: l'utente preferisce i comandi /)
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
    """Prova il rilevatore di persone su immagini: stampa e salva *_persone.jpg accanto."""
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
    """Crea un video degli ultimi N secondi dalla registrazione (prova di make_clip)."""
    now = time.time()
    out = make_clip(now - args.secs, now, args.out)
    print("video:", out)


def cmd_notify_test(args):
    """Invia un avviso di prova (con l'ultima istantanea live, se c'e') su tutti i canali configurati."""
    snap = os.path.join(BASE, "live", "live.jpg")
    jpeg = open(snap, "rb").read() if os.path.exists(snap) else None
    text = args.text or f"🔔 Prova avviso CCTV ({time.strftime('%d/%m %H:%M:%S')})"
    print("Telegram:", telegram_send(text, jpeg))
    print("WhatsApp:", whatsapp_send(text, jpeg))


def main():
    p = argparse.ArgumentParser(description="CCTV-AI prototipo riconoscimento volti")
    sub = p.add_subparsers(dest="cmd", required=True)
    tp = sub.add_parser("notify-test", help="invia un avviso di prova su Telegram/WhatsApp")
    tp.add_argument("--text", default=None)
    pp = sub.add_parser("person-test", help="prova il rilevatore di persone su delle immagini")
    pp.add_argument("images", nargs="+")
    pp.add_argument("--conf", type=float, default=0.5)
    cp = sub.add_parser("clip", help="crea un video degli ultimi N secondi dalla registrazione")
    cp.add_argument("--secs", type=float, default=20)
    cp.add_argument("--out", default="/tmp/clip.mp4")
    for name in ("enroll", "enroll-folder", "watch", "list", "selftest"):
        sp = sub.add_parser(name)
        sp.add_argument("--index", type=int, default=0, help="indice webcam (default 0)")
        sp.add_argument("--source", default=None,
                        help="sorgente video: URL rtsp://... o indice webcam (default: env CCTV_SOURCE, poi --index)")
        if name == "enroll":
            sp.add_argument("--name", required=True, help="nome della persona")
            sp.add_argument("--shots", type=int, default=6, help="numero di scatti (modalita' finestra)")
            sp.add_argument("--auto", action="store_true", help="cattura automatica senza finestra (headless)")
            sp.add_argument("--seconds", type=int, default=10, help="durata cattura automatica (s)")
            sp.add_argument("--min-size", type=int, default=100, help="lato minimo del volto in px")
        if name == "enroll-folder":
            sp.add_argument("--name", required=True, help="nome della persona")
            sp.add_argument("--folder", required=True, help="cartella con le foto")
            sp.add_argument("--min-size", type=int, default=100, help="lato minimo del volto in px")
            sp.add_argument("--min-conf", type=float, default=0.7, help="confidenza minima rilevamento")
        if name == "watch":
            sp.add_argument("--no-window", action="store_true", help="modalita' testo senza finestra (OpenCV headless)")
            sp.add_argument("--seconds", type=int, default=0, help="stop automatico dopo N secondi (0=infinito)")
            sp.add_argument("--motion", action="store_true", help="attiva il riconoscimento solo quando c'e' movimento")
            sp.add_argument("--motion-area", type=int, default=3000, help="pixel minimi di movimento per attivarsi")
            sp.add_argument("--cooldown", type=float, default=3.0, help="secondi di riconoscimento dopo l'ultimo movimento")
            sp.add_argument("--learn", action="store_true", help="auto-apprendimento: salva campioni ad alta confidenza")
            sp.add_argument("--learn-min", type=float, default=0.50, help="soglia ALTA per auto-apprendere (anti-deriva)")
            sp.add_argument("--learn-cap", type=int, default=50, help="tetto massimo di campioni per persona")
            sp.add_argument("--learn-interval", type=float, default=15.0, help="secondi minimi tra due apprendimenti")
            sp.add_argument("--alert-secs", type=float, default=4.0,
                            help="secondi di SCONOSCIUTO continuo prima dell'allarme (debounce)")
            sp.add_argument("--alert-cooldown", type=float, default=120.0,
                            help="pausa minima tra due allarmi (s)")
            sp.add_argument("--no-person", action="store_true", help="disattiva il rilevatore di persone (NanoDet)")
    args = p.parse_args()
    {"enroll": cmd_enroll, "enroll-folder": cmd_enroll_folder, "watch": cmd_watch,
     "list": cmd_list, "selftest": cmd_selftest, "notify-test": cmd_notify_test,
     "person-test": cmd_person_test, "clip": cmd_clip}[args.cmd](args)


if __name__ == "__main__":
    main()
