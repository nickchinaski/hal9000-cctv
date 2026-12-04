#!/bin/bash
# Scarica i 3 modelli ONNX da OpenCV Zoo (github.com/opencv/opencv_zoo) nella cartella models/.
#   YuNet  (rilevamento volti)        ~0.2 MB   MIT
#   SFace  (riconoscimento volti)     ~37 MB    Apache-2.0
#   NanoDet-Plus (rilevamento persone) ~3.8 MB  Apache-2.0
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p models
Z=https://github.com/opencv/opencv_zoo/raw/main/models
get() {
  if [ -s "models/$2" ]; then echo "ok    $2 (gia' presente)"; return; fi
  echo "scarico $2 ..."
  curl -fSL --retry 3 -o "models/$2.part" "$Z/$1/$2"
  mv "models/$2.part" "models/$2"
}
get face_detection_yunet      face_detection_yunet_2023mar.onnx
get face_recognition_sface    face_recognition_sface_2021dec.onnx
get object_detection_nanodet  object_detection_nanodet_2022nov.onnx
ls -l models/*.onnx
