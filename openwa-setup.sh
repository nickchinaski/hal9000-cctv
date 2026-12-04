#!/bin/bash
# Collega il numero WhatsApp del bot (meglio una SIM dedicata, non il tuo numero personale)
# tramite OpenWA e sceglie il gruppo che ricevera' allarmi e comandi. Scrive tutto in cctv.env.
# OpenWA e' un gateway NON ufficiale (WhatsApp Web): uso a tuo rischio, niente spam.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
API=http://127.0.0.1:2785/api
[ -f cctv.env ] || cp cctv.env.example cctv.env

echo "== attendo OpenWA..."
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
echo "== sessione $SID"
curl -s "${H[@]}" -X POST "$API/sessions/$SID/start" >/dev/null || true

status() { curl -s "${H[@]}" "$API/sessions/$SID" | py "import sys,json; d=json.load(sys.stdin); print((d.get('data') or d).get('status'))"; }
if [ "$(status)" != "ready" ]; then
  sleep 5
  read -r -p "Numero WhatsApp del BOT, con prefisso e senza + (es. 393331234567): " NUM
  NUM="${NUM//[^0-9]/}"
  CODE=$(curl -s "${H[@]}" -d "{\"phoneNumber\":\"$NUM\"}" "$API/sessions/$SID/pairing-code" |
         py "import sys,json,re; s=sys.stdin.read(); m=re.search(r'\"(?:pairingCode|code)\"\s*:\s*\"([^\"]+)\"', s); print(m.group(1) if m else s)")
  cat <<EOF

  CODICE DI COLLEGAMENTO:  $CODE
  Sul telefono del bot: WhatsApp > Impostazioni > Dispositivi collegati > Collega un dispositivo
  > "Collega con il numero di telefono" e inserisci il codice.

EOF
  for i in $(seq 90); do [ "$(status)" = "ready" ] && break; sleep 2; done
fi
[ "$(status)" = "ready" ] || { echo "Non collegato (stato: $(status)). Rilancia lo script."; exit 1; }
echo "== WhatsApp collegato!"

echo
echo "Crea (dal tuo telefono) un gruppo con il numero del bot e i familiari, poi premi INVIO."
read -r _
curl -s "${H[@]}" "$API/sessions/$SID/groups" | py "
import sys, json
d = json.load(sys.stdin); d = d if isinstance(d, list) else (d.get('groups') or d.get('data') or [])
open('/tmp/wa-groups.txt', 'w').write('\n'.join(g['id'] for g in d))
for i, g in enumerate(d, 1): print(f'  {i}) {g.get(\"name\")}  ({g[\"id\"]})')"
read -r -p "Numero del gruppo da usare: " N
CHAT=$(sed -n "${N}p" /tmp/wa-groups.txt)
setenv CCTV_WA_CHAT "$CHAT"
echo "== gruppo impostato: $CHAT"
set -a; . ./cctv.env; set +a
python3 cctv.py notify-test --text "🤖 HAL 9000 collegato! Scrivete /aiuto per i comandi."
echo "== fatto. Riavvia i servizi:  sudo systemctl restart cctv hal"
