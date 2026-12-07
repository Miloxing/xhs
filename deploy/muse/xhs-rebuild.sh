#!/bin/bash
# xhs rebuild: idempotent. Restores ffmpeg/node/rclone binaries, venv,
# repo (clone only), and systemd units; starts the two services only
# when /home/hatch/workspace/xhs.enabled exists.
# System partition (/etc) is not persistent, so units are rewritten here.
# config/ is runtime data: NEVER git pull / reset / checkout after the
# first clone -- the program writes cookies and streamer lists back there.
#
# Backup copy: the original on the cloud computer has the real egress proxy
# address inline; fill PROXY below before using this copy.
set -u
PROXY="REPLACE_WITH_MUSE_EGRESS_PROXY"   # e.g. http://<gateway>:3128, no credentials
export HTTPS_PROXY="$PROXY"
export https_proxy="$PROXY"
export HTTP_PROXY="$PROXY"
export http_proxy="$PROXY"
export ALL_PROXY="$PROXY"
export all_proxy="$PROXY"
export NO_PROXY=localhost,127.0.0.1,::1
export no_proxy=localhost,127.0.0.1,::1
export SSL_CERT_FILE=/run/hatch/egress-tls/ca-bundle.pem
export REQUESTS_CA_BUNDLE=/run/hatch/egress-tls/ca-bundle.pem
export CURL_CA_BUNDLE=/run/hatch/egress-tls/ca-bundle.pem

WS=/home/hatch/workspace
X=$WS/xhs
BIN=$WS/bin

mkdir -p "$X/downloads" "$X/logs" "$BIN"
chmod 600 "$WS/xhs.env" 2>/dev/null || true

# --- repo: clone only if missing; never pull/reset/checkout afterwards ---
if [ ! -d "$X/.git" ]; then
  if [ -d "$X" ]; then
    echo "xhs dir exists but is not a git checkout; leaving it alone" >&2
  else
    git clone -b dev https://github.com/Miloxing/xhs.git "$X"
  fi
fi

# --- ffmpeg / node / rclone: static binaries in ~/workspace/bin ---
# Archives are kept next to the binaries; restore from them first, and
# only re-download (through the egress proxy) if both are missing.
restore_binaries() {
  local tmp
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' RETURN
  if [ ! -x "$BIN/ffmpeg" ] || [ ! -x "$BIN/ffprobe" ]; then
    if [ -f "$BIN/ffmpeg.tar.xz" ]; then
      tar --no-same-owner -xJf "$BIN/ffmpeg.tar.xz" -C "$tmp"
      cp "$tmp"/ffmpeg-*-static/ffmpeg "$BIN/ffmpeg" 2>/dev/null || true
      cp "$tmp"/ffmpeg-*-static/ffprobe "$BIN/ffprobe" 2>/dev/null || true
      chmod +x "$BIN/ffmpeg" "$BIN/ffprobe" 2>/dev/null || true
    fi
    if [ ! -x "$BIN/ffmpeg" ]; then
      curl -fsSL -o "$BIN/ffmpeg.tar.xz" https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz \
        && tar --no-same-owner -xJf "$BIN/ffmpeg.tar.xz" -C "$tmp" \
        && cp "$tmp"/ffmpeg-*-static/ffmpeg "$BIN/ffmpeg" \
        && cp "$tmp"/ffmpeg-*-static/ffprobe "$BIN/ffprobe" \
        && chmod +x "$BIN/ffmpeg" "$BIN/ffprobe"
    fi
  fi
  if [ ! -x "$BIN/node" ]; then
    if [ -f "$BIN/node.tar.xz" ]; then
      tar --no-same-owner -xJf "$BIN/node.tar.xz" -C "$tmp" --wildcards '*/bin/node'
      cp "$tmp"/node-*/bin/node "$BIN/node" 2>/dev/null || true
      chmod +x "$BIN/node" 2>/dev/null || true
    fi
    if [ ! -x "$BIN/node" ]; then
      curl -fsSL -o "$BIN/node.tar.xz" https://nodejs.org/dist/v24.22.1/node-v24.22.1-linux-x64.tar.xz \
        && tar --no-same-owner -xJf "$BIN/node.tar.xz" -C "$tmp" --wildcards '*/bin/node' \
        && cp "$tmp"/node-*/bin/node "$BIN/node" \
        && chmod +x "$BIN/node"
    fi
  fi
  if [ ! -x "$BIN/rclone" ]; then
    if [ -f "$BIN/rclone.zip" ]; then
      unzip -o -q "$BIN/rclone.zip" -d "$tmp"
      cp "$tmp"/rclone-*/rclone "$BIN/rclone" 2>/dev/null || true
      chmod +x "$BIN/rclone" 2>/dev/null || true
    fi
    if [ ! -x "$BIN/rclone" ]; then
      curl -fsSL -o "$BIN/rclone.zip" https://downloads.rclone.org/rclone-current-linux-amd64.zip \
        && unzip -o -q "$BIN/rclone.zip" -d "$tmp" \
        && cp "$tmp"/rclone-*/rclone "$BIN/rclone" \
        && chmod +x "$BIN/rclone"
    fi
  fi
}
restore_binaries

