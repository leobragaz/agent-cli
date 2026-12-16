#!/usr/bin/env bash
# Install every CLI tool from bin/* into ~/.local/bin (or --dest DIR).
# Validates Python/shell syntax before writing and installs atomically via temp-file rename.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
DEST="${HOME}/.local/bin"
MODE="copy"
CHECK_ONLY=0

while [ $# -gt 0 ]; do
  case "$1" in
    --dest) DEST="$2"; shift ;;
    --link) MODE="link" ;;
    --copy) MODE="copy" ;;
    --check) CHECK_ONLY=1 ;;
    -h|--help)
      cat <<'EOF'
Usage: ./install.sh [--dest DIR] [--copy|--link] [--check]

Options:
  --dest DIR   Install destination (default: ~/.local/bin)
  --copy       Atomic file copy with mode 0755 (default)
  --link       Symlink ~/.local/bin/<tool> -> <repo>/bin/<tool>
  --check      Validate syntax and --help of all bin/* tools without installing
EOF
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

shopt -s nullglob
TOOLS=("$ROOT"/bin/*)
if [ "${#TOOLS[@]}" -eq 0 ]; then
  echo "No tools found in $ROOT/bin" >&2
  exit 1
fi

for src in "${TOOLS[@]}"; do
  [ -f "$src" ] || continue
  first_line="$(head -n 1 "$src")"
  case "$first_line" in
    *python3*|*python*)
      python3 -m py_compile "$src"
      ;;
    *sh*|*bash*|*zsh*)
      bash -n "$src"
      ;;
  esac
  "$src" --help >/dev/null
done

if [ "$CHECK_ONLY" -eq 1 ]; then
  echo "OK: validated ${#TOOLS[@]} tool(s) in $ROOT/bin"
  exit 0
fi

mkdir -p "$DEST"
for src in "${TOOLS[@]}"; do
  [ -f "$src" ] || continue
  name="$(basename "$src")"
  target="$DEST/$name"
  if [ "$MODE" = "link" ]; then
    chmod 755 "$src"
    ln -sfn "$src" "$target"
  else
    tmp="$(mktemp "$DEST/.${name}.XXXXXX")"
    cp "$src" "$tmp"
    chmod 755 "$tmp"
    mv "$tmp" "$target"
  fi
  "$target" --help >/dev/null
  echo "Installed $name -> $target ($MODE)"
done
