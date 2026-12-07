#!/usr/bin/env python3
"""HAL 9000 — the CCTV's WhatsApp bot + scheduled tasks (hal.service service).

  - reads the WhatsApp group's messages (OpenWA, on the Pi) and answers commands
    (foto, video, stato, pausa, fuori casa, oggi, "è Mario", ...: write 'aiuto')
  - optional evening check (CCTV_RETURN_HOUR, off by default): warns if CCTV_WATCH_PERSON (default Nonna) went out
    and has not been seen coming back, with the photos of who went out
  - optional end-of-day summary (CCTV_SUMMARY_HOUR, off by default; 'oggi' shows it on request)
  - optional wellbeing check: warns if nobody walks in front of the camera for many hours during the day
    (CCTV_INACTIVITY_HOURS, off by default; window CCTV_DAY, default 8-22)
  - cleanup: continuous recordings kept CCTV_REC_DAYS (30) days, events CCTV_EVENT_DAYS (60),
    minimum free space CCTV_MIN_FREE_GB (100)

The face database is written ONLY by cctv.py: this bot passes it requests via queue/.
Usage: hal.py               (service)
       hal.py --summary     (print today's diary)
       hal.py --cleanup     (run the cleanup now)
"""
import json, os, re, shutil, sys, threading, time, urllib.parse, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cctv  # noqa: E402  (configuration, WhatsApp sending, video clips, diary)
from cctv import cfg, read_json, write_json, whatsapp_send  # noqa: E402

STATE = os.path.join(cctv.STATE_DIR, "hal_state.json")
TMP = os.path.join(cctv.STATE_DIR, "tmp")
POLL_SECS = 30  # messages arrive immediately via webhook; periodic polling is only a fallback
STOPWORDS = {"vero", "lui", "lei", "lo", "la", "il", "un", "una", "uno", "ok", "bello", "bella", "mio", "mia",
             "tuo", "tua", "suo", "sua", "qui", "li", "là", "lì", "ora", "tardi", "presto", "giusto", "sbagliato",
             "strano", "chi", "cosa", "questo", "questa", "quello", "quella", "sicuro", "normale", "tutto",
             "arrivata", "arrivato", "arrivati", "uscita", "uscito", "usciti", "tornata", "tornato", "tornati",
             "entrata", "entrato", "andata", "andato", "partita", "partito", "lui?", "lei?", "nessuno",
             "stata", "stato", "solo", "sola", "casa", "fuori", "dentro", "notte", "giorno", "pronto", "pronta",
             "possibile", "vero?", "grave", "falso", "un'altra", "un'altro", "uguale"}


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def hm(t):
    return time.strftime("%H:%M", time.localtime(t))


def dhm(t):
    return time.strftime("%d/%m %H:%M", time.localtime(t))


def day_window(name, default):
    try:
        a, b = (int(x) for x in cfg(name, default).split("-"))
        return a, b
    except ValueError:
        a, b = (int(x) for x in default.split("-"))
        return a, b


def daytime_secs(t0, t1, a, b):
    """Seconds between t0 and t1 that fall in the hour window [a, b) of each day."""
    tot, t = 0.0, t0
    while t < t1:
        lt = time.localtime(t)
        day0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        w0, w1 = day0 + a * 3600, day0 + b * 3600
        tot += max(0.0, min(t1, w1) - max(t, w0))
        t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + 1, 0, 0, 0, 0, 0, -1))
    return tot


# ---------------- diary ----------------

def summary(day, title):
    ev = cctv.read_diary(day)
    dd = f"{day[8:10]}/{day[5:7]}"
    seen = {}
    for e in ev:
        if e.get("ev") == "visto":
            seen.setdefault(e.get("who", "?"), []).append(e["h"][:5])
    persone = [e["h"][:5] for e in ev if e.get("ev") == "persona"]
    sconosciuti = [e["h"][:5] for e in ev if e.get("ev") == "sconosciuto"]
    notte = [f"{e['h'][:5]} {e.get('who', 'sconosciuto' if e['ev'] == 'sconosciuto' else 'persona di spalle')}"
             for e in ev if e.get("night") and e.get("ev") in ("visto", "persona", "sconosciuto")]
    act = [e for e in ev if e.get("ev") in ("visto", "persona", "presenza", "sconosciuto")]

    def lst(ts, n=12):
        return ", ".join(ts[:n]) + (f" … (+{len(ts) - n})" if len(ts) > n else "")

    out = [f"📋 *Diario {title}* ({dd})"]
    if not act:
        out.append("Nessuna persona vista davanti alla porta.")
        return "\n".join(out)
    for n, ts in sorted(seen.items(), key=lambda x: -len(x[1])):
        out.append(f"👤 {n}: {len(ts)} {'volta' if len(ts) == 1 else 'volte'} ({lst(ts)})")
    if persone:
        out.append(f"🚶 Persone senza volto visibile (di solito chi esce, di spalle): {len(persone)} ({lst(persone)})")
    out.append(f"⚠️ Sconosciuti: {len(sconosciuti)} ({lst(sconosciuti)})" if sconosciuti else "✅ Nessuno sconosciuto")
    if notte:
        out.append("🌙 Di notte: " + lst(notte, 8))
    out.append(f"🕐 Primo passaggio {act[0]['h'][:5]}, ultimo {act[-1]['h'][:5]}")
    return "\n".join(out)


