#!/bin/sh
# Install the CLI from the public mirror, including when piped into sh.
set -eu

install_machgen() {
    if ! command -v uv >/dev/null 2>&1; then
        uv_bin="${UV_INSTALL_DIR:-${HOME}/.local/bin}"
        if [ ! -x "$uv_bin/uv" ]; then
            echo "Installing uv from Astral..." >&2
            installer=$(mktemp)
            trap 'rm "$installer"' EXIT
            curl -fsSL --proto '=https' --proto-redir '=https' https://astral.sh/uv/install.sh -o "$installer"
            UV_INSTALL_DIR="$uv_bin" UV_NO_MODIFY_PATH=1 sh "$installer"
        fi
        uv="$uv_bin/uv"
    else
        uv=$(command -v uv)
    fi

    "$uv" tool install --no-config --python '>=3.11' \
        --refresh-package machgen-cli --reinstall-package machgen-cli \
        'machgen-cli @ https://github.com/MachGen/machgen-cli/archive/refs/heads/main.tar.gz'
    bin=$("$uv" tool dir --bin --no-config)
    "$bin/machgen" --help >/dev/null
    echo "Installed $bin/machgen"
    if [ "$(command -v machgen || true)" != "$bin/machgen" ]; then
        echo "Put $bin first on PATH and restart your coding agent."
    fi
    echo "Run machgen auth status to check your credentials."
}

install_machgen
