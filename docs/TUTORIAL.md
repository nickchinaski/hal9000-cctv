# Tutorial: build your own "HAL 9000" CCTV

A step-by-step guide, written for people who have never used a Raspberry Pi.
It takes about an afternoon. At the end you'll have a camera that recognizes your family
and posts to the family WhatsApp group when someone it doesn't know is at the door.

![How it works](schema.svg)

> The bot talks to the family in **Italian** (`/foto`, `/stato`, …). See the language note in the [README](../README.md).

---

## 1. What to buy (about €150–200)

| Item | Notes |
|---|---|
| Raspberry Pi 4 (4 or 8 GB) | with the **official** 5.1 V 3 A power supply: a weak supply causes freezes |
| USB SSD, 256 GB or more | continuous recording takes about 12 GB per day |
| IP camera with RTSP | e.g. TP-Link Tapo C200/C210 (about €20–30) |
| A SIM with WhatsApp | a number **dedicated** to the bot, on an old phone that stays on |
| Optional: small UPS | so a power cut doesn't switch everything off |

## 2. Set up the camera

1. Install the Tapo camera with its app and connect it to Wi-Fi.
2. In the app: *Settings → Advanced settings → Camera account*. Create a username and password: the Raspberry Pi uses them to read the video.
3. Note the camera's IP address (in the app, *Device info*).
4. The video address will be: `rtsp://USERNAME:PASSWORD@CAMERA_IP:554/stream2`
5. Place the camera so that it sees **the face** of whoever comes in, at head height or slightly above.

## 3. Set up the Raspberry Pi

1. On your PC, download **Raspberry Pi Imager** from the official site, raspberrypi.com.
2. Connect the SSD to the PC and choose *Raspberry Pi OS Lite (64-bit)*.
3. In the settings (gear icon):
   - hostname `cctv`, user `cctv` with a password;
   - enable **SSH**;
   - set your time zone and keyboard layout.
4. Write the SSD, plug it into the Pi (a **blue** USB port) and power it on. The first boot takes a few minutes.
5. From your PC (PowerShell or Terminal), log in to the Pi:
   ```bash
   ssh cctv@cctv.local
   ```
   If `cctv.local` doesn't work, use the Pi's IP address, which you can find on your router's page.

> Pi won't boot from the SSD? Its bootloader may be old: boot it once from a microSD card with Raspberry Pi OS and run `sudo rpi-eeprom-update -a`.

## 4. Install the software

On the Pi:
```bash
sudo apt-get install -y git
git clone https://github.com/nickchinaski/hal9000-cctv.git ~/cctv-ai
cd ~/cctv-ai && ./install.sh
```
The script installs everything by itself (OpenCV, ffmpeg, Docker, the AI models, the services). It takes 10–20 minutes.
The list of third-party projects, with download links, is in the README, section [Third-party projects and where to get them](../README.md#third-party-projects-and-where-to-get-them).

Then open the configuration:
```bash
nano cctv.env
```
Fill in at least:
- `CCTV_SOURCE=` with the RTSP address from step 2;
- `CCTV_CAMERA_MAC=` with the camera's MAC address, shown in the Tapo app or on your router.

Save with `Ctrl+O`, Enter, then `Ctrl+X`.

## 5. Link WhatsApp

1. On the bot's phone, create a **group** (e.g. "HAL 9000") with the family members who should get the alerts.
2. On the Pi:
   ```bash
   ./openwa-setup.sh
   ```
3. The script shows an **8-character code**. On the bot's phone open WhatsApp → *Linked devices → Link a device → Link with phone number instead*, and enter the code.
4. The script lists the groups: pick the one you created in step 1.

## 6. Teach it your family's faces

Each person needs 5–15 photos of their face (selfies are perfect), with different lighting and angles.

1. From your PC, copy the photos to the Pi, into a folder named after the person:
   ```bash
   scp -r C:\path\to\photos\Mario cctv@cctv.local:cctv-ai/known_faces/
   ```
2. On the Pi:
   ```bash
   cd ~/cctv-ai
   sudo systemctl stop cctv
   python3 cctv.py enroll-folder --name Mario --folder known_faces/Mario
   ```
3. The most important step is the live capture. The person stands in front of the door and **slowly** turns their head for 25 seconds:
   ```bash
   python3 cctv.py enroll --auto --seconds 25 --min-size 70 --name Mario
   sudo systemctl start cctv
   ```
Repeat for each family member. The more live samples, the fewer false alarms.

## 7. Switch everything on and test

```bash
sudo systemctl restart cctv cctv-rec hal
sudo systemctl start cctv-watchdog.timer
```
The group receives "✅ HAL 9000: sorveglianza attiva" ("surveillance active"). Try the commands by writing in the group:

- `/foto` → a photo from the camera right now
- `/stato` → whether everything is fine
- `/video` → the last 20 seconds
- `/aiuto` → all commands

If you get an alert for someone you know, reply `/nome Mario`: from then on it recognizes them.

## 8. Final touches (recommended)

- **Emergency email**: `./setup-mail.sh` emails you if the camera or WhatsApp stops. It needs a Gmail *app password*.
- **Fixed IPs**: in your router, set a *DHCP reservation* for the Pi and for the camera.
- **Security**: once you've checked that you can log in with an SSH key, disable password login (see the README).
- **Backup**: on a Windows PC, `backup-cctv.ps1` copies the faces and the diary every day (see the README).

## Common problems

| Problem | Fix |
|---|---|
| `/stato` says "Camera NON trasmette" (camera not streaming) | check the camera (solid light) and the RTSP address in `cctv.env` |
| No reply to commands | the bot's phone must be on and online; commands start with `/` |
| A family member keeps showing up as unknown | redo the live capture (step 6.3) in good light |
| The Pi freezes or reboots | almost always the power supply: use the official one |

To see what's happening live: `journalctl -u cctv -f`

---

**Privacy**: recordings stay on the Pi at home. If the camera sees shared spaces or the street,
inform people who pass by (a sign) and follow local privacy law (GDPR in the EU).