def return_report(who, now):
    """(message, montage jpeg, last-seen time) if `who` was not seen again after someone went out; else (None, None, t)."""
    import cv2
    import numpy as np
    days = [time.strftime("%Y-%m-%d", time.localtime(now - 86400)), time.strftime("%Y-%m-%d", time.localtime(now))]
    ev = [e for d in days for e in cctv.read_diary(d) if float(e.get("t", 0)) <= now]
    seen = [float(e["t"]) for e in ev if e.get("ev") == "visto" and e.get("who") == who]
    if not seen:
        return None, None, None  # not seen for two days: the inactivity check covers that
    t0 = seen[-1]
    exits = []
    for e in ev:
        if e.get("ev") == "persona" and float(e["t"]) > t0:
            if not exits or float(e["t"]) - exits[-1][-1] > 180:  # one exit = events less than 3 min apart
                exits.append([float(e["t"])])
            else:
                exits[-1].append(float(e["t"]))
    if not exits:
        return None, None, t0

    def photo(t):
        d = os.path.join(cctv.EVENTS_DIR, time.strftime("%Y-%m-%d", time.localtime(t)))
        best = None
        for f in os.listdir(d) if os.path.isdir(d) else []:
            if f.endswith("_persona.jpg"):
                lt = time.localtime(t)
                try:
                    ft = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, int(f[:2]), int(f[2:4]), int(f[4:6]), 0, 0, -1))
                except ValueError:
                    continue
                if abs(ft - t) <= 10 and (best is None or abs(ft - t) < best[0]):
                    best = (abs(ft - t), os.path.join(d, f))
        return cv2.imread(best[1]) if best else None

    tiles = []
    for grp in exits[:3]:  # her own exit is most likely among the first ones after she was last seen
        img = next((p for p in (photo(t) for t in grp) if p is not None), None)
        if img is not None:
            img = cv2.resize(img, (640, 360), interpolation=cv2.INTER_AREA)
            cv2.rectangle(img, (0, 300), (640, 360), (0, 0, 0), -1)
            cv2.putText(img, "USCITA " + hm(grp[0]), (12, 343), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (0, 255, 255), 3)
            tiles.append(img)
    jpg = None
    if tiles:
        sep = np.full((360, 8, 3), 255, np.uint8)
        row = [tiles[0]]
        for t in tiles[1:]:
            row += [sep, t]
        ok, buf = cv2.imencode(".jpg", np.hstack(row), [cv2.IMWRITE_JPEG_QUALITY, 85])
        jpg = buf.tobytes() if ok else None
    quando = hm(t0) if time.localtime(t0).tm_yday == time.localtime(now).tm_yday else "ieri alle " + hm(t0)
    orari = ", ".join(hm(g[0]) for g in exits[:6]) + (" …" if len(exits) > 6 else "")
    name = ("la " + who) if who.lower() in ("nonna", "mamma", "zia") else who
    msg = (f"🏠❓ Non ho visto rientrare {name}. L'ultima volta l'ho vista alle {quando}; "
           f"dopo è uscito qualcuno di spalle ({orari}) e da allora non l'ho più vista.\n"
           + (f"{'Nelle foto' if len(tiles) > 1 else 'Nella foto'} chi è uscito: se era lei e non è ancora a casa, sentitela. " if jpg else "")
           + "Se invece è in casa, tutto ok: a volte non passa davanti alla camera.")
    return msg, jpg, t0


# ---------------- disk cleanup ----------------

def cleanup():
    now = time.time()

    def day_dirs(root):
        res = []
        if os.path.isdir(root):
            for d in sorted(os.listdir(root)):
                try:
                    res.append((time.mktime(time.strptime(d, "%Y-%m-%d")), os.path.join(root, d)))
                except ValueError:
                    pass
        return res

    for root, days in ((cctv.REC_DIR, cfg("REC_DAYS", 30)), (cctv.EVENTS_DIR, cfg("EVENT_DAYS", 60))):
        for t, p in day_dirs(root):
            if now - t > (days + 1) * 86400:
                shutil.rmtree(p, ignore_errors=True)
                log(f"[pulizia] cancellato {p} (oltre {days} giorni)")
    min_free = cfg("MIN_FREE_GB", 100.0)
    while shutil.disk_usage(cctv.BASE).free / 1e9 < min_free:
        dirs = day_dirs(cctv.REC_DIR)
        if len(dirs) <= 1:
            break
        shutil.rmtree(dirs[0][1], ignore_errors=True)
        log(f"[pulizia] poco spazio: cancellato {dirs[0][1]}")
    for d, days in ((cctv.DIARY_DIR, 400), (os.path.join(cctv.BASE, "alerts"), cfg("EVENT_DAYS", 60)),
                    (TMP, 1), (cctv.QUEUE_DIR, 1)):
        if os.path.isdir(d):
            for f in os.listdir(d):
                p = os.path.join(d, f)
                if os.path.isfile(p) and now - os.path.getmtime(p) > days * 86400:
                    os.remove(p)


