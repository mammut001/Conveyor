#!/usr/bin/env bash
# Reuse a cached Python venv across CI backend jobs; fall back to local .venv.
set -euo pipefail

CACHE_ROOT="${CI_VENV_CACHE:-/venv-cache}"
PY="${CI_PYTHON:-python}"

if [[ ! -f requirements.txt ]]; then
  echo "[ci_venv] missing requirements.txt" >&2
  exit 1
fi

link_venv() {
  local target="$1"
  if [[ -L .venv ]]; then
    rm -f .venv
  elif [[ -e .venv ]]; then
    rm -rf .venv
  fi
  ln -s "$target" .venv
}

if [[ ! -d "$CACHE_ROOT" || ! -w "$CACHE_ROOT" ]]; then
  echo "[ci_venv] cache root unavailable (${CACHE_ROOT}); building local .venv" >&2
  if [[ -L .venv ]]; then
    rm -f .venv
  elif [[ -e .venv ]]; then
    rm -rf .venv
  fi
  "$PY" -m venv .venv
  .venv/bin/python -m pip install -r requirements.txt
  exit 0
fi

CACHE_ROOT="$(cd "$CACHE_ROOT" && pwd -P)"

sha256_hex() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum | awk '{print $1}'
  else
    shasum -a 256 | awk '{print $1}'
  fi
}

py_ver="$("$PY" --version 2>&1)"
iso_week="$(date -u +%G-W%V)"
key="$(
  {
    cat requirements.txt
    printf '\n%s\n%s\n' "$py_ver" "$iso_week"
  } | sha256_hex
)"

TARGET="${CACHE_ROOT}/${key}"

prune_old_keys() {
  local entry name own_tmp=""
  # This job's temp dir only. Another job's fresh dir stays; -mtime is the age rule.
  if [[ -n "${TMP_DIR:-}" ]]; then
    own_tmp="$(basename "$TMP_DIR")"
  fi
  # -P prevents following symlinks out of CACHE_ROOT.
  while IFS= read -r -d '' entry; do
    name="$(basename "$entry")"
    if [[ "$name" == "$key" || ( -n "$own_tmp" && "$name" == "$own_tmp" ) ]]; then
      continue
    fi
    if [[ -L "$entry" || ! -d "$entry" ]]; then
      continue
    fi
    rm -rf -- "$entry" 2>/dev/null || true
  done < <(find -P "$CACHE_ROOT" -mindepth 1 -maxdepth 1 -type d -mtime +14 -print0 2>/dev/null || true)
}

if [[ ! -L "$TARGET" && -d "$TARGET" && -f "${TARGET}/.ready" ]]; then
  echo "[ci_venv] reusing cached venv ${key}" >&2
  touch "$TARGET" 2>/dev/null || true
  link_venv "$TARGET"
  prune_old_keys
  exit 0
fi

# Unique directory: two containers can share a host cache and the same PID.
TMP_DIR="$(mktemp -d "${CACHE_ROOT}/${key}.tmp.XXXXXXXX")"
cleanup() {
  if [[ -n "${TMP_DIR:-}" && -d "${TMP_DIR}" ]]; then
    rm -rf -- "${TMP_DIR}"
  fi
}
trap cleanup EXIT
# python -m venv accepts an existing empty directory.
chmod 755 "$TMP_DIR"

echo "[ci_venv] building cached venv ${key}" >&2
"$PY" -m venv "$TMP_DIR"
"${TMP_DIR}/bin/python" -m pip install -r requirements.txt
touch "${TMP_DIR}/.ready"

if [[ ! -L "$TARGET" && -d "$TARGET" && -f "${TARGET}/.ready" ]]; then
  echo "[ci_venv] reusing venv built concurrently for ${key}" >&2
elif mv --version >/dev/null 2>&1; then
  # GNU mv -T avoids nesting TMP_DIR inside TARGET when another job wins the race.
  if ! mv -T -- "$TMP_DIR" "$TARGET" 2>/dev/null; then
    if [[ ! -L "$TARGET" && -d "$TARGET" && -f "${TARGET}/.ready" ]]; then
      echo "[ci_venv] reusing venv built concurrently for ${key}" >&2
    else
      echo "[ci_venv] failed to publish cached venv at ${TARGET}" >&2
      exit 1
    fi
  fi
else
  if ! mv -- "$TMP_DIR" "$TARGET" 2>/dev/null; then
    if [[ ! -L "$TARGET" && -d "$TARGET" && -f "${TARGET}/.ready" ]]; then
      echo "[ci_venv] reusing venv built concurrently for ${key}" >&2
    else
      echo "[ci_venv] failed to publish cached venv at ${TARGET}" >&2
      exit 1
    fi
  elif [[ -d "${TARGET}/$(basename "$TMP_DIR")" ]]; then
    # BSD mv lacks -T, so undo nesting if another job created TARGET first.
    rm -rf -- "${TARGET}/$(basename "$TMP_DIR")"
    if [[ ! -L "$TARGET" && -d "$TARGET" && -f "${TARGET}/.ready" ]]; then
      echo "[ci_venv] reusing venv built concurrently for ${key}" >&2
    else
      echo "[ci_venv] concurrent build left incomplete ${TARGET}" >&2
      exit 1
    fi
  fi
fi

touch "$TARGET" 2>/dev/null || true
link_venv "$TARGET"
prune_old_keys
