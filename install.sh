#!/bin/sh
# install.sh — install agentic-co from a tagged GitHub Release, without cloning.
#
#   curl -fsSL https://github.com/agentic-co/agentic-co-harness/releases/latest/download/install.sh | sh
#   sh install.sh [--version vX.Y.Z] [--bin-dir DIR] [--help]
#
# Downloads the release wheel and SHA256SUMS, refuses to continue unless the
# digest matches, installs the wheel into a dedicated virtualenv, and links
# `agentic-co` into the bin dir. Safe to re-run. Never touches a node's
# config.yaml, tasks, credentials or env files.
#
# Environment:
#   AGENTIC_CO_HOME      install root; the venv lives in $AGENTIC_CO_HOME/venv
#                        (default: $HOME/.agentic-co)
#   AGENTIC_CO_REPO_URL  release source (default: the public repository)
#
# Needs: sh, curl, git (the hub dependency is installed from a git commit),
# sha256sum or shasum, and uv OR python3 >= 3.11.

set -eu

REPO_URL="${AGENTIC_CO_REPO_URL:-https://github.com/agentic-co/agentic-co-harness}"
HOME_DIR="${AGENTIC_CO_HOME:-$HOME/.agentic-co}"
BIN_DIR="$HOME/.local/bin"
VERSION=""

say() { printf '%s\n' "$*"; }
die() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

usage() {
  sed -n '2,19p' "$0" 2>/dev/null | sed 's/^# \{0,1\}//' || true
  exit 0
}

while [ $# -gt 0 ]; do
  case "$1" in
    --version) [ $# -ge 2 ] || die "--version needs a value"; VERSION="$2"; shift 2 ;;
    --version=*) VERSION="${1#--version=}"; shift ;;
    --bin-dir) [ $# -ge 2 ] || die "--bin-dir needs a value"; BIN_DIR="$2"; shift 2 ;;
    --bin-dir=*) BIN_DIR="${1#--bin-dir=}"; shift ;;
    -h|--help) usage ;;
    *) die "unknown argument: $1 (try --help)" ;;
  esac
done

have curl || die "curl is required"
have git || die "git is required (the hub dependency is installed from a pinned git commit)"
if have sha256sum; then SHA="sha256sum"; elif have shasum; then SHA="shasum -a 256"; else die "sha256sum or shasum is required"; fi

# ---- resolve the tag ------------------------------------------------------
if [ -z "$VERSION" ]; then
  final=$(curl -fsSL -o /dev/null -w '%{url_effective}' "$REPO_URL/releases/latest") \
    || die "could not resolve the latest release from $REPO_URL"
  TAG="${final##*/}"
else
  case "$VERSION" in v*) TAG="$VERSION" ;; *) TAG="v$VERSION" ;; esac
fi
# The tag goes into a URL and a filename: allow only what a release tag is.
case "$TAG" in
  v[0-9]*) ;;
  *) die "no published release found (got '$TAG')" ;;
esac
case "$TAG" in *[!0-9A-Za-z.+-]*) die "invalid release tag: $TAG" ;; esac
WANT="${TAG#v}"

# ---- already current? -----------------------------------------------------
VENV="$HOME_DIR/venv"
if [ -x "$VENV/bin/agentic-co" ]; then
  have_ver=$("$VENV/bin/agentic-co" --version 2>/dev/null | awk '{print $NF}') || have_ver=""
  if [ "$have_ver" = "$WANT" ]; then
    say "agentic-co $WANT is already installed in $VENV"
    ALREADY=1
  fi
fi
ALREADY="${ALREADY:-0}"

if [ "$ALREADY" = "0" ]; then
  # ---- download + verify --------------------------------------------------
  TMP=$(mktemp -d "${TMPDIR:-/tmp}/agentic-co-install.XXXXXX") || die "mktemp failed"
  trap 'rm -rf "$TMP"' EXIT INT TERM
  BASE="$REPO_URL/releases/download/$TAG"
  say "fetching $TAG from $REPO_URL"
  curl -fsSL -o "$TMP/SHA256SUMS" "$BASE/SHA256SUMS" || die "could not download SHA256SUMS for $TAG"
  WHEEL="agentco_harness-$WANT-py3-none-any.whl"
  line=$(grep "  $WHEEL\$" "$TMP/SHA256SUMS" || true)
  [ -n "$line" ] || die "SHA256SUMS does not list $WHEEL"
  curl -fsSL -o "$TMP/$WHEEL" "$BASE/$WHEEL" || die "could not download $WHEEL"
  (cd "$TMP" && printf '%s\n' "$line" | $SHA -c - >/dev/null) \
    || die "SHA256 verification FAILED for $WHEEL; nothing was installed"
  say "sha256 verified"

  # ---- venv + install -----------------------------------------------------
  mkdir -p "$HOME_DIR"
  if have uv; then
    [ -x "$VENV/bin/python" ] || uv venv --python ">=3.11" "$VENV" >/dev/null || die "uv could not create $VENV (need Python >= 3.11)"
    uv pip install --python "$VENV/bin/python" "$TMP/$WHEEL" || die "install failed"
  else
    have python3 || die "python3 (>= 3.11) or uv is required"
    python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
      || die "python3 >= 3.11 is required (or install uv, which can fetch one)"
    [ -x "$VENV/bin/python" ] || python3 -m venv "$VENV" || die "could not create $VENV"
    "$VENV/bin/python" -m pip install --quiet "$TMP/$WHEEL" || die "install failed"
  fi
fi

# ---- link into bin dir ----------------------------------------------------
mkdir -p "$BIN_DIR"
LINK="$BIN_DIR/agentic-co"
TARGET="$VENV/bin/agentic-co"
if [ -e "$LINK" ] || [ -h "$LINK" ]; then
  if [ ! -h "$LINK" ]; then
    die "$LINK exists and is not a symlink; move it aside or pass --bin-dir"
  fi
  [ "$(readlink "$LINK")" = "$TARGET" ] || say "replacing existing link $LINK -> $(readlink "$LINK")"
fi
ln -sf "$TARGET" "$LINK"

"$TARGET" --version
case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) say "note: $BIN_DIR is not on your PATH; add:  export PATH=\"$BIN_DIR:\$PATH\"" ;;
esac
say "next: agentic-co init   (docs/install.md)    upgrade later with: agentic-co upgrade"
