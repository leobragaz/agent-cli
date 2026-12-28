#!/usr/bin/env bash
# Manifest-driven installer for agent-cli tools and agent wiring.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
exec python3 "$ROOT/installer/install.py" --repo-root "$ROOT" "$@"
