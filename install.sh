#!/bin/bash
# Installs CCTV-AI / HAL 9000 on Raspberry Pi OS Lite 64-bit (Bookworm or Trixie).
# Usage (on the Pi, as a normal user with sudo):
#   git clone <this repository> ~/cctv-ai && cd ~/cctv-ai && ./install.sh
# The script can safely be re-run.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
ME="$(id -un)"
cd "$DIR"
echo "== CCTV-AI: installing in $DIR for user $ME"
# OpenWA version tested with this project (0.35.0). Only update it after testing:
# an API change can break sending and reading messages.
OPENWA_IMAGE="${OPENWA_IMAGE:-ghcr.io/rmyndharis/openwa@sha256:9fd6fa75f4ab615ad7860416918bb2a7fc1449c2306154cefa229528b637346e}"

# 1) packages (OpenCV with FaceDetectorYN/FaceRecognizerSF = OpenCV >= 4.8, ffmpeg, Docker for OpenWA,
#    smartmontools for SSD health, unattended-upgrades for security updates)
sudo apt-get update
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  python3-opencv python3-numpy ffmpeg docker.io curl ca-certificates smartmontools unattended-upgrades
printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\nAPT::Periodic::AutocleanInterval "7";\n' \
  | sudo tee /etc/apt/apt.conf.d/20auto-upgrades >/dev/null
# the smartd daemon fails on USB-SATA bridges without extra config; watchdog.py runs smartctl itself
sudo systemctl disable --now smartmontools 2>/dev/null || true
# on Debian Trixie the 'docker' command is in a separate package
command -v docker >/dev/null || sudo apt-get install -y docker-cli
python3 -c "import cv2; cv2.FaceDetectorYN; cv2.FaceRecognizerSF; print('OpenCV', cv2.__version__)"

# 2) ONNX models
./download-models.sh

# 3) configuration
mkdir -p known_faces state queue events diary rec live alerts
if [ ! -f cctv.env ]; then
  cp cctv.env.example cctv.env
  chmod 600 cctv.env
  echo "== created cctv.env: FILL IT IN (camera RTSP URL, MAC) before starting"
fi
chmod +x rec.sh hal.py cctv.py watchdog.py setup-mail.sh openwa-setup.sh download-models.sh

# 4) OpenWA WhatsApp gateway (Docker, 127.0.0.1 only)
sudo systemctl enable --now docker
if ! sudo docker inspect openwa-api >/dev/null 2>&1; then
  sudo docker run -d --name openwa-api --restart unless-stopped \
    -p 127.0.0.1:2785:2785 -v openwa-data:/app/data \
    -e TZ="$(cat /etc/timezone 2>/dev/null || echo Europe/Rome)" -e AUTO_START_SESSIONS=true \
    -e SSRF_ALLOWED_HOSTS=172.17.0.1 \
    "$OPENWA_IMAGE"
fi

# 5) systemd services (path and user adapted to this installation)
for u in cctv.service cctv-rec.service hal.service cctv-watchdog.service cctv-watchdog.timer; do
  sed -e "s#/home/cctv/cctv-ai#$DIR#g" -e "s#^User=cctv#User=$ME#" -e "s#^Group=cctv#Group=$ME#" \
    "systemd/$u" | sudo tee "/etc/systemd/system/$u" >/dev/null
done
sudo systemctl daemon-reload
sudo systemctl enable cctv.service cctv-rec.service hal.service cctv-watchdog.timer

# the watchdog restarts services with sudo: passwordless sudo for systemctl is required
if ! sudo -l -U "$ME" | grep -q NOPASSWD; then
  echo "$ME ALL=(root) NOPASSWD: /usr/bin/systemctl" | sudo tee /etc/sudoers.d/cctv-ai >/dev/null
  sudo chmod 440 /etc/sudoers.d/cctv-ai
fi

if grep -q "UTENTE:PASSWORD" cctv.env; then
  cat <<EOF

== Installation complete. Next steps:
  1. nano $DIR/cctv.env          (camera RTSP URL and MAC)
  2. ./openwa-setup.sh            (links the bot's WhatsApp number and picks the group)
  3. python3 cctv.py enroll-folder --name Mario --folder known_faces/Mario   (for each person)
  4. sudo systemctl restart cctv cctv-rec hal && sudo systemctl start cctv-watchdog.timer
  5. ./setup-mail.sh              (optional: watchdog email alerts via Gmail)
EOF
else
  sudo systemctl restart cctv cctv-rec hal
  sudo systemctl start cctv-watchdog.timer
  echo "== services started: systemctl status cctv cctv-rec hal"
fi
