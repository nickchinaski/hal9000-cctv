#!/bin/bash
# Installazione di CCTV-AI / HAL 9000 su Raspberry Pi OS Lite 64-bit (Bookworm o Trixie).
# Uso (sul Pi, come utente normale con sudo):
#   git clone <questo repository> ~/cctv-ai && cd ~/cctv-ai && ./install.sh
# Lo script si puo' rilanciare senza problemi.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
ME="$(id -un)"
cd "$DIR"
echo "== CCTV-AI: installo in $DIR per l'utente $ME"
# versione di OpenWA provata con questo progetto (0.35.0). Aggiornala solo dopo averla provata:
# un aggiornamento dell'API puo' rompere invio e lettura dei messaggi.
OPENWA_IMAGE="${OPENWA_IMAGE:-ghcr.io/rmyndharis/openwa@sha256:9fd6fa75f4ab615ad7860416918bb2a7fc1449c2306154cefa229528b637346e}"

# 1) pacchetti (OpenCV con FaceDetectorYN/FaceRecognizerSF = OpenCV >= 4.8, ffmpeg, Docker per OpenWA,
#    smartmontools per la salute dell'SSD, unattended-upgrades per gli aggiornamenti di sicurezza)
sudo apt-get update
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  python3-opencv python3-numpy ffmpeg docker.io curl ca-certificates smartmontools unattended-upgrades
printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\nAPT::Periodic::AutocleanInterval "7";\n' \
  | sudo tee /etc/apt/apt.conf.d/20auto-upgrades >/dev/null
# su Debian Trixie il comando 'docker' sta in un pacchetto separato
command -v docker >/dev/null || sudo apt-get install -y docker-cli
python3 -c "import cv2; cv2.FaceDetectorYN; cv2.FaceRecognizerSF; print('OpenCV', cv2.__version__)"

# 2) modelli ONNX
./download-models.sh

# 3) configurazione
mkdir -p known_faces state queue events diary rec live alerts
if [ ! -f cctv.env ]; then
  cp cctv.env.example cctv.env
  chmod 600 cctv.env
  echo "== creato cctv.env: COMPILALO (URL RTSP della camera, MAC) prima di avviare"
fi
chmod +x rec.sh hal.py cctv.py watchdog.py setup-mail.sh openwa-setup.sh download-models.sh

# 4) gateway WhatsApp OpenWA (Docker, solo su 127.0.0.1)
sudo systemctl enable --now docker
if ! sudo docker inspect openwa-api >/dev/null 2>&1; then
  sudo docker run -d --name openwa-api --restart unless-stopped \
    -p 127.0.0.1:2785:2785 -v openwa-data:/app/data \
    -e TZ="$(cat /etc/timezone 2>/dev/null || echo Europe/Rome)" -e AUTO_START_SESSIONS=true \
    -e SSRF_ALLOWED_HOSTS=172.17.0.1 \
    "$OPENWA_IMAGE"
fi

# 5) servizi systemd (percorso e utente adattati a questa installazione)
for u in cctv.service cctv-rec.service hal.service cctv-watchdog.service cctv-watchdog.timer; do
  sed -e "s#/home/cctv/cctv-ai#$DIR#g" -e "s#^User=cctv#User=$ME#" -e "s#^Group=cctv#Group=$ME#" \
    "systemd/$u" | sudo tee "/etc/systemd/system/$u" >/dev/null
done
sudo systemctl daemon-reload
sudo systemctl enable cctv.service cctv-rec.service hal.service cctv-watchdog.timer

# il watchdog riavvia i servizi con sudo: serve sudo senza password per systemctl
if ! sudo -l -U "$ME" | grep -q NOPASSWD; then
  echo "$ME ALL=(root) NOPASSWD: /usr/bin/systemctl" | sudo tee /etc/sudoers.d/cctv-ai >/dev/null
  sudo chmod 440 /etc/sudoers.d/cctv-ai
fi

if grep -q "UTENTE:PASSWORD" cctv.env; then
  cat <<EOF

== Installazione completata. Prossimi passi:
  1. nano $DIR/cctv.env          (URL RTSP della camera e MAC)
  2. ./openwa-setup.sh            (collega il numero WhatsApp del bot e sceglie il gruppo)
  3. python3 cctv.py enroll-folder --name Mario --folder known_faces/Mario   (per ogni persona)
  4. sudo systemctl restart cctv cctv-rec hal && sudo systemctl start cctv-watchdog.timer
  5. ./setup-mail.sh              (facoltativo: avvisi email del watchdog via Gmail)
EOF
else
  sudo systemctl restart cctv cctv-rec hal
  sudo systemctl start cctv-watchdog.timer
  echo "== servizi avviati: systemctl status cctv cctv-rec hal"
fi
