#!/bin/sh
# Install WebLens on Linux and macOS: private virtual environment, the package,
# and (unless --skip-browser) a browser for the live engine.
#
# Usage:
#   sh scripts/install.sh [--install-dir DIR] [--skip-browser] [--no-playwright]
#
# Run it from a checkout of the repository, or pipe it from a clone:
#   curl -fsSL https://raw.githubusercontent.com/Tusharkapoor-oop/AI-native-browser/main/scripts/install.sh | sh
#
# Defaults:
#   install dir : ${XDG_DATA_HOME:-$HOME/.local/share}/weblens
#   source      : this checkout when pyproject.toml is next to scripts/,
#                 otherwise a fresh `git clone` of the public repository
#
# After install:
#   "$INSTALL_DIR/venv/bin/weblens" doctor
#   export PATH="$INSTALL_DIR/venv/bin:$PATH"
#   export WEBLENS_BROWSER_AGENT_ENABLED=true
#   export WEBLENS_API_KEYS='{"me":"a-long-random-key"}'
#   weblens serve --http --profile full
#
# The live engine can either use Playwright's Chromium (installed below) or a
# system Chrome/Chromium/Edge with WEBLENS_BROWSER_BACKEND=devtools, which needs
# no Playwright or Node at all.

set -eu

REPO_URL="https://github.com/Tusharkapoor-oop/AI-native-browser.git"
PACKAGE="ai-native-browser"

INSTALL_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/weblens"
SKIP_BROWSER=0
SKIP_PLAYWRIGHT=0

usage() {
    sed -n '2,30p' "$0" 2>/dev/null || cat <<'EOF'
Install WebLens: private virtual environment plus browser.
Usage: sh scripts/install.sh [--install-dir DIR] [--skip-browser] [--no-playwright]
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --install-dir)
            [ "$#" -ge 2 ] || { echo "error: --install-dir needs a value" >&2; exit 2; }
            INSTALL_DIR="$2"
            shift 2
            ;;
        --install-dir=*)
            INSTALL_DIR="${1#--install-dir=}"
            shift
            ;;
        --skip-browser)
            SKIP_BROWSER=1
            shift
            ;;
        --no-playwright)
            SKIP_BROWSER=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "error: unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

find_python() {
    for candidate in python3.13 python3.12 python3.11 python3; do
        if command -v "$candidate" >/dev/null 2>&1; then
            if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
                printf '%s\n' "$candidate"
                return 0
            fi
        fi
    done
    return 1
}

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd || true)
repo_root=""
from_source=0
if [ -n "$script_dir" ] && [ -f "$script_dir/../pyproject.toml" ]; then
    repo_root=$(CDPATH= cd -- "$script_dir/.." && pwd)
    from_source=1
fi

PYTHON=$(find_python) || {
    echo "error: Python 3.11 or newer is required. Install it from your package manager or https://www.python.org/downloads/ and re-run." >&2
    exit 1
}

VENV="$INSTALL_DIR/venv"
VENV_PY="$VENV/bin/python"
WEBLENS="$VENV/bin/weblens"
mkdir -p "$INSTALL_DIR"

echo "WebLens installer"
echo "  install dir : $INSTALL_DIR"
if [ "$from_source" -eq 1 ]; then
    echo "  source      : $repo_root"
else
    echo "  source      : $REPO_URL"
    command -v git >/dev/null 2>&1 || {
        echo "error: git is required to install from the repository; clone it first or install git." >&2
        exit 1
    }
    src_dir="$INSTALL_DIR/src"
    if [ -d "$src_dir/.git" ]; then
        git -C "$src_dir" pull --ff-only
    else
        rm -rf "$src_dir"
        git clone --depth 1 "$REPO_URL" "$src_dir"
    fi
    repo_root="$src_dir"
fi

if [ ! -x "$VENV_PY" ]; then
    echo "Creating virtual environment..."
    "$PYTHON" -m venv "$VENV"
fi

echo "Installing WebLens..."
"$VENV_PY" -m pip install --upgrade pip >/dev/null

if [ "$from_source" -eq 1 ]; then
    if [ "$SKIP_BROWSER" -eq 1 ]; then
        "$VENV_PY" -m pip install -e "$repo_root"
    else
        "$VENV_PY" -m pip install -e "$repo_root[browser]"
    fi
else
    if [ "$SKIP_BROWSER" -eq 1 ]; then
        "$VENV_PY" -m pip install "$repo_root"
    else
        "$VENV_PY" -m pip install "$repo_root[browser]"
    fi
fi

if [ "$SKIP_BROWSER" -eq 0 ]; then
    echo "Downloading Chromium for Playwright (this can take a few minutes)..."
    if ! "$VENV_PY" -m playwright install chromium; then
        echo "warning: Chromium download failed; re-run: $VENV_PY -m playwright install chromium" >&2
        echo "         or point WEBLENS_BROWSER_BACKEND=devtools at a system Chrome/Chromium/Edge." >&2
    fi
    if [ "$(uname -s 2>/dev/null || echo unknown)" = "Linux" ] && [ "$(id -u 2>/dev/null || echo 1)" != "0" ]; then
        echo "note: if Chromium reports missing system libraries, run: $VENV_PY -m playwright install-deps chromium (needs sudo)." >&2
        echo "      or install your distribution's chromium package and set WEBLENS_BROWSER_BACKEND=devtools." >&2
    fi
fi

if [ ! -x "$WEBLENS" ]; then
    echo "error: install finished but $WEBLENS is missing." >&2
    exit 1
fi

echo ""
echo "WebLens is installed."
echo "  add to PATH     : export PATH=\"$VENV/bin:\$PATH\""
echo "  diagnostics     : $WEBLENS doctor"
echo "  one-shot goal   : $WEBLENS agent 'Summarize the first heading' --url https://example.com"
echo "  server + tools  : WEBLENS_API_KEYS='{\"me\":\"a-long-random-key\"}' $WEBLENS serve --http --profile full"
echo ""
echo "For the built-in goal runner, point it at any OpenAI-compatible endpoint (Ollama, LM Studio, llama.cpp, vLLM):"
echo "  export WEBLENS_LLM_BASE_URL=\"http://127.0.0.1:11434/v1\""
echo "  export WEBLENS_LLM_MODEL=\"qwen2.5:7b\""
echo "A hosted endpoint also needs WEBLENS_LLM_API_KEY."
