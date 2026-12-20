#!/bin/sh
# One-command setup of the Claude <-> Shot Library bridge (macOS): finds Node 22+ and runs
# installer/setup.mjs with the same flags (help: sh mcp/setup.sh --help).
set -eu

DIR="$(cd "$(dirname "$0")" && pwd)"

NODE="$(command -v node 2>/dev/null || true)"
if [ -z "$NODE" ]; then
  # Terminal sessions without Homebrew's PATH still find the usual installs.
  for p in /opt/homebrew/bin/node /usr/local/bin/node; do
    if [ -x "$p" ]; then NODE="$p"; break; fi
  done
fi
if [ -z "$NODE" ]; then
  echo "Node.js not found. Install it (version 22 or newer) with Homebrew: brew install node. Or get the LTS from https://nodejs.org. Then run this script again." >&2
  exit 1
fi

MAJOR="$("$NODE" -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
case "$MAJOR" in
  ''|*[!0-9]*) MAJOR=0 ;;
esac
if [ "$MAJOR" -lt 22 ]; then
  echo "The bridge needs Node.js 22 or newer, this is $("$NODE" -v 2>/dev/null || echo '?') at $NODE. Update it (brew upgrade node, or the LTS from https://nodejs.org) and run this script again." >&2
  exit 1
fi

exec "$NODE" "$DIR/installer/setup.mjs" "$@"
