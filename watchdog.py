#!/usr/bin/env python3
"""Watchdog CCTV-AI: gira ogni 5 minuti (systemd timer) e avvisa via EMAIL se qualcosa non va.

Controlli:
  - servizio cctv.service attivo
  - camera raggiungibile (porta RTSP 554). Se non risponde, la cerca in rete tramite il
    suo MAC: se ha cambiato IP aggiorna cctv.env, riavvia la CCTV e lo comunica.
  - bot WhatsApp (OpenWA) collegato (stato sessione 'ready')
  - registrazione continua attiva (cctv-rec: file nuovi negli ultimi 2 min) e bot HAL (hal.service)
  - salute del Raspberry: temperatura, sottotensione, SSD (SMART, usura), spazio libero
    (scrive state/health.json, mostrato dal comando /stato)
Un problema viene segnalato solo se dura 2 controlli di fila (~10 min), una volta sola;
quando si risolve arriva l'email "risolto".

Configurazione email: ~/.cctv-mail (creato da setup-mail.sh), righe KEY=VALUE:
  MAIL_USER=tuo@gmail.com   MAIL_PASS=<password per le app>   MAIL_TO=destinatario
Uso:  watchdog.py            (controllo normale)
      watchdog.py --test     (invia una email di prova)
"""
import json, os, re, socket, smtplib, subprocess, sys, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage

BASE = os.path.dirname(os.path.abspath(__file__))
ENV = os.path.join(BASE, "cctv.env")
STATE = os.path.join(BASE, "watchdog_state.json")
MAILCFG = os.path.expanduser("~/.cctv-mail")
CONFIRM_RUNS = 2


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def read_kv(path):
    d = {}
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                d[k.strip()] = v.strip()
    return d


CAMERA_MAC = read_kv(ENV).get("CCTV_CAMERA_MAC", "").lower()  # per ritrovare la camera se cambia IP


def send_mail(subject, body):
    cfg = read_kv(MAILCFG)
    user, pw, to = cfg.get("MAIL_USER"), cfg.get("MAIL_PASS"), cfg.get("MAIL_TO") or cfg.get("MAIL_USER")
    if not (user and pw):
        log(f"[mail] non configurata, avrei inviato: {subject}")
        return False
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = f"HAL 9000 CCTV <{user}>", to, subject
    m.set_content(body + f"\n\n-- HAL 9000 (Raspberry Pi CCTV, {socket.gethostname()}) {time.strftime('%d/%m/%Y %H:%M')}")
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(user, pw.replace(" ", ""))
            s.send_message(m)
        log(f"[mail] inviata: {subject}")
        return True
    except Exception as ex:
        log(f"[mail] ERRORE invio: {ex}")
        return False


def wa_notify(text):
    env = read_kv(ENV)
    url, key, sess, chats = (env.get("CCTV_WA_URL", "http://127.0.0.1:2785/api").rstrip("/"),
                             env.get("CCTV_WA_KEY"), env.get("CCTV_WA_SESSION"),
                             [c for c in env.get("CCTV_WA_CHAT", "").split(",") if c.strip()])
    for chat in chats:
        try:
            req = urllib.request.Request(f"{url}/sessions/{sess}/messages/send-text",
                                         data=json.dumps({"chatId": chat.strip(), "text": text}).encode(),
                                         headers={"Content-Type": "application/json", "X-API-Key": key})
            urllib.request.urlopen(req, timeout=30).read()
        except Exception as ex:
            log(f"[wa] invio fallito: {ex}")


# ---------------- controlli ----------------

def check_service(unit="cctv"):
    r = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True)
    st = r.stdout.strip()
    return st == "active", f"servizio {unit}: {st}"


def check_recording():
    """Servizio attivo E file nuovi negli ultimi 2 minuti."""
    ok, detail = check_service("cctv-rec")
    if not ok:
        return ok, detail
    rec = os.path.join(BASE, "rec")
    newest = 0.0
    if os.path.isdir(rec):
        for d in sorted(os.listdir(rec))[-2:]:
            for f in os.listdir(os.path.join(rec, d)):
                newest = max(newest, os.path.getmtime(os.path.join(rec, d, f)))
    if time.time() - newest > 120:
        return False, "registrazione: nessun file nuovo da piu' di 2 minuti"
    return True, "registrazione ok"


