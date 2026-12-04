#!/bin/bash
# Registrazione continua dalla camera Tapo (stream1 = alta qualita') in spezzoni da 10 secondi:
#   rec/AAAA-MM-GG/HH-MM-SS.mp4      (servizio cctv-rec; i giorni vecchi li cancella hal.py)
# Audio della camera convertito in AAC (il formato originale G.711 non sta negli mp4).
cd "$(dirname "$(readlink -f "$0")")" || exit 1
set -a; . ./cctv.env; set +a
SRC="${CCTV_REC_SOURCE:-${CCTV_SOURCE%stream2}stream1}"

# ffmpeg non crea da solo la cartella del giorno: preparo oggi e domani, ogni 10 minuti
mkdirs() { mkdir -p "rec/$(date +%F)" "rec/$(date -d tomorrow +%F)"; }
mkdirs
( while sleep 600; do mkdirs; done ) &
MK=$!
trap 'kill $MK 2>/dev/null' EXIT

ffmpeg -nostdin -hide_banner -loglevel error \
  -rtsp_transport tcp -timeout 10000000 -fflags +genpts+discardcorrupt -i "$SRC" \
  -map 0:v:0 -map "0:a:0?" -c:v copy -c:a aac -b:a 32k \
  -f segment -segment_time 10 -segment_atclocktime 1 -reset_timestamps 1 -strftime 1 \
  "rec/%Y-%m-%d/%H-%M-%S.mp4"
echo "ffmpeg terminato (codice $?): systemd lo riavvia"
