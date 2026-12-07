# HAL 9000 — Face-recognition CCTV on a Raspberry Pi

*Self-hosted AI doorway camera: face recognition (known / unknown), person detection, WhatsApp alerts with video clips, a slash-command bot, a daily diary and wellness checks for an elderly relative — all running locally on a Raspberry Pi 4.*

An IP camera (e.g. TP-Link Tapo C210) watches the front door. A Raspberry Pi 4 recognizes family members' faces and, when someone it **doesn't know** comes in, sends a photo and a video to a WhatsApp group. Everything runs locally: no cloud, no subscription.

![How it works](docs/schema.svg)

> **Want to build one?** Follow the [step-by-step tutorial](docs/TUTORIAL.md): what to buy, how to set up the camera and the Raspberry Pi, how to link WhatsApp and teach it the faces.

> **Language note:** the code and documentation are in English, but the bot talks to the family **in Italian** (commands such as `/foto`, alert messages, emails). Translating those strings is all it takes to use it in another language.

## Features

- **Face recognition** with OpenCV (YuNet + SFace): green = known, red = unknown. An alert fires only if a face stays unknown for 3 seconds, never on a single frame — **even when a family member is there too** (a stranger walking in with a relative is exactly the case to catch; the message then says "insieme a …"). A simple face tracker follows each face by position, so only the *same* face being recognized cancels the alert (a relative who is briefly unknown at a bad angle). Someone who walks past quickly (e.g. in profile) also triggers it if their face was unknown at least 3 times and either it was seen next to a family member or no family member was recognized from 5 seconds before until 5 seconds after.
- **Safe self-learning**: it adds new samples of an already-known person on its own, but only on very confident matches, so it can never "learn" a stranger.
- **Only unknown faces reach the WhatsApp group.** Everything else goes to the diary, and technical problems go to the administrator by email. This is the default because guesses created false alarms in real use: a light switching on at night made the person detector see a mirror as a "person", and a "grandma did not come back" check was wrong because people leaving show their back. Each extra alert can be turned back on in `cctv.env` (`CCTV_ALERT_NOFACE`, `CCTV_ALERT_KNOWN`, `CCTV_ALERT_TECH`, `CCTV_RETURN_HOUR`, `CCTV_INACTIVITY_HOURS`).
- **Person detection** (NanoDet-Plus): it also sees people with their back turned or in the dark. It is logged in the diary (optional alert at night or in away mode with `CCTV_ALERT_NOFACE=1`).
- **Continuous recording** to the SSD in 10-second segments, kept for 30 days. **Events** (photos and videos) are kept for 60 days. When free space drops below a threshold, the oldest recordings are deleted first.
- **WhatsApp alerts**: a photo immediately and a ~25-second video shortly after, through [OpenWA](https://github.com/rmyndharis/OpenWA) running on the Pi. Telegram is an optional alternative.
- **Group bot**: it only answers messages that start with `/`, so normal chat between family members is ignored. Commands are in Italian:

  | Command | What it does |
  |---|---|
  | `/foto` | photo from the camera right now |
  | `/video` · `/video 60` | video of the last 20 s / of the last minute |
  | `/stato` | camera, recording, free space, last person seen, Raspberry Pi health |
  | `/oggi` · `/ieri` | diary: who came by and when (today / yesterday) |
  | `/pausa 2h` · `/riprendi` | pause or resume alerts (also `30m`, `1g` = 1 day) |
  | `/fuori` · `/casa` | house empty: alert for anyone who passes · back to normal mode |
  | `/nome Mario` | after an alert: "the stranger is Mario", who is recognized from then on |
  | `/annulla` | undo the last face enrollment |
  | `/persone` · `/aiuto` | who it knows · list of commands |

- **Diary**: available on request (`oggi`, `ieri`). Optional checks, off by default: a 21:00 "the watched person went out and was not seen coming back" message (`CCTV_RETURN_HOUR`), a gentle alert if nobody passes in front of the camera for many daytime hours (`CCTV_INACTIVITY_HOURS`), a night message when a family member is at the door (`CCTV_ALERT_KNOWN`).
- **Camera tampering**: if the view stays covered, glared, blurred or turned for more than a minute (with nobody in front of it), an alert is sent (by email by default; with a "before | now" photo in the group if `CCTV_ALERT_TECH=1`). Colour and night-vision views each have their own reference, so the camera switching to night vision is not an alert. Small shifts or zooms (the view moved by up to 25% of the frame, e.g. after the camera reboots) are measured with ORB feature matching and accepted silently. If the camera was moved on purpose, it accepts the new view after 15 minutes.
- **No lost alerts**: if the internet or WhatsApp is down, alerts are queued and sent as soon as possible, with the original time (dropped after 24 hours).
- **Watchdog** every 5 minutes: checks the program, camera, WhatsApp, recording and bot, and sends an email (Gmail) if something stops.
  - If the router changes the camera's IP address, it finds the camera again by its MAC address and updates the configuration on its own.
  - It also checks the **Raspberry Pi's health**: temperature, power-supply undervoltage, SSD (SMART and wear) and free space. With `CCTV_ALERT_TECH=1` these problems are also posted to the WhatsApp group.
- **Daily backup** of faces and diary to a Windows PC (`backup-cctv.ps1`).

## Hardware

- Raspberry Pi 4 (4–8 GB recommended) and the official power supply.
- USB SSD (recommended for continuous recording: about 12 GB per day with the Tapo C210 at high quality). The Pi 4 boots straight from the SSD, no microSD needed.
  - If the Pi doesn't boot from USB, update the bootloader (`BOOT_ORDER=0xf14`).
  - Some SSD adapters (JMicron `152d:0577`) hang the Pi 4 with UAS: add `usb-storage.quirks=152d:0577:u` to `cmdline.txt`.
- An IP camera with **RTSP**: Tapo C200/C210/C220 work well once the "camera account" is enabled in the Tapo app.
- A SIM / WhatsApp number **dedicated** to the bot, on a phone that stays on and connected.

## Installation

1. Install **Raspberry Pi OS Lite 64-bit** with Raspberry Pi Imager: user `cctv`, SSH enabled, correct time zone.
2. On the Pi:
   ```bash
   git clone https://github.com/nickchinaski/hal9000-cctv.git ~/cctv-ai
   cd ~/cctv-ai && ./install.sh
   ```
   The script installs OpenCV, ffmpeg and Docker, downloads the models, starts OpenWA (pinned version 0.35.0) and installs the systemd services. It also enables automatic security updates.
3. Fill in `cctv.env` (see [`cctv.env.example`](cctv.env.example)): the camera's RTSP URL and its MAC address.
4. Link WhatsApp and pick the group: `./openwa-setup.sh`. It gives you an 8-character code to enter on the bot's phone, under *Linked devices → Link with phone number*.
5. Enroll the family, starting from a few selfies (5–15 photos per person, with different lighting and angles):
   ```bash
   mkdir -p known_faces/Mario     # copy the photos here
   sudo systemctl stop cctv       # only one program at a time may write the face database
   python3 cctv.py enroll-folder --name Mario --folder known_faces/Mario
   ```
   Then, to improve recognition a lot, do a 25-second live capture in front of the door, slowly turning the head:
   ```bash
   python3 cctv.py enroll --auto --seconds 25 --min-size 70 --name Mario
   sudo systemctl start cctv
   ```
6. Start everything: `sudo systemctl restart cctv cctv-rec hal && sudo systemctl start cctv-watchdog.timer`
7. Optional: watchdog emails with `./setup-mail.sh`. It needs a Gmail *app password*, which requires 2-step verification.
8. Recommended: **key-only** SSH access. First make sure you can log in with your key, then:
   ```bash
   printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin no\n' | sudo tee /etc/ssh/sshd_config.d/10-key-only.conf
   sudo sshd -t && sudo systemctl reload ssh
   ```
   Also reserve fixed IPs for the Pi and the camera in your router (DHCP reservation) and, if you can, use a small UPS.

## How it works

| File | Role |
|---|---|
| `cctv.py` | `cctv` service: reads the RTSP stream, recognizes faces and people, writes the diary and events, sends alerts and clips. It is the **only** program that writes the face database. |
| `hal.py` | `hal` service: WhatsApp bot (receives group messages instantly via an OpenWA webhook), evening "not back home" check, wellness check, queue of undelivered alerts, disk cleanup. Requests to `cctv.py` go through the `queue/` folder. |
| `rec.sh` | `cctv-rec` service: ffmpeg records the high-quality stream to `rec/YYYY-MM-DD/HH-MM-SS.mp4`. |
| `watchdog.py` | `cctv-watchdog` timer: checks (services, camera, WhatsApp, Raspberry Pi health) and emails. |
| `backup-cctv.ps1` | daily backup to a Windows PC (Task Scheduler). |

Runtime data (excluded from the repository): `faces_db.pkl`, `known_faces/`, `events/`, `rec/`, `diary/`, `state/`, `cctv.env`.

Useful commands:
```bash
journalctl -u cctv -f                 # what it sees, live
python3 cctv.py list                  # enrolled faces
python3 cctv.py person-test photo.jpg # test the person detector
python3 cctv.py clip --secs 20        # make a video from the recording
python3 hal.py --summary              # today's diary
```

On a Pi 4 everything together uses about 50–70% of **one** core: recognition only runs when there is motion. Power draw is about 5–7 W including the SSD.

## Privacy and legal notes

- **Faces, recordings and configuration stay on the Pi** and must never be committed to the repository: the `.gitignore` excludes them.
- Recording **inside your own home** is generally allowed. Don't film public or shared spaces, and inform people who visit the house (guests, housekeepers, carers). The camera also records **audio**: to remove it, use `-an` in `rec.sh`.
- Face recognition processes biometric data: use it only for your own family, with the consent of the people you enroll (GDPR in the EU).
- OpenWA is an **unofficial** WhatsApp client. Use a dedicated number, at your own risk.

## Third-party projects and where to get them

HAL 9000 builds on these open-source projects. **You don't need to download them by hand**: `install.sh` and `download-models.sh` install them for you. The links show where each piece comes from, its license, and where to look for updates.

**AI models** (ONNX, downloaded by `download-models.sh` into `models/`, not included in the repository)

| Model | Purpose | Download | Original project | License |
|---|---|---|---|---|
| YuNet | finds faces in the image | [OpenCV Zoo › face_detection_yunet](https://github.com/opencv/opencv_zoo/tree/main/models/face_detection_yunet) | [libfacedetection](https://github.com/ShiqiYu/libfacedetection) | MIT |
| SFace | recognizes *whose* face it is | [OpenCV Zoo › face_recognition_sface](https://github.com/opencv/opencv_zoo/tree/main/models/face_recognition_sface) | [SFace](https://github.com/zhongyy/SFace) | Apache-2.0 |
| NanoDet-Plus | finds people, even from behind | [OpenCV Zoo › object_detection_nanodet](https://github.com/opencv/opencv_zoo/tree/main/models/object_detection_nanodet) | [NanoDet](https://github.com/RangiLyu/nanodet) | Apache-2.0 |

**Software and libraries**

| Project | Purpose | How it is installed |
|---|---|---|
| [OpenCV](https://github.com/opencv/opencv) (≥ 4.8) | reads the video and runs the models | `apt install python3-opencv` (by `install.sh`) |
| [NumPy](https://github.com/numpy/numpy) | image maths | `apt install python3-numpy` |
| [FFmpeg](https://ffmpeg.org) ([source](https://github.com/FFmpeg/FFmpeg)) | continuous recording and alert videos | `apt install ffmpeg` |
| [OpenWA](https://github.com/rmyndharis/OpenWA) | links a WhatsApp number to the Pi (local API). Built on [whatsapp-web.js](https://github.com/pedroslopez/whatsapp-web.js) / [Baileys](https://github.com/WhiskeySockets/Baileys) | Docker image `ghcr.io/rmyndharis/openwa`, version 0.35.0 pinned in `install.sh` |
| [Docker](https://docs.docker.com/engine/) | runs OpenWA in an isolated container | `apt install docker.io` |
| [smartmontools](https://github.com/smartmontools/smartmontools) | reads the SSD's health | `apt install smartmontools` |
| [unattended-upgrades](https://wiki.debian.org/UnattendedUpgrades) | automatic security updates | `apt install unattended-upgrades` |

**To prepare the Raspberry Pi**

| Project | Purpose |
|---|---|
| [Raspberry Pi OS Lite 64-bit](https://www.raspberrypi.com/software/operating-systems/) | the Pi's operating system |
| [Raspberry Pi Imager](https://www.raspberrypi.com/software/) ([source](https://github.com/raspberrypi/rpi-imager)) | writes the OS to the SSD from your PC |

Thanks to the authors of all these projects.

HAL 9000 code license: MIT (see [LICENSE](LICENSE)). The models and software listed above have their own licenses.