def tcp_open(host, port=554, timeout=1.5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def camera_ip():
    src = read_kv(ENV).get("CCTV_SOURCE", "")
    m = re.search(r"@([\d.]+)(?::\d+)?/", src)
    return m.group(1) if m else None


def find_camera_by_mac():
    """Bussa alla porta 554 di tutta la /24, poi legge la tabella ARP cercando il MAC della camera."""
    out = subprocess.run(["ip", "-4", "route", "show", "default"], capture_output=True, text=True).stdout
    m = re.search(r"src ([\d.]+)", out) or re.search(r"via ([\d.]+)", out)
    if not m:
        return None
    net = ".".join(m.group(1).split(".")[:3])
    with ThreadPoolExecutor(64) as ex:
        list(ex.map(lambda i: tcp_open(f"{net}.{i}", 554, 0.6), range(1, 255)))
    if not CAMERA_MAC:
        return None
    neigh = subprocess.run(["ip", "neigh"], capture_output=True, text=True).stdout.lower()
    for line in neigh.splitlines():
        if CAMERA_MAC in line:
            ip = line.split()[0]
            if tcp_open(ip, 554):
                return ip
    return None


def check_camera(actions):
    ip = camera_ip()
    if ip and tcp_open(ip):
        return True, f"camera ok ({ip})"
    new = find_camera_by_mac()
    if new and new != ip:
        txt = open(ENV, encoding="utf-8").read()
        open(ENV, "w", encoding="utf-8").write(txt.replace(f"@{ip}:", f"@{new}:").replace(f"@{ip}/", f"@{new}/"))
        subprocess.run(["sudo", "systemctl", "restart", "cctv", "cctv-rec"])
        actions.append(f"La camera aveva cambiato indirizzo IP ({ip} -> {new}). "
                       f"Ho aggiornato la configurazione e riavviato la CCTV in automatico. "
                       f"Consiglio: nel router fissa (prenotazione DHCP) l'IP {new} per il MAC {CAMERA_MAC}.")
        return True, f"camera ritrovata su nuovo IP {new}"
    return False, f"camera NON raggiungibile (IP atteso {ip}, MAC {CAMERA_MAC} non trovato in rete)"


def check_whatsapp():
    env = read_kv(ENV)
    url, key, sess = env.get("CCTV_WA_URL", "http://127.0.0.1:2785/api").rstrip("/"), env.get("CCTV_WA_KEY"), env.get("CCTV_WA_SESSION")
    if not (key and sess):
        return True, "whatsapp non configurato"
    try:
        req = urllib.request.Request(f"{url}/sessions/{sess}", headers={"X-API-Key": key})
        st = json.loads(urllib.request.urlopen(req, timeout=20).read()).get("status")
    except Exception as ex:
        return False, f"OpenWA non risponde ({ex})"
    return st == "ready", f"whatsapp: {st}"


HEALTH_FILE = os.path.join(BASE, "state", "health.json")  # letto da hal.py per /stato


def root_disk():
    src = subprocess.run(["findmnt", "-no", "SOURCE", "/"], capture_output=True, text=True).stdout.strip()
    pk = subprocess.run(["lsblk", "-no", "PKNAME", src], capture_output=True, text=True).stdout.strip()
    return f"/dev/{pk.splitlines()[0]}" if pk else src


def check_health():
    """Salute del Raspberry: temperatura, alimentazione (sottotensione), SSD (SMART), spazio libero.
    Scrive state/health.json per il comando /stato."""
    h, problems = {"t": time.time()}, []
    try:
        h["temp"] = round(int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000, 1)
        if h["temp"] >= 80:
            problems.append(f"temperatura alta ({h['temp']} °C)")
    except (OSError, ValueError):
        pass
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=10).stdout
        thr = int(out.strip().split("=")[1], 16)
        h["throttled"] = thr
        if thr & 0x1:
            problems.append("alimentazione insufficiente ADESSO (sottotensione)")
        elif thr & 0x6:
            problems.append("processore rallentato adesso (calore o alimentazione)")
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        pass
    try:
        dev = root_disk()
        out = subprocess.run(["sudo", "-n", "smartctl", "-H", "-A", "-d", "sat", dev],
                             capture_output=True, text=True, timeout=60).stdout
        m = re.search(r"overall-health self-assessment test result:\s*(\S+)", out)
        if m:
            h["smart"] = m.group(1)
            if m.group(1) != "PASSED":
                problems.append(f"l'SSD segnala un guasto (SMART: {m.group(1)})")
        m = re.search(r"^\s*\d+\s+(?:Percent_Lifetime_Remain|Wear_Leveling_Count|Media_Wearout_Indicator)\s+\S+\s+(\d+)", out, re.M)
        if m:
            h["ssd_life"] = int(m.group(1))
            if h["ssd_life"] <= 10:
                problems.append(f"SSD quasi consumato (vita residua {h['ssd_life']}%)")
        m = re.search(r"^\s*194\s+Temperature_Celsius\s+.*?-\s+(\d+)", out, re.M)
        if m:
            h["ssd_temp"] = int(m.group(1))
    except (OSError, subprocess.SubprocessError):
        pass
    st = os.statvfs(BASE)
    h["free_gb"] = round(st.f_bavail * st.f_frsize / 1e9, 1)
    if h["free_gb"] < 20:
        problems.append(f"SSD quasi pieno ({h['free_gb']} GB liberi)")
    h["problems"] = problems
    try:
        os.makedirs(os.path.dirname(HEALTH_FILE), exist_ok=True)
        tmp = HEALTH_FILE + ".tmp"
        json.dump(h, open(tmp, "w"))
        os.replace(tmp, HEALTH_FILE)
    except OSError:
        pass
    if problems:
        return False, "; ".join(problems)
    return True, f"salute ok ({h.get('temp', '?')} °C, SSD {h.get('smart', '?')})"


