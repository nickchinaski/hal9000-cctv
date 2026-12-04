# HAL 9000 — CCTV con riconoscimento facciale su Raspberry Pi

*Self-hosted AI doorway camera: face recognition (known / unknown), person detection, WhatsApp alerts with video clips, slash-command bot, daily diary and wellness checks for an elderly relative — all running locally on a Raspberry Pi 4. Documentation in Italian.*

Una telecamera IP (es. TP-Link Tapo C210) inquadra la porta di casa. Un Raspberry Pi 4 riconosce i volti dei familiari e, se entra qualcuno che **non conosce**, manda nel gruppo WhatsApp foto e video. Tutto gira in locale: nessun cloud, nessun abbonamento.

![Schema di funzionamento](docs/schema.svg)

> **Vuoi costruirlo?** Segui il [tutorial passo per passo](docs/TUTORIAL.md): cosa comprare, come preparare camera e Raspberry, come collegare WhatsApp e insegnargli i volti.

## Cosa fa

- **Riconoscimento volti** con OpenCV (YuNet + SFace): verde = noto, rosso = sconosciuto. L'allarme scatta solo se il volto resta sconosciuto per 4 secondi, mai su un singolo fotogramma.
- **Auto-apprendimento sicuro**: aggiunge da solo nuove foto di una persona già nota, ma solo con un riconoscimento molto sicuro, per non "imparare" un estraneo.
- **Rilevamento persone** (NanoDet-Plus): vede anche chi passa di spalle o al buio.
  - Di **notte** o in modalità **fuori casa** questo fa scattare l'avviso.
  - Di giorno finisce solo nel diario (chi esce di casa è sempre di spalle).
