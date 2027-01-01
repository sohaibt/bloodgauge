#!/bin/sh
set -eu

REPO="sohaibt/bloodgauge"
DEST="${INSTALL_DIR:-/usr/local/bin}"
BIN="bloodgauge"

OS="$(uname -s | tr '[:upper:]' '[:lower:]')"
ARCH="$(uname -m)"
case "$ARCH" in
  x86_64|amd64) ARCH="x86_64" ;;
  arm64|aarch64) ARCH="arm64" ;;
  *) echo "Unsupported architecture: $ARCH" >&2; exit 1 ;;
esac

echo "Installing ${BIN} for ${OS}-${ARCH} into ${DEST}..."
if command -v curl >/dev/null 2>&1; then
  TMP="$(mktemp)"
  trap 'rm -f "$TMP"' EXIT
  URL="https://github.com/${REPO}/releases/latest/download/${BIN}-${OS}-${ARCH}"
  curl -fsSL "$URL" -o "$TMP"
  chmod +x "$TMP"
  mv "$TMP" "${DEST}/${BIN}"
  echo "Installed ${DEST}/${BIN}"
else
  echo "curl is required" >&2
  exit 1
fi