# ---------------- bot ----------------

class Hal:
    def __init__(self):
        self.url, self.key, self.sess, self.chats = cctv._wa_cfg()
        self.lock = threading.Lock()
        self.st = read_json(STATE)
        self.st.setdefault("since", time.time())  # messages from before the first start are ignored
        self.st.setdefault("done", [])
        self.st.setdefault("enrolled", [])
        self.save()

    def save(self):
        with self.lock:
            write_json(STATE, self.st)

    def send_all(self, text, **kw):
        return whatsapp_send(text, chats=self.chats, **kw)

    def reply(self, chat, text, jpg=None, video=None):
        return whatsapp_send(text, jpeg_bytes=jpg, video_path=video, chats=[chat])

    # ----- reading messages -----
    def fetch(self, chat):
        q = urllib.parse.urlencode({"chatId": chat, "limit": 25})
        req = urllib.request.Request(f"{self.url}/sessions/{self.sess}/messages?{q}", headers={"X-API-Key": self.key})
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.loads(r.read())
        return d.get("messages", []) if isinstance(d, dict) else d

    def poll(self):
        for chat in self.chats:
            try:
                msgs = self.fetch(chat)
            except Exception as ex:
                log("[poll] OpenWA non risponde:", ex)
                return
            for m in sorted(msgs, key=lambda m: float(m.get("timestamp") or 0)):
                self.accept(chat, m)

    def accept(self, chat, m):
        """Message from the group (via webhook or periodic polling): runs / commands, only once.
        Also accepts messages written from the bot's own phone (outgoing) if they start with '/':
        the bot itself never sends messages that start with a slash."""
        if chat not in self.chats:
            return  # only the configured group can give commands
        ids = {str(v) for k in ("waMessageId", "messageId", "id") for v in [find_key(m, k)] if v}
        keys = ids | id_tokens(ids)
        if not ids:
            return
        ts = float(find_key(m, "timestamp") or time.time())
        ts = ts / 1000 if ts > 1e12 else ts
        with self.lock:
            done = set(self.st["done"])
            if keys & done or ts < self.st["since"] - 2:
                return
            self.st["done"] = (self.st["done"] + sorted(keys))[-800:]
        self.save()
        body = str(find_key(m, "body") or "").strip()
        out = find_key(m, "direction") == "outgoing" or find_key(m, "fromMe") is True
        if not body or len(body) > 60 or (out and not body.startswith("/")):
            return
        threading.Thread(target=self.handle, args=(chat, body, m), daemon=True).start()

    def handle(self, chat, body, m):
        low = re.sub(r"\s+", " ", body.lower()).strip(" .!?")
        if not low.startswith("/"):
            return  # only slash commands: /foto, /stato... (chatter in the group is ignored)
        low = re.sub(r"@\S+", "", low[1:]).strip()
        for pat, fn in COMMANDS:
            mm = re.fullmatch(pat, low)
            if mm:
                log(f"[comando] {m.get('chatName') or '?'}: {low}")
                try:
                    fn(self, chat, mm, m, body)
                except Exception as ex:
                    log("[comando] errore:", ex)
                    self.reply(chat, f"🤖 Ops, errore: {ex}")
                return

    # ----- commands -----
    def c_aiuto(self, chat, *_):
        self.reply(chat, "\n".join([
            "🤖 *HAL 9000 — comandi* (scriveteli con la barra davanti)",
            "/foto — foto dalla camera adesso",
            "/video — video degli ultimi 20 secondi (/video 60 = ultimo minuto)",
            "/stato — come sta il sistema",
            "/oggi · /ieri — diario della giornata",
            "/pausa 2h — niente avvisi per 2 ore (anche /pausa 30m, /pausa 1g) · /riprendi",
            "/fuori — casa vuota: avviso per CHIUNQUE passi, anche di spalle · /casa — torna normale",
            "/nome Mario — dopo un allarme: la persona sconosciuta è Mario, imparo a riconoscerla · /annulla",
            "/persone — chi conosco",
            "/aiuto — questo elenco"]))

    def c_foto(self, chat, *_):
        rid = uuid.uuid4().hex[:8]
        req = os.path.join(cctv.QUEUE_DIR, f"snap-{rid}.req")
        jpg = os.path.join(cctv.QUEUE_DIR, f"snap-{rid}.jpg")
        open(req, "w").close()
        for _ in range(30):
            if os.path.exists(jpg):
                break
            time.sleep(0.5)
        if not os.path.exists(jpg):
            try:
                os.remove(req)
            except OSError:
                pass
            self.reply(chat, "📷❌ La camera non risponde in questo momento.")
            return
        data = open(jpg, "rb").read()
        os.remove(jpg)
        self.reply(chat, f"📷 {dhm(time.time())}", jpg=data)

    def c_video(self, chat, mm, *_):
        n = max(5, min(int(mm.group(1) or 20), 60))
        self.reply(chat, f"⏳ Preparo il video degli ultimi {n} secondi...")
        now = time.time()
        os.makedirs(TMP, exist_ok=True)
        clip = cctv.make_clip(now - n, now, os.path.join(TMP, f"video-{uuid.uuid4().hex[:6]}.mp4"), max_wait=25)
        if not clip:
            self.reply(chat, "🎥❌ Video non disponibile: la registrazione non sta funzionando.")
            return
        self.reply(chat, f"🎥 Ultimi {n} secondi ({dhm(now)})", video=clip)
        os.remove(clip)

    def c_stato(self, chat, *_):
        now = time.time()
        s = read_json(cctv.STATUS_FILE)
        fresh = now - float(s.get("t", 0) or 0) < 60
        cam = ("✅ collegata" if s.get("connected") else "❌ NON trasmette") if fresh else "❌ il riconoscimento non risponde"
        days = sorted(d for d in os.listdir(cctv.REC_DIR)) if os.path.isdir(cctv.REC_DIR) else []
        segs = [os.path.getmtime(p) for d in days[-2:] for p in  # (tomorrow's folder is already prepared, empty)
                [os.path.join(cctv.REC_DIR, d, f) for f in os.listdir(os.path.join(cctv.REC_DIR, d))]]
        rec_ok = bool(segs) and now - max(segs) < 60
        ndays = sum(1 for d in days if os.listdir(os.path.join(cctv.REC_DIR, d)))
        free = shutil.disk_usage(cctv.BASE).free / 1e9
        mode = cctv.get_mode()
        avvisi = f"⏸️ in pausa fino al {dhm(mode['pause_until'])}" if now < mode["pause_until"] else "🔔 attivi"
        modo = ("🚪 fuori casa" + (" (avviso per chiunque)" if cfg("ALERT_NOFACE", 0) else "")) if mode["armed"] else "🏠 normale"
        seen = s.get("last_seen") or {}
        last = "nessuno ancora"
        if seen:
            n, t = max(seen.items(), key=lambda x: x[1])
            last = f"{n} il {dhm(t)}"
        lp = float(s.get("last_person", 0) or 0)
        if lp > 0 and (not seen or lp - max(seen.values()) > 60):
            last = f"una persona (senza volto) il {dhm(lp)}"
        up = float(open("/proc/uptime").read().split()[0])
        h = read_json(os.path.join(cctv.STATE_DIR, "health.json"))
        salute = "non ancora controllata"
        if h and now - float(h.get("t", 0) or 0) < 1800:
            parts = []
            if "temp" in h:
                parts.append(f"{h['temp']:.0f} °C")
            thr = int(h.get("throttled", 0) or 0)
            parts.append("⚠️ alimentazione insufficiente" if thr & 0x1 else
                         "alimentazione ok (cali in passato)" if thr & 0x10000 else "alimentazione ok")
            if "smart" in h:
                parts.append(f"SSD {'ok' if h['smart'] == 'PASSED' else '⚠️ ' + h['smart']}"
                             + (f" (vita {h['ssd_life']}%)" if "ssd_life" in h else ""))
            salute = ("⚠️ " if h.get("problems") else "✅ ") + ", ".join(parts)
        self.reply(chat, "\n".join([
            f"🤖 *HAL 9000 — stato* ({dhm(now)})",
            f"📷 Camera: {cam}",
            f"🧠 Conosco: " + (", ".join(s.get("db", {})) or "nessuno"),
            f"🎥 Registrazione: {'✅ attiva' if rec_ok else '❌ ferma'} — {ndays} giorni salvati, {free:.0f} GB liberi",
            f"Avvisi: {avvisi} · Modalità: {modo}",
            f"👀 Ultima persona vista: {last}",
            f"🩺 Raspberry: {salute}",
            f"⏱️ Raspberry acceso da {int(up // 86400)} g {int(up % 86400 // 3600)} h"]))

    def _set_mode(self, **kw):
        m = read_json(cctv.MODE_FILE)
        m.update(kw)
        write_json(cctv.MODE_FILE, m)

    def c_pausa(self, chat, mm, *_):
        n = int(mm.group(1) or 1)
        unit = (mm.group(2) or "h")[0]
        secs = min(n * {"h": 3600, "o": 3600, "m": 60, "g": 86400}[unit], 7 * 86400)
        until = time.time() + secs
        self._set_mode(pause_until=until)
        self.reply(chat, f"⏸️ Avvisi in pausa fino al {dhm(until)}. Registrazione e diario continuano. "
                         f"Scrivete /riprendi per riattivarli prima.")

    def c_riprendi(self, chat, *_):
        self._set_mode(pause_until=0)
        self.reply(chat, "▶️ Avvisi di nuovo attivi.")

    def c_fuori(self, chat, *_):
        self._set_mode(armed=True)
        if cfg("ALERT_NOFACE", 0):
            self.reply(chat, "🚪 Modalità *FUORI CASA*: avviso per chiunque passi davanti alla porta, anche di spalle "
                             "o al buio. Quando rientrate scrivete /casa")
        else:
            self.reply(chat, "🚪 Modalità *FUORI CASA* segnata. Gli avvisi restano solo per i volti *sconosciuti*, "
                             "come sempre. Quando rientrate scrivete /casa")

    def c_casa(self, chat, *_):
        self._set_mode(armed=False)
        self.reply(chat, "🏠 Modalità normale: avviso solo per i volti sconosciuti.")

    def c_oggi(self, chat, *_):
        self.reply(chat, summary(time.strftime("%Y-%m-%d"), "di oggi"))

    def c_ieri(self, chat, *_):
        self.reply(chat, summary(time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400)), "di ieri"))

    def c_persone(self, chat, *_):
        db = read_json(cctv.STATUS_FILE).get("db", {})
        self.reply(chat, "🧠 Conosco: " + (", ".join(db) or "nessuno") +
                   "\nPer aggiungere qualcuno: dopo un allarme scrivete /nome e il nome (es. /nome Mario).")

    def _queue(self, kind, data, wait=20):
        rid = uuid.uuid4().hex[:8]
        p = os.path.join(cctv.QUEUE_DIR, f"{kind}-{rid}.json")
        write_json(p, data)
        done = p[:-5] + ".done"
        for _ in range(wait * 2):
            if os.path.exists(done):
                res = read_json(done)
                os.remove(done)
                return res
            time.sleep(0.5)
        return None

    def c_enroll(self, chat, mm, m, body):
        words = mm.group(1).split()
        if len(words) == 2 and words[0] in ("il", "la", "lo", "l'"):
            words = words[1:]  # "è il postino" -> Postino
        name = " ".join(w.capitalize() for w in words)
        if (name.split()[0].lower() in STOPWORDS or not re.fullmatch(r"[A-Za-zÀ-ÿ' ]{2,25}", name)):
            self.reply(chat, "🤔 Non sembra un nome. Scrivete per esempio: /nome Mario")
            return
        alerts = self._open_alerts()
        blob = json.dumps(m, ensure_ascii=False)
        pick = None
        for a in reversed(alerts):  # 1) reply (quote) to an alert message
            if id_tokens(a.get("wa", [])) & set(re.findall(r"[A-Za-z0-9-]{16,}", blob)):
                pick = a
                break
        pend = self.st.get("pending_new") or {}
        if pick is None and time.time() - pend.get("t", 0) < 24 * 3600:  # 2) tapped "Persona nuova"
            pick = next((a for a in alerts if a["id"] == pend.get("alert")), None)
        if pick is None:  # 3) otherwise the latest alert of the last 3 hours
            recent = [a for a in alerts if time.time() - a["t"] < 3 * 3600]
            pick = recent[-1] if recent else None
        if pick is None:
            self.reply(chat, "🤔 Non trovo allarmi recenti di persone sconosciute da associare a quel nome. "
                             "Scrivete /nome Mario subito dopo l'allarme.")
            return
        self.st["pending_new"] = None
        self._enroll_alert(chat, name, pick)

    def _open_alerts(self):
        return [a for a in read_json(cctv.ALERTS_FILE, []) if a.get("kind") == "sconosciuto"
                and a.get("npy") and os.path.exists(a["npy"]) and a["id"] not in self.st["enrolled"]]

    def _enroll_alert(self, chat, name, pick):
        known = {n.lower(): n for n in read_json(cctv.STATUS_FILE).get("db", {})}
        name = known.get(name.lower(), name)
        res = self._queue("enroll", {"name": name, "npy": pick["npy"], "alert": pick["id"]})
        if not res or not res.get("ok"):
            self.reply(chat, f"❌ Non sono riuscito a registrare {name}" + (f": {res.get('error')}" if res else
                                                                             " (il riconoscimento non risponde)."))
            return
        self.st["enrolled"] = (self.st["enrolled"] + [pick["id"]])[-200:]
        self.st["last_enroll"] = {"t": time.time(), "name": name}
        self.save()
        nuovo = "Ora riconosco" if res.get("total") == res.get("added") else "Ho aggiunto campioni a"
        self.reply(chat, f"✅ {nuovo} *{name}* (allarme delle {hm(pick['t'])}, {res.get('added')} immagini del volto). "
                         f"Le prossime volte lo imparo meglio da solo. Se ho sbagliato persona scrivete /annulla")

    def c_annulla(self, chat, *_):
        le = self.st.get("last_enroll")
        if not le or time.time() - le["t"] > 24 * 3600:
            self.reply(chat, "🤔 Non c'è nessuna registrazione recente da annullare.")
            return
        res = self._queue("undo", {})
        if res and res.get("ok"):
            self.st["last_enroll"] = None
            self.save()
            self.reply(chat, f"↩️ Annullato: ho dimenticato l'ultima registrazione ({le['name']}).")
        else:
            self.reply(chat, "❌ Non riesco ad annullare (già annullata?).")

    # ----- "buttons": WhatsApp polls -----
    def c_menu(self, chat, *_):
        ids = cctv.whatsapp_poll("🤖 HAL 9000 — tocca cosa vuoi (per ripetere la stessa: togli la spunta e rimettila)",
                                 list(MENU), chats=[chat])
        self.st["menu_polls"] = (self.st.get("menu_polls", []) + ids)[-40:]
        self.save()

    def on_webhook(self, payload):
        ev = payload.get("event") if isinstance(payload, dict) else None
        if ev in ("message.received", "message.sent"):
            os.makedirs(TMP, exist_ok=True)
            write_json(os.path.join(TMP, "webhook-esempio.json"), payload)  # for diagnostics
            data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            self.accept(str(find_key(data, "chatId") or ""), data)
            return
        if ev and ev != "poll.vote":
            return
        pid, sel = find_key(payload, "pollMessageId"), find_key(payload, "selectedOptions") or []
        if not pid or not sel:
            return  # checkmark removed: nothing to do
        opt = sel[0] if isinstance(sel[0], str) else (sel[0].get("name") or sel[0].get("text") or "")
        key = f"{pid}|{find_key(payload, 'voterId')}|{opt}|{find_key(payload, 'timestamp')}"
        with self.lock:
            seen = self.st.setdefault("votes", [])
            if key in seen:
                return
            seen.append(key)
            del seen[:-200]
        self.save()
        chat = find_key(payload, "chatId")
        chat = chat if chat in self.chats else self.chats[0]
        ptoks = id_tokens([pid]) | {pid}
        log(f"[pulsante] {opt}")
        if ptoks & (id_tokens(self.st.get("menu_polls", [])) | set(self.st.get("menu_polls", []))):
            cmd = MENU.get(opt)
            if cmd:
                self.handle(chat, cmd, {"chatName": "pulsante"})
            return
        for a in reversed(read_json(cctv.ALERTS_FILE, [])):
            if a.get("poll") and ptoks & (id_tokens(a["poll"]) | set(a["poll"])):
                self.alert_vote(chat, a, opt)
                return
        log(f"[pulsante] sondaggio non riconosciuto: {pid}")

    def alert_vote(self, chat, a, opt):
        if opt == cctv.POLL_IGNORE:
            self.reply(chat, f"👍 Ok, la persona delle {hm(a['t'])} resta sconosciuta.")
        elif opt == cctv.POLL_NEW:
            self.st["pending_new"] = {"t": time.time(), "alert": a["id"]}
            self.save()
            self.reply(chat, f"✍️ Scrivete il nome così: *è Mario* — e la registro (persona delle {hm(a['t'])}).")
        elif opt.startswith("È "):
            if a["id"] in self.st["enrolled"]:
                self.reply(chat, f"ℹ️ La persona delle {hm(a['t'])} è già stata registrata. Per cambiare: *annulla*.")
            elif not (a.get("npy") and os.path.exists(a["npy"])):
                self.reply(chat, "❌ Non ho più le immagini del volto di quell'allarme.")
            else:
                self._enroll_alert(chat, opt[2:].strip(), a)

    def ensure_webhook(self):
        url = f"http://{cfg('HOOK_HOST', '172.17.0.1')}:{cfg('HOOK_PORT', 8787)}/hook/{self.st['hook_token']}"
        base = f"{self.url}/sessions/{self.sess}/webhooks"
        hdr = {"X-API-Key": self.key, "Content-Type": "application/json"}
        with urllib.request.urlopen(urllib.request.Request(base, headers=hdr), timeout=20) as r:
            d = json.loads(r.read() or b"[]")
        hooks = d if isinstance(d, list) else (d.get("webhooks") or d.get("data") or [])
        events = ["message.received", "message.sent", "poll.vote"]
        for h in hooks:
            if isinstance(h, dict) and h.get("url") == url:
                if set(h.get("events") or []) >= set(events):
                    return "già registrato"
                req = urllib.request.Request(f"{base}/{h['id']}", headers=hdr, method="DELETE")
                urllib.request.urlopen(req, timeout=20).read()  # old events: recreate it
        body = json.dumps({"url": url, "events": events}).encode()
        with urllib.request.urlopen(urllib.request.Request(base, data=body, headers=hdr), timeout=20) as r:
            r.read()
        return "registrato"

    def serve_webhook(self):
        hal = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(min(n, 1_000_000))
                ok = self.path == f"/hook/{hal.st['hook_token']}"
                self.send_response(200 if ok else 404)
                self.end_headers()
                if ok:
                    try:
                        threading.Thread(target=hal.on_webhook, args=(json.loads(body or b"{}"),), daemon=True).start()
                    except ValueError:
                        pass

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer((cfg("HOOK_HOST", "172.17.0.1"), cfg("HOOK_PORT", 8787)), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

    # ----- scheduled tasks -----
    def tick(self):
        now = time.time()
        lt = time.localtime(now)
        today = time.strftime("%Y-%m-%d", lt)
        h = cfg("SUMMARY_HOUR", -1)  # off by default: the family prefers the "not back home" check below
        if 0 <= h == lt.tm_hour and self.st.get("summary_day") != today:
            self.st["summary_day"] = today
            self.save()
            self.send_all(summary(today, "di oggi"))
        self.check_return(now, lt, today)
        self.wellness(now)
        if now - getattr(self, "outbox_t", 0) > 60:
            self.outbox_t = now
            self.flush_outbox(now)
        if now - self.st.get("cleanup_t", 0) > 3600:
            self.st["cleanup_t"] = now
            self.save()
            cleanup()

    def flush_outbox(self, now):
        """Resends the alerts that cctv.py failed to deliver (oldest first).
        At the first send that fails it stops and retries on the next round; drops them after 24 hours."""
        d = cctv.OUTBOX_DIR
        if not os.path.isdir(d):
            return
        for f in sorted(x for x in os.listdir(d) if x.endswith(".json")):
            p = os.path.join(d, f)
            item = read_json(p)
            jpg = item.get("jpg")
            t = float(item.get("t", 0) or 0)
            if not item or now - t > 86400:
                log(f"[coda] scartato avviso troppo vecchio: {f}")
            else:
                video = item.get("video")
                if video and not os.path.exists(video):
                    video = None
                img = open(jpg, "rb").read() if jpg and os.path.exists(jpg) else None
                text = f"⏱️ Inviato in ritardo (avviso delle {dhm(t)}):\n{item.get('text', '')}"
                if not whatsapp_send(text, jpeg_bytes=img if not video else None, video_path=video,
                                     chats=[item["chat"]] if item.get("chat") else None):
                    return
                log(f"[coda] avviso delle {dhm(t)} consegnato in ritardo")
            for x in (p, jpg):
                if x and os.path.exists(x):
                    os.remove(x)

    def check_return(self, now, lt, today):
        """Evening check (CCTV_RETURN_HOUR, default 21): has CCTV_WATCH_PERSON (default Nonna) come back home?
        The camera faces the door from inside: a recognized face = she is facing into the house (came in or
        walks around inside); a person seen from behind = someone going out. If after her last sighting
        someone went out and she has not been seen since, the group gets the photos of who went out.
        Silent otherwise. When she is seen again, a short 'she is back' message follows."""
        who = cfg("WATCH_PERSON", "Nonna")
        h = cfg("RETURN_HOUR", -1)  # off by default: 2026-12-06 it said Nonna was out while she was home
        if not who or h < 0:
            return
        w = self.st.get("return_wait")
        if w:
            back = float((read_json(cctv.STATUS_FILE).get("last_seen") or {}).get(who, 0) or 0)
            if back > w["seen"] + 1:
                self.st["return_wait"] = None
                self.save()
                if not cctv.is_night(back):  # at night cctv.py already says who came in
                    name = ("La " + who) if who.lower() in ("nonna", "mamma", "zia") else who
                    self.send_all(f"✅ {name} è a casa: l'ho vista alle {hm(back)}.")
            elif now - w["t"] > 86400:
                self.st["return_wait"] = None
                self.save()
        if h != lt.tm_hour or self.st.get("return_day") == today:
            return
        self.st["return_day"] = today
        self.save()
        mode = cctv.get_mode()
        if mode["armed"] or now < mode["pause_until"]:
            return  # house marked empty or alerts paused: the family already knows
        msg, jpg, seen = return_report(who, now)
        if msg:
            log(f"[rientro] {who} non vista rientrare (ultima volta {dhm(seen)})")
            self.send_all(msg, jpeg_bytes=jpg)
            self.st["return_wait"] = {"t": now, "seen": seen}
            self.save()

    def wellness(self, now):
        hours = cfg("INACTIVITY_HOURS", 0.0)  # off by default: the group gets only unknown faces
        if hours <= 0:
            return
        s = read_json(cctv.STATUS_FILE)
        if now - float(s.get("t", 0) or 0) > 120 or not s.get("connected"):
            return  # camera or recognition stopped: the watchdog handles it
        last = max(float(s.get("last_person", 0) or 0), self.st["since"])
        mode = cctv.get_mode()
        paused = now < mode["pause_until"]
        flag = self.st.get("inact_for")
        if flag and last > flag + 1:
            self.st["inact_for"] = None
            self.save()
            if not paused:
                seen = s.get("last_seen") or {}
                who = [n for n, t in seen.items() if abs(t - last) < 300]
                self.send_all(f"✅ Di nuovo qualcuno davanti alla porta alle {hm(last)}" +
                              (f" ({', '.join(who)})." if who else "."))
            return
        if flag or mode["armed"] or paused:
            return
        a, b = day_window("DAY", "8-22")
        if daytime_secs(last, now, a, b) >= hours * 3600:
            self.st["inact_for"] = last
            self.save()
            self.send_all(f"ℹ️ Non vedo nessuno davanti alla porta da {hours:.0f} ore di giorno "
                          f"(ultima volta: {dhm(last)}). Tutto bene? Se in casa non c'è nessuno scrivete "
                          f"/fuori, oppure /pausa 1g")


def find_key(obj, key):
    """First value of 'key' anywhere inside nested dicts/lists (the webhook format is undocumented)."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        obj = list(obj.values())
    if isinstance(obj, list):
        for v in obj:
            r = find_key(v, key)
            if r is not None:
                return r
    return None


def id_tokens(ids):
    """'Unique' parts of WhatsApp message ids (e.g. 3EB0904854C131A862FC0E), to compare them
    even when they arrive written in different formats."""
    return {t for i in ids for t in str(i).split("_") if len(t) >= 16 and "@" not in t}


# Menu buttons (poll options) -> command
MENU = {
    "📷 Foto adesso": "foto",
    "🎥 Video ultimi 20 secondi": "video",
    "ℹ️ Stato del sistema": "stato",
    "📋 Diario di oggi": "oggi",
    "⏸️ Pausa avvisi 2 ore": "pausa 2h",
    "▶️ Riprendi avvisi": "riprendi",
    "🚪 Fuori casa (casa vuota)": "fuori casa",
    "🏠 A casa": "a casa",
}

COMMANDS = [
    (r"(?:aiuto|help|comandi|menu|menù|start|\?)", Hal.c_aiuto),
    (r"(?:foto|foto adesso|fammi vedere)", Hal.c_foto),
    (r"video(?: (\d+))?(?: ?s| secondi)?", Hal.c_video),
    (r"(?:stato|status|come stai)", Hal.c_stato),
    (r"pausa(?: (\d+) ?(h|ora|ore|m|min|minuti|minuto|g|giorno|giorni))?", Hal.c_pausa),
    (r"(?:riprendi|riattiva|avvisi on)", Hal.c_riprendi),
    (r"(?:fuori|fuori casa|armato|arma|casa vuota)", Hal.c_fuori),
    (r"(?:casa|a casa|disarmato|disarma|siamo a casa)", Hal.c_casa),
    (r"(?:oggi|diario|diario oggi)", Hal.c_oggi),
    (r"(?:ieri|diario ieri)", Hal.c_ieri),
    (r"(?:persone|chi conosci)", Hal.c_persone),
    (r"(?:nome|è|e'|e’|é|e`) ?([a-zà-ÿ']+(?: [a-zà-ÿ']+)?)", Hal.c_enroll),
    (r"annulla", Hal.c_annulla),
]


def main():
    if "--summary" in sys.argv:
        print(summary(time.strftime("%Y-%m-%d"), "di oggi"))
        return
    if "--cleanup" in sys.argv:
        cleanup()
        return
    for d in (cctv.STATE_DIR, cctv.QUEUE_DIR, TMP):
        os.makedirs(d, exist_ok=True)
    hal = Hal()
    wa = bool(hal.key and hal.sess and hal.chats)
    log(f"HAL 9000 avviato: WhatsApp {'ATTIVO' if wa else 'NON configurato (solo compiti programmati)'}")
    if wa:
        if not hal.st.get("hook_token"):
            hal.st["hook_token"] = uuid.uuid4().hex
            hal.save()
        try:
            hal.serve_webhook()
            log("[pulsanti] webhook", hal.ensure_webhook())
        except Exception as ex:
            log("[pulsanti] NON attivi (rispondo solo ai comandi scritti):", ex)
    last_tick = 0.0
    while True:
        if wa:
            try:
                hal.poll()
            except Exception as ex:
                log("[poll] errore:", ex)
        if time.time() - last_tick >= 30:
            last_tick = time.time()
            try:
                hal.tick()
            except Exception as ex:
                log("[tick] errore:", ex)
        time.sleep(POLL_SECS)


if __name__ == "__main__":
    main()