- **Registrazione continua** sull'SSD in spezzoni da 10 secondi, conservata 30 giorni. Gli **eventi** (foto e video) restano 60 giorni. Se lo spazio scende sotto una soglia, cancella prima le registrazioni più vecchie.
- **Allarmi WhatsApp** con foto subito e un video di circa 25 secondi poco dopo, tramite [OpenWA](https://github.com/rmyndharis/OpenWA) sul Pi. Telegram è un'alternativa facoltativa.
- **Bot nel gruppo**: risponde solo ai messaggi che iniziano con `/`, quindi i normali messaggi tra i familiari vengono ignorati.

  | Comando | Cosa fa |
  |---|---|
  | `/foto` | foto dalla camera adesso |
  | `/video` · `/video 60` | video degli ultimi 20 s / dell'ultimo minuto |
  | `/stato` | camera, registrazione, spazio libero, ultima persona vista, salute del Raspberry |
  | `/oggi` · `/ieri` | diario: chi è passato e quando |
  | `/pausa 2h` · `/riprendi` | sospende o riattiva gli avvisi (anche `30m`, `1g`) |
  | `/fuori` · `/casa` | casa vuota: avviso per chiunque passi · ritorno alla modalità normale |
  | `/nome Mario` | dopo un allarme: "lo sconosciuto è Mario", che da quel momento viene riconosciuto |
  | `/annulla` | annulla l'ultima registrazione di un volto |
  | `/persone` · `/aiuto` | chi conosce · elenco comandi |

- **Diario e benessere**: riassunto ogni sera alle 21. Un avviso gentile arriva se di giorno nessuno passa davanti alla camera per molte ore (pensato per un genitore anziano che vive da solo). Di notte, se un familiare passa alla porta, arriva un messaggio informativo.
- **Camera manomessa**: se l'inquadratura resta coperta, abbagliata, sfocata o girata per più di un minuto (senza persone davanti), arriva un avviso con foto. Se la camera è stata spostata apposta, dopo 15 minuti accetta la nuova inquadratura.
- **Nessun allarme perso**: se internet o WhatsApp non rispondono, gli avvisi restano in coda e vengono spediti appena possibile, con l'ora originale (scartati dopo 24 ore).
- **Watchdog** ogni 5 minuti: controlla programma, camera, WhatsApp, registrazione e bot, e manda un'email (Gmail) se qualcosa si ferma.
  - Se il router cambia l'IP della camera, la ritrova tramite il suo MAC e aggiorna la configurazione da solo.
  - Controlla anche la **salute del Raspberry**: temperatura, sottotensione dell'alimentatore, SSD (SMART e usura) e spazio libero. Questi problemi arrivano anche nel gruppo WhatsApp.
- **Backup** giornaliero dei volti e del diario su un PC Windows (`backup-cctv.ps1`).

## Hardware

- Raspberry Pi 4 (consigliati 4–8 GB) e alimentatore ufficiale.
- SSD USB (consigliato per la registrazione continua: circa 12 GB al giorno con la Tapo C210 in alta qualità). Il Pi 4 si avvia direttamente dall'SSD, senza microSD.
  - Se il Pi non si avvia da USB, aggiorna il bootloader (`BOOT_ORDER=0xf14`).
  - Alcuni adattatori SSD (JMicron `152d:0577`) bloccano il Pi 4 con UAS: aggiungi `usb-storage.quirks=152d:0577:u` a `cmdline.txt`.
- Una telecamera IP con **RTSP**: Tapo C200/C210/C220 vanno bene, attivando l'"account camera" nell'app Tapo.
- Una SIM o un numero WhatsApp **dedicato** al bot, su un telefono che resti acceso e connesso.

## Installazione

1. Installa **Raspberry Pi OS Lite 64-bit** con Raspberry Pi Imager: utente `cctv`, SSH attivo, fuso orario corretto.
2. Sul Pi:
   ```bash
   git clone https://github.com/nickchinaski/hal9000-cctv.git ~/cctv-ai
   cd ~/cctv-ai && ./install.sh
   ```
   Lo script installa OpenCV, ffmpeg e Docker, scarica i modelli, avvia OpenWA (versione fissata, 0.35.0) e installa i servizi systemd. Attiva anche gli aggiornamenti di sicurezza automatici.
3. Compila `cctv.env` (vedi [`cctv.env.example`](cctv.env.example)): URL RTSP della camera e suo MAC.
4. Collega WhatsApp e scegli il gruppo: `./openwa-setup.sh`. Ti dà un codice di 8 caratteri da inserire sul telefono del bot, in *Dispositivi collegati → Collega con numero di telefono*.
5. Registra i familiari, partendo da qualche selfie (5–15 foto per persona, con luci e angolazioni diverse):
   ```bash
   mkdir -p known_faces/Mario     # copia qui le foto
   sudo systemctl stop cctv       # il DB dei volti lo scrive un solo programma alla volta
   python3 cctv.py enroll-folder --name Mario --folder known_faces/Mario
   ```
   Poi, per migliorare molto il riconoscimento, fai 25 secondi di cattura live davanti alla porta, girando lentamente la testa:
   ```bash
   python3 cctv.py enroll --auto --seconds 25 --min-size 70 --name Mario
   sudo systemctl start cctv
   ```
6. Avvia tutto: `sudo systemctl restart cctv cctv-rec hal && sudo systemctl start cctv-watchdog.timer`
7. Facoltativo: email del watchdog con `./setup-mail.sh`. Serve una *password per le app* di Gmail, che si crea con la verifica in due passaggi attiva.
8. Consigliato: accesso SSH **solo con chiave**. Prima verifica di entrare con la tua chiave, poi:
   ```bash
   printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin no\n' | sudo tee /etc/ssh/sshd_config.d/10-solo-chiave.conf
   sudo sshd -t && sudo systemctl reload ssh
   ```
   Fissa anche gli IP del Pi e della camera nel router (prenotazione DHCP) e, se puoi, usa un piccolo UPS.

## Come funziona

| File | Ruolo |
|---|---|
| `cctv.py` | servizio `cctv`: legge lo stream RTSP, riconosce volti e persone, scrive diario ed eventi, manda allarmi e clip. È l'**unico** programma che scrive il database dei volti. |
| `hal.py` | servizio `hal`: bot WhatsApp (riceve i messaggi del gruppo all'istante via webhook di OpenWA), riassunto serale, controllo benessere, coda degli avvisi non consegnati, pulizia del disco. Le richieste a `cctv.py` passano dalla cartella `queue/`. |
| `rec.sh` | servizio `cctv-rec`: ffmpeg registra lo stream ad alta qualità in `rec/AAAA-MM-GG/HH-MM-SS.mp4`. |
| `watchdog.py` | timer `cctv-watchdog`: controlli (servizi, camera, WhatsApp, salute del Raspberry) ed email. |
| `backup-cctv.ps1` | backup giornaliero su un PC Windows (Utilità di pianificazione). |

Dati di runtime (esclusi dal repository): `faces_db.pkl`, `known_faces/`, `events/`, `rec/`, `diary/`, `state/`, `cctv.env`.

Comandi utili:
```bash
journalctl -u cctv -f                 # cosa vede in diretta
python3 cctv.py list                  # volti registrati
python3 cctv.py person-test foto.jpg  # prova il rilevatore di persone
python3 cctv.py clip --secs 20        # crea un video dalla registrazione
python3 hal.py --summary              # diario di oggi
```

Su un Pi 4 tutto insieme usa circa il 50–70% di **un** core: il riconoscimento parte solo quando c'è movimento.

## Privacy e note legali

- **Volti, registrazioni e configurazione restano sul Pi** e non vanno mai caricati nel repository: il `.gitignore` li esclude.
- Riprendere **dentro casa propria** è in genere consentito. Non inquadrate spazi pubblici o condominiali, e informate chi frequenta la casa (ospiti, collaboratori domestici, badanti). La camera registra anche l'**audio**: per toglierlo, usate `-an` in `rec.sh`.
- Il riconoscimento facciale tratta dati biometrici: usatelo solo per la vostra famiglia, con il consenso delle persone registrate.
- OpenWA è un client **non ufficiale** di WhatsApp. Usate un numero dedicato, a vostro rischio.

## Progetti usati e dove scaricarli

HAL 9000 si appoggia a questi progetti open source. **Non serve scaricarli a mano**: `install.sh` e `download-models.sh` li installano da soli. I link servono a capire da dove arrivano, a leggerne le licenze e ad aggiornarli.

**Intelligenza artificiale** (modelli ONNX, scaricati da `download-models.sh` nella cartella `models/`, non inclusi nel repository)

| Modello | A cosa serve | Download | Progetto originale | Licenza |
|---|---|---|---|---|
| YuNet | trova i volti nell'immagine | [OpenCV Zoo › face_detection_yunet](https://github.com/opencv/opencv_zoo/tree/main/models/face_detection_yunet) | [libfacedetection](https://github.com/ShiqiYu/libfacedetection) | MIT |
| SFace | riconosce *di chi* è il volto | [OpenCV Zoo › face_recognition_sface](https://github.com/opencv/opencv_zoo/tree/main/models/face_recognition_sface) | [SFace](https://github.com/zhongyy/SFace) | Apache-2.0 |
| NanoDet-Plus | trova le persone, anche di spalle | [OpenCV Zoo › object_detection_nanodet](https://github.com/opencv/opencv_zoo/tree/main/models/object_detection_nanodet) | [NanoDet](https://github.com/RangiLyu/nanodet) | Apache-2.0 |

**Programmi e librerie**

| Progetto | A cosa serve | Come si installa |
|---|---|---|
| [OpenCV](https://github.com/opencv/opencv) (≥ 4.8) | legge il video ed esegue i modelli | `apt install python3-opencv` (da `install.sh`) |
| [NumPy](https://github.com/numpy/numpy) | calcoli sulle immagini | `apt install python3-numpy` |
| [FFmpeg](https://ffmpeg.org) ([codice](https://github.com/FFmpeg/FFmpeg)) | registrazione continua e video degli avvisi | `apt install ffmpeg` |
| [OpenWA](https://github.com/rmyndharis/OpenWA) | collega un numero WhatsApp al Raspberry (API locale). Si basa su [whatsapp-web.js](https://github.com/pedroslopez/whatsapp-web.js) / [Baileys](https://github.com/WhiskeySockets/Baileys) | immagine Docker `ghcr.io/rmyndharis/openwa`, versione 0.35.0 fissata in `install.sh` |
| [Docker](https://docs.docker.com/engine/) | fa girare OpenWA in un contenitore isolato | `apt install docker.io` |
| [smartmontools](https://github.com/smartmontools/smartmontools) | legge lo stato di salute dell'SSD | `apt install smartmontools` |
| [unattended-upgrades](https://wiki.debian.org/UnattendedUpgrades) | aggiornamenti di sicurezza automatici | `apt install unattended-upgrades` |

**Per preparare il Raspberry**

| Progetto | A cosa serve |
|---|---|
| [Raspberry Pi OS Lite 64-bit](https://www.raspberrypi.com/software/operating-systems/) | sistema operativo del Pi |
| [Raspberry Pi Imager](https://www.raspberrypi.com/software/) ([codice](https://github.com/raspberrypi/rpi-imager)) | scrive il sistema sull'SSD dal PC |

Grazie a tutti gli autori di questi progetti.

Licenza del codice di HAL 9000: MIT (vedi [LICENSE](LICENSE)). I modelli e i programmi elencati sopra hanno le loro licenze.