HELP = {
    "salute": "Il Raspberry Pi segnala un problema hardware. Sottotensione = l'alimentatore non basta o il cavo e' scadente: usa l'alimentatore ufficiale da 5,1 V 3 A. Temperatura alta = controlla che il case sia ventilato e la ventola giri. SSD guasto o consumato = va sostituito presto (i backup dei volti sono sul PC).",
    "cctv": "La CCTV (programma di riconoscimento) non e' attiva. Prova a riavviare il Raspberry Pi staccando e riattaccando la corrente.",
    "camera": "Controlla che la camera Tapo sia accesa e collegata al Wi-Fi (luce fissa). Se l'hai spostata o il router e' stato riavviato potrebbe aver cambiato IP: io la cerco da solo, ma se e' spenta non posso trovarla.",
    "whatsapp": "Il bot HAL 9000 non e' collegato a WhatsApp, quindi gli allarmi NON arrivano nel gruppo. Controlla che il telefono del bot sia acceso e online. Se non si ricollega da solo va rifatto il collegamento (codice di 8 caratteri).",
    "registrazione": "La registrazione video sull'SSD e' ferma: gli allarmi arrivano lo stesso ma senza video. Di solito si risolve da sola quando la camera torna raggiungibile; altrimenti riavvia il Raspberry Pi.",
    "bot": "Il bot HAL 9000 (comandi WhatsApp, diario, riassunto serale) non e' attivo. Gli allarmi continuano ad arrivare. Prova a riavviare il Raspberry Pi.",
}


def main():
    if "--test" in sys.argv:
        ok = send_mail("✅ HAL 9000: email di prova", "Il controllo automatico della CCTV funziona: se qualcosa smette di funzionare ti scrivo qui.")
        sys.exit(0 if ok else 1)

    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    actions = []
    results = {"cctv": check_service(), "camera": check_camera(actions), "whatsapp": check_whatsapp(),
               "registrazione": check_recording(), "bot": check_service("hal"), "salute": check_health()}
    if not results["camera"][0]:  # camera spenta: la registrazione ferma e' una conseguenza, un solo avviso
        results["registrazione"] = (True, "registrazione in attesa della camera")
    for a in actions:
        send_mail("ℹ️ HAL 9000: camera ritrovata su un nuovo IP", a)
        wa_notify("ℹ️ " + a)
    for name, (ok, detail) in results.items():
        s = state.get(name, {"fails": 0, "alerted": False})
        if ok:
            if s["alerted"]:
                send_mail(f"✅ HAL 9000: {name} di nuovo OK", f"Problema risolto: {detail}.")
                if name != "whatsapp":
                    wa_notify(f"✅ HAL 9000: {name} di nuovo OK ({detail}).")
            s = {"fails": 0, "alerted": False}
        else:
            s["fails"] += 1
            if s["fails"] >= CONFIRM_RUNS and not s["alerted"]:
                send_mail(f"⚠️ HAL 9000: problema {name}", f"{detail}.\n\n{HELP[name]}")
                if name == "salute":  # gli altri problemi li vede gia' chi usa il gruppo (o non ci arriverebbero)
                    wa_notify(f"⚠️ HAL 9000 — salute del Raspberry: {detail}.\n{HELP[name]}")
                s["alerted"] = True
        state[name] = s
        log(f"{name}: {'OK' if ok else 'KO'} - {detail} (fails={s['fails']})")
    json.dump(state, open(STATE, "w"))


if __name__ == "__main__":
    main()
