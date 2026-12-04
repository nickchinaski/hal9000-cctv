# Tutorial: costruisci la tua CCTV "HAL 9000"

Guida passo per passo, pensata anche per chi non ha mai usato un Raspberry Pi.
Serve circa un pomeriggio. Alla fine avrai una telecamera che riconosce i familiari e
scrive nel gruppo WhatsApp di famiglia quando alla porta c'è qualcuno che non conosce.

![Schema](schema.svg)

---

## 1. Cosa comprare (circa 150–200 €)

| Cosa | Note |
|---|---|
| Raspberry Pi 4 (4 o 8 GB) | con alimentatore **ufficiale** da 5,1 V 3 A: un alimentatore debole causa blocchi |
| SSD USB da 256 GB o più | la registrazione continua occupa circa 12 GB al giorno |
| Telecamera IP con RTSP | es. TP-Link Tapo C200/C210 (circa 20–30 €) |
| Una SIM con WhatsApp | numero **dedicato** al bot, su un vecchio telefono che resti acceso |
| Facoltativo: piccolo UPS | così un calo di corrente non spegne tutto |

## 2. Prepara la telecamera

1. Installa la Tapo con la sua app e collegala al Wi-Fi.
2. Nell'app: *Impostazioni → Impostazioni avanzate → Account camera*. Crea un nome utente e una password: servono al Raspberry per leggere il video.
3. Annota l'indirizzo IP della camera (nell'app, *Info dispositivo*).
4. L'indirizzo del video sarà: `rtsp://UTENTE:PASSWORD@IP_CAMERA:554/stream2`
5. Posiziona la camera in modo che inquadri **il viso** di chi entra, all'altezza della testa o poco sopra.

## 3. Prepara il Raspberry Pi

1. Sul PC scarica **Raspberry Pi Imager** dal sito ufficiale raspberrypi.com.
2. Collega l'SSD al PC e scegli *Raspberry Pi OS Lite (64-bit)*.
3. Nelle impostazioni (icona ingranaggio):
   - nome host `cctv`, utente `cctv` con una password;
   - attiva **SSH**;
   - imposta fuso orario e tastiera italiani.
4. Scrivi l'SSD, collegalo al Pi (porta USB **blu**) e dai corrente. Al primo avvio il Pi impiega qualche minuto.
5. Dal PC (PowerShell o Terminale) entra nel Pi:
   ```bash
   ssh cctv@cctv.local
   ```
   Se `cctv.local` non funziona, usa l'indirizzo IP del Pi, che trovi nella pagina del router.

> Il Pi non si avvia dall'SSD? Il bootloader potrebbe essere vecchio: avvialo una volta da una microSD con Raspberry Pi OS ed esegui `sudo rpi-eeprom-update -a`.

## 4. Installa il programma

Sul Pi:
```bash
sudo apt-get install -y git
git clone https://github.com/nickchinaski/hal9000-cctv.git ~/cctv-ai
cd ~/cctv-ai && ./install.sh
```
Lo script installa tutto da solo (OpenCV, ffmpeg, Docker, modelli di intelligenza artificiale, servizi). Ci vogliono 10–20 minuti.
L'elenco dei progetti usati, con i link per scaricarli, è nel README, sezione [Progetti usati e dove scaricarli](../README.md#progetti-usati-e-dove-scaricarli).

Poi apri la configurazione:
```bash
nano cctv.env
```
Compila almeno:
- `CCTV_SOURCE=` con l'indirizzo RTSP del punto 2;
- `CCTV_CAMERA_MAC=` con il MAC della camera, che trovi nell'app Tapo o nel router.

Salva con `Ctrl+O`, Invio, poi `Ctrl+X`.

## 5. Collega WhatsApp

1. Sul telefono del bot crea un **gruppo** (es. "HAL 9000") con i familiari che devono ricevere gli avvisi.
2. Sul Pi:
   ```bash
   ./openwa-setup.sh
   ```
3. Lo script mostra un **codice di 8 caratteri**. Sul telefono del bot apri WhatsApp → *Dispositivi collegati → Collega un dispositivo → Collega con numero di telefono*, e inserisci il codice.
4. Lo script elenca i gruppi: scegli quello creato al punto 1.

## 6. Insegnagli i volti di famiglia

Per ogni persona servono 5–15 foto del viso (selfie vanno benissimo), con luci e angolazioni diverse.

1. Dal PC copia le foto sul Pi, in una cartella col nome della persona:
   ```bash
   scp -r C:\percorso\foto\Mario cctv@cctv.local:cctv-ai/known_faces/
   ```
2. Sul Pi:
   ```bash
   cd ~/cctv-ai
   sudo systemctl stop cctv
   python3 cctv.py enroll-folder --name Mario --folder known_faces/Mario
   ```
3. Il passaggio più importante è la cattura dal vivo. La persona sta davanti alla porta e gira **lentamente** la testa per 25 secondi:
   ```bash
   python3 cctv.py enroll --auto --seconds 25 --min-size 70 --name Mario
   sudo systemctl start cctv
   ```
Ripeti per ogni familiare. Più campioni dal vivo ci sono, meno falsi allarmi arriveranno.

## 7. Accendi tutto e prova

```bash
sudo systemctl restart cctv cctv-rec hal
sudo systemctl start cctv-watchdog.timer
```
Nel gruppo arriva "✅ HAL 9000: sorveglianza attiva". Prova i comandi scrivendo nel gruppo:

- `/foto` → foto della camera adesso
- `/stato` → se va tutto bene
- `/video` → gli ultimi 20 secondi
- `/aiuto` → tutti i comandi

Se arriva un allarme per una persona che conoscete, rispondete `/nome Mario`: da quel momento la riconosce.

## 8. Ultimi ritocchi (consigliati)

- **Email di emergenza**: `./setup-mail.sh` ti avvisa via email se la camera o WhatsApp si fermano. Serve una *password per le app* di Gmail.
- **IP fissi**: nel router imposta una *prenotazione DHCP* per il Pi e per la camera.
- **Sicurezza**: dopo aver verificato che entri con una chiave SSH, disattiva l'accesso con password (vedi il README).
- **Backup**: sul PC Windows, `backup-cctv.ps1` copia ogni giorno i volti e il diario (vedi il README).

## Problemi frequenti

| Problema | Soluzione |
|---|---|
| `/stato` dice "Camera NON trasmette" | controlla la camera (luce fissa) e l'indirizzo RTSP in `cctv.env` |
| Non risponde ai comandi | il telefono del bot deve essere acceso e online; i comandi iniziano con `/` |
| Troppi "sconosciuto" per un familiare | rifai la cattura dal vivo (punto 6.3) con luce buona |
| Il Pi si blocca o si riavvia | quasi sempre è l'alimentatore: usa quello ufficiale |

Per vedere cosa succede in diretta: `journalctl -u cctv -f`

---

**Privacy**: le registrazioni restano solo sul Pi di casa. Se la camera inquadra spazi comuni o la strada,
informa chi ci passa (cartello) e rispetta il GDPR.
