#!/usr/bin/env bash
set -euo pipefail

# Install (or uninstall) `orchestrator` and `orchctl` launcher symlinks onto your PATH.
SOURCE="${BASH_SOURCE[0]}"
while [ -L "$SOURCE" ]; do
    DIR="$(cd -P "$(dirname "$SOURCE")" >/dev/null 2>&1 && pwd)"
    SOURCE="$(readlink "$SOURCE")"
    [[ "$SOURCE" != /* ]] && SOURCE="$DIR/$SOURCE"
done
HARNESS_DIR="$(cd -P "$(dirname "$SOURCE")" >/dev/null 2>&1 && pwd)"

INSTALL_DIR="${INSTALL_DIR:-$HOME/.local/bin}"
UNINSTALL=0

while [ "$#" -gt 0 ]; do
    case "$1" in
        --dir)
            INSTALL_DIR="$2"
            shift 2
            ;;
        --uninstall)
            UNINSTALL=1
            shift
            ;;
        -h|--help)
            cat <<EOF
Usage: ./install.sh [--dir PATH] [--uninstall]

Sets up the harness virtual environment (if needed) and symlinks
\`orchestrator\` and \`orchctl\` into PATH (default: ~/.local/bin).
EOF
            exit 0
            ;;
        *)
            echo "Unknown argument: $1" >&2
            exit 1
            ;;
    esac
done

if [ "$UNINSTALL" -eq 1 ]; then
    rm -f "$INSTALL_DIR/orchestrator" "$INSTALL_DIR/orchctl"
    echo "Removed symlinks from $INSTALL_DIR."
    exit 0
fi

VENV_DIR="$HARNESS_DIR/.venv"
if [ ! -x "$VENV_DIR/bin/orchestrator" ]; then
    echo "Creating virtual environment in $VENV_DIR..."
    python3 -m venv "$VENV_DIR"
    "$VENV_DIR/bin/pip" install -e "$HARNESS_DIR"
fi

chmod +x "$HARNESS_DIR/bin/orchestrator" "$HARNESS_DIR/bin/orchctl"
mkdir -p "$INSTALL_DIR"
ln -sfn "$HARNESS_DIR/bin/orchestrator" "$INSTALL_DIR/orchestrator"
ln -sfn "$HARNESS_DIR/bin/orchctl" "$INSTALL_DIR/orchctl"

echo "Installed launchers:"
echo "  $INSTALL_DIR/orchestrator -> $HARNESS_DIR/bin/orchestrator"
echo "  $INSTALL_DIR/orchctl      -> $HARNESS_DIR/bin/orchctl"

case ":$PATH:" in
    *":$INSTALL_DIR:"*)
        echo "Ready! Run \`orchestrator\` from any git repository."
        ;;
    *)
        echo "Note: $INSTALL_DIR is not currently in your PATH."
        echo "Add this to your shell profile (~/.bashrc or ~/.zshrc):"
        echo "  export PATH=\"$INSTALL_DIR:\$PATH\""
        ;;
esac
