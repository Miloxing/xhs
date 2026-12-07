#!/bin/bash
# xhs liveness: if xhs is enabled but either service is down, rebuild.
# Rebuild itself only starts the services when /home/hatch/workspace/xhs.enabled exists.
if [ -f /home/hatch/workspace/xhs.enabled ]; then
  if ! systemctl is-active --quiet xhs-recorder.service; then
    exec /home/hatch/workspace/xhs-rebuild.sh
  fi
  if ! systemctl is-active --quiet xhs-upload.service; then
    exec /home/hatch/workspace/xhs-rebuild.sh
  fi
fi
