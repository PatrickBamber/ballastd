#!/usr/bin/env bash
set -u
if ! command -v uv >/dev/null 2>&1; then
  echo "verify-release: uv is not installed or not on PATH, see https://docs.astral.sh/uv/" >&2
  exit 127
fi
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)" || exit 1
cd -- "$root" || exit 1
exec uv run --extra dev --extra tray --extra links --project "$root" \
  python scripts/verify_release.py "$@"
