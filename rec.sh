#!/bin/bash
# Continuous recording from the Tapo camera (stream1 = high quality) in 10-second segments:
#   rec/AAAA-MM-GG/HH-MM-SS.mp4      (cctv-rec service; hal.py deletes old days)
# Camera audio is converted to AAC (the original G.711 format does not fit in mp4).
cd "$(dirname "$(readlink -f "$0")")" || exit 1
set -a; . ./cctv.env; set +a
SRC="${CCTV_REC_SOURCE:-${CCTV_SOURCE%stream2}stream1}"

# ffmpeg does not create the day folder by itself: prepare today and tomorrow, every 10 minutes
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
echo "ffmpeg exited (code $?): systemd restarts it"
