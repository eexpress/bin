#!/bin/bash
podman run --rm -i \
  --network none \
  --cap-drop ALL \
  --security-opt no-new-privileges \
  -v "$PWD":/work:z \
  -w /work \
  vala-gtk4 \
  bash "$@"
