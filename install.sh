#!/bin/bash
# CricLive v7 — Install Script
# Works on: Termux (Android), Ubuntu/Debian, and most Linux distros
set -e

echo "═══════════════════════════════════════════"
echo "  🏏  CricLive v7 — Installer"
echo "═══════════════════════════════════════════"

# ── Detect environment ───────────────────────────────────────────────
IS_TERMUX=false
IS_UBUNTU=false

if [ -d "/data/data/com.termux" ]; then
  IS_TERMUX=true
  echo "  📱 Detected: Termux (Android)"
elif command -v apt-get &>/dev/null; then
  IS_UBUNTU=true
  echo "  🐧 Detected: Ubuntu / Debian"
else
  echo "  ⚠️  Unknown distro — attempting generic pip install"
fi

# ── Install Python & pip ─────────────────────────────────────────────
if $IS_TERMUX; then
  pkg update -y
  pkg install -y python
  # pip ships with Python in modern Termux
elif $IS_UBUNTU; then
  apt-get update -y
  apt-get install -y python3 python3-pip python3-venv
fi

# ── Resolve python / pip binary names ────────────────────────────────
PYTHON=$(command -v python3 || command -v python)
PIP=$(command -v pip3 || command -v pip)

if [ -z "$PYTHON" ]; then
  echo "  ❌  Python not found. Install python3 and retry."
  exit 1
fi
echo "  🐍 Using: $PYTHON ($($PYTHON --version))"

# ── Install Python dependencies ───────────────────────────────────────
echo "  📦 Installing Python packages…"
# --break-system-packages is safe on Termux and needed on newer Ubuntu
$PIP install --break-system-packages -r requirements.txt

# ── Move HTML files into static/ ─────────────────────────────────────
mkdir -p static
for f in index.html admin.html dashboard.html viewer.html; do
  if [ -f "$f" ]; then
    mv "$f" static/ && echo "  → moved $f → static/"
  fi
done

echo ""
echo "  ✅  Installation complete!"
echo ""
echo "  ▶  Start server:"
echo "       uvicorn main:app --host 0.0.0.0 --port 8000"
echo ""
echo "  ▶  Development (auto-reload):"
echo "       uvicorn main:app --host 0.0.0.0 --port 8000 --reload"
echo ""
echo "  🌐  Open: http://localhost:8000"
echo "  📖  Docs: http://localhost:8000/docs"
echo "═══════════════════════════════════════════"
