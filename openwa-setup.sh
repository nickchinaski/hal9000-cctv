#!/bin/bash
# Links the bot's WhatsApp number (preferably a dedicated SIM, not your personal number)
# through OpenWA and picks the group that will receive alerts and commands. Writes everything to cctv.env.
# OpenWA is an UNOFFICIAL gateway (WhatsApp Web): use at your own risk, no spam.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
API=http://127.0.0.1:2785/api
[ -f cctv.env ] || cp cctv.env.example cctv.env

echo "== waiting for OpenWA..."
for i in $(seq 60); do curl -sf -o /dev/null "$API/health" && break || sleep 2; done
KEY=$(sudo docker exec openwa-api cat /app/data/.api-key | tr -d '\r\n ')
H=(-H "X-API-Key: $KEY" -H "Content-Type: application/json")
py() { python3 -c "$1"; }
setenv() { python3 - "$1" "$2" <<'EOF'
import re, sys
k, v = sys.argv[1], sys.argv[2]
s = open("cctv.env", encoding="utf-8").read()
s = re.sub(rf"^{k}=.*$", f"{k}={v}", s, flags=re.M) if re.search(rf"^{k}=", s, re.M) else s.rstrip("\n") + f"\n{k}={v}\n"
open("cctv.env", "w", encoding="utf-8").write(s)
EOF
}
setenv CCTV_WA_KEY "$KEY"
chmod 600 cctv.env

SID=$(grep -E '^CCTV_WA_SESSION=' cctv.env | cut -d= -f2- || true)
if [ -z "$SID" ]; then
  SID=$(curl -sf "${H[@]}" -d '{"name":"cctv-bot"}' "$API/sessions" | py "import sys,json; d=json.load(sys.stdin); print((d.get('data') or d).get('id'))")
  setenv CCTV_WA_SESSION "$SID"
fi
echo "== session $SID"
curl -s "${H[@]}" -X POST "$API/sessions/$SID/start" >/dev/null || true

status() { curl -s "${H[@]}" "$API/sessions/$SID" | py "import sys,json; d=json.load(sys.stdin); print((d.get('data') or d).get('status'))"; }
if [ "$(status)" != "ready" ]; then
  sleep 5
  read -r -p "Bot's WhatsApp number, with country code and without + (e.g. 393331234567): " NUM
  NUM="${NUM//[^0-9]/}"
  CODE=$(curl -s "${H[@]}" -d "{\"phoneNumber\":\"$NUM\"}" "$API/sessions/$SID/pairing-code" |
         py "import sys,json,re; s=sys.stdin.read(); m=re.search(r'\"(?:pairingCode|code)\"\s*:\s*\"([^\"]+)\"', s); print(m.group(1) if m else s)")
  cat <<EOF

  PAIRING CODE:  $CODE
  On the bot's phone: WhatsApp > Settings > Linked devices > Link a device
  > "Link with phone number instead" and enter the code.

EOF
  for i in $(seq 90); do [ "$(status)" = "ready" ] && break; sleep 2; done
fi
[ "$(status)" = "ready" ] || { echo "Not linked (status: $(status)). Re-run the script."; exit 1; }
echo "== WhatsApp linked!"

echo
echo "Create (from your phone) a group with the bot's number and the family members, then press ENTER."
read -r _
curl -s "${H[@]}" "$API/sessions/$SID/groups" | py "
import sys, json
d = json.load(sys.stdin); d = d if isinstance(d, list) else (d.get('groups') or d.get('data') or [])
open('/tmp/wa-groups.txt', 'w').write('\n'.join(g['id'] for g in d))
for i, g in enumerate(d, 1): print(f'  {i}) {g.get(\"name\")}  ({g[\"id\"]})')"
read -r -p "Number of the group to use: " N
CHAT=$(sed -n "${N}p" /tmp/wa-groups.txt)
setenv CCTV_WA_CHAT "$CHAT"
echo "== group set: $CHAT"
set -a; . ./cctv.env; set +a
python3 cctv.py notify-test --text "🤖 HAL 9000 collegato! Scrivete /aiuto per i comandi."
echo "== done. Restart the services:  sudo systemctl restart cctv hal"