# --- venv: never rebuild it if it already exists in ~/workspace ---
# Only create it (and pip install) when it is missing, or when the
# existing venv cannot import the required packages.
if [ ! -x "$X/venv/bin/python" ]; then
  python3 -m venv "$X/venv"
  "$X/venv/bin/pip" install -q --upgrade pip
  "$X/venv/bin/pip" install -q -r "$X/requirements.txt" pytest
elif ! "$X/venv/bin/python" -c "import requests, loguru, httpx, execjs" 2>/dev/null; then
  "$X/venv/bin/pip" install -q -r "$X/requirements.txt" pytest
fi

# --- units (rewritten every rebuild, /etc is ephemeral) ---
cat > /etc/systemd/system/xhs-recorder.service <<'EOF'
[Unit]
Description=XHS live recorder (DouyinLiveRecorder branch, python main.py)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
Group=root
WorkingDirectory=/home/hatch/workspace/xhs
EnvironmentFile=/home/hatch/workspace/xhs.env
ExecStart=/home/hatch/workspace/xhs/venv/bin/python main.py
Restart=always
RestartSec=10
KillSignal=SIGINT
TimeoutStopSec=180
StandardInput=null
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/xhs-upload.service <<'EOF'
[Unit]
Description=XHS upload to 1fichier (rclone_upload.py watch, move mode)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
Group=root
WorkingDirectory=/home/hatch/workspace/xhs
EnvironmentFile=/home/hatch/workspace/xhs.env
ExecStart=/home/hatch/workspace/xhs/venv/bin/python /home/hatch/workspace/xhs/rclone_upload.py --watch --dest "1f:milo/xhs" --mode move --scan-interval 30 --min-age 60 --rclone /home/hatch/workspace/bin/rclone
Restart=always
RestartSec=10
KillSignal=SIGINT
TimeoutStopSec=60
StandardInput=null
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/xhs-watch.service <<'EOF'
[Unit]
Description=XHS liveness check (run xhs-watch.sh)
After=network.target

[Service]
Type=oneshot
User=root
Group=root
ExecStart=/home/hatch/workspace/xhs-watch.sh
StandardOutput=journal
StandardError=journal
EOF

cat > /etc/systemd/system/xhs-watch.timer <<'EOF'
[Unit]
Description=XHS liveness check every 5 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable xhs-watch.timer
systemctl start xhs-watch.timer

# --- services only when explicitly enabled ---
# start, not restart: xhs-watch runs this when only one service is down, and a
# restart would cut a recording in progress in the other one.
if [ -f "$WS/xhs.enabled" ]; then
  systemctl enable xhs-recorder.service
  systemctl enable xhs-upload.service
  systemctl start xhs-recorder.service
  systemctl start xhs-upload.service
else
  systemctl stop xhs-recorder.service 2>/dev/null || true
  systemctl stop xhs-upload.service 2>/dev/null || true
  systemctl disable xhs-recorder.service 2>/dev/null || true
  systemctl disable xhs-upload.service 2>/dev/null || true
fi
