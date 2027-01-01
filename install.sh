#!/bin/sh
# LEO installer — macOS / Linux.
#
# Run from a checkout:   sh install.sh
# For the one-command form, see the README Quick Install section.
#
# Bootstraps a pinned uv binary (SHA-256 verified) and lets uv provision
# Python 3.12. If git is absent, it downloads the first-party source archive
# instead. It never executes a downloaded installer script.
set -eu

repo_url=${LEO_REPO_URL:-https://github.com/shoaibyazdani/leo-agent.git}
archive_url=${LEO_ARCHIVE_URL:-https://github.com/shoaibyazdani/leo-agent/archive/refs/heads/main.tar.gz}
install_dir=${LEO_INSTALL_DIR:-$HOME/.local/share/leo-agent}
bootstrap_dir=${LEO_BOOTSTRAP_DIR:-$HOME/.local/share/leo/bootstrap}
uv_version=0.12.2
uv_base_url="https://github.com/astral-sh/uv/releases/download/$uv_version"
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

case $(uname -s) in
    Linux)  os_name=Linux ;;
    Darwin) os_name=macOS ;;
    *)      os_name=$(uname -s) ;;
esac
echo "→ detected $os_name"

die() {
    echo "$*" >&2
    exit 1
}

need() {
    command -v "$1" >/dev/null 2>&1
}

download() {
    url=$1
    out=$2
    if need curl; then
        curl -fsSL --connect-timeout 15 --max-time 300 "$url" -o "$out"
    elif need wget; then
        wget -q --timeout=30 --tries=2 -O "$out" "$url"
    else
        die "curl or wget is required to download the installer prerequisites."
    fi
}

clone_repo() {
    # A slow or stalled GitHub connection must not hang the installer forever.
    # Git aborts a low-speed transfer; the watchdog caps the whole attempt.
    GIT_TERMINAL_PROMPT=0 git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=30 \
        clone --depth 1 "$repo_url" "$install_dir" &
    clone_pid=$!
    ( sleep 180; kill "$clone_pid" 2>/dev/null ) &
    watchdog_pid=$!
    if wait "$clone_pid"; then
        status=0
    else
        status=$?
    fi
    kill "$watchdog_pid" 2>/dev/null || true
    wait "$watchdog_pid" 2>/dev/null || true
    return $status
}

sha256() {
    file=$1
    if need sha256sum; then
        sha256sum "$file" | awk '{print $1}'
    elif need shasum; then
        shasum -a 256 "$file" | awk '{print $1}'
    else
        die "sha256sum or shasum is required to verify the uv download."
    fi
}

is_leo_checkout() {
    [ -f "$1/pyproject.toml" ] && grep -q '^name = "leo-agent-os"' "$1/pyproject.toml"
}

uv_asset=
uv_sha=
os=$(uname -s)
arch=$(uname -m)
case "$os" in
    Darwin)
        case "$arch" in
            x86_64) uv_asset=uv-x86_64-apple-darwin.tar.gz ;;
            arm64)  uv_asset=uv-aarch64-apple-darwin.tar.gz ;;
        esac
        ;;
    Linux)
        libc=gnu
        if ldd --version 2>&1 | grep -qi musl; then libc=musl; fi
        case "$arch" in
            x86_64)          uv_asset="uv-x86_64-unknown-linux-$libc.tar.gz" ;;
            aarch64|arm64)   uv_asset="uv-aarch64-unknown-linux-$libc.tar.gz" ;;
        esac
        ;;
esac
case "$uv_asset" in
    uv-x86_64-apple-darwin.tar.gz)          uv_sha=a6e6506a9109801222d65d17461abf4ed13bdecc5d2b13af0495418a82972c6b ;;
    uv-aarch64-apple-darwin.tar.gz)         uv_sha=fa909fea3bc06f460db79017030a221fdbc43ec4478f089cb554d8335c090817 ;;
    uv-x86_64-unknown-linux-gnu.tar.gz)     uv_sha=d66e96b5f1ca3b99806eee283a8125d33a0bd669e6e6d9bc4ab7ffda63c41bf4 ;;
    uv-aarch64-unknown-linux-gnu.tar.gz)    uv_sha=19b7f1f66895261fbaa07f8ea91da0f86337ad4e47efa594e87641c1718ffc52 ;;
    uv-x86_64-unknown-linux-musl.tar.gz)    uv_sha=2dbe8209c9592f6d1009b8565f4bf29813427907bee2236023c013101ede343f ;;
    uv-aarch64-unknown-linux-musl.tar.gz)   uv_sha=73b87f0d65d7dfcd39753a51ce65592360b02c29f8e1bc2c85cc4190fe914499 ;;
esac

UV_BIN=
ensure_uv() {
    if need uv; then
        UV_BIN=$(command -v uv)
        return 0
    fi
    if [ -x "$bootstrap_dir/uv" ]; then
        UV_BIN="$bootstrap_dir/uv"
        return 0
    fi
    [ -n "$uv_asset" ] && [ -n "$uv_sha" ] || return 1
    need tar || return 1
    mkdir -p "$bootstrap_dir"
    archive="$bootstrap_dir/$uv_asset"
    echo "→ downloading uv $uv_version"
    if ! download "$uv_base_url/$uv_asset" "$archive"; then
        rm -f "$archive"
        return 1
    fi
    actual=$(sha256 "$archive")
    if [ "$actual" != "$uv_sha" ]; then
        rm -f "$archive"
        echo "uv checksum mismatch; falling back to system Python." >&2
        return 1
    fi
    if ! tar -xzf "$archive" -C "$bootstrap_dir"; then
        rm -f "$archive"
        return 1
    fi
    rm -f "$archive"
    candidate=$(find "$bootstrap_dir" -type f -name uv | head -n 1)
    if [ -z "$candidate" ]; then
        return 1
    fi
    chmod +x "$candidate"
    UV_BIN=$candidate
    return 0
}

refresh_preserving_config() (
    config=$1/leo.yaml
    shift
    if [ -f "$config" ] || [ -L "$config" ]; then
        backup=$(mktemp -d "${config%/*}/.leo-config.XXXXXXXX") || exit 1
        # Move the original aside so an archive copy cannot write through a config symlink.
        trap '
            if [ -e "$backup/leo.yaml" ] || [ -L "$backup/leo.yaml" ]; then
                if [ -d "$config" ] || ! mv -f "$backup/leo.yaml" "$config"; then
                    die "could not restore $config; the original is at $backup/leo.yaml."
                fi
            fi
            rmdir "$backup"
        ' 0
        trap 'exit 1' HUP INT TERM
        mv "$config" "$backup/leo.yaml" || exit 1
    fi
    "$@"
)

refresh_checkout() {
    dir=$1
    if [ -d "$dir/.git" ]; then
        need git || die "git is required to update the existing checkout at $dir."
        echo "→ updating existing LEO checkout at $dir"
        git -C "$dir" fetch --quiet origin main || die "could not fetch origin/main for $dir."
        # Never install stale tracked code. Untracked operator state (.leo/data)
        # is left in place; only tracked files move to origin/main.
        refresh_preserving_config "$dir" git -C "$dir" reset --hard origin/main ||
            die "could not reset $dir to origin/main."
    else
        echo "→ existing LEO install at $dir is not a git checkout; refreshing from the source archive"
        need tar || die "tar is required to unpack the LEO source archive."
        tmp=$(mktemp -d)
        download "$archive_url" "$tmp/leo.tar.gz" || die "could not download the LEO source archive."
        tar -xzf "$tmp/leo.tar.gz" -C "$tmp" || die "could not unpack the LEO source archive."
        src=
        for candidate in "$tmp"/*; do
            if [ -d "$candidate" ] && is_leo_checkout "$candidate"; then
                src=$candidate
                break
            fi
        done
        [ -n "$src" ] || die "the downloaded archive did not contain the LEO checkout."
        refresh_preserving_config "$dir" cp -R "$src"/. "$dir"/ ||
            die "could not refresh $dir from the source archive."
        rm -rf "$tmp"
    fi
}

if is_leo_checkout "$script_dir"; then
    repo_dir=$script_dir
elif is_leo_checkout "$install_dir"; then
    # An install directory is not a dev checkout: always bring it to main.
    # (A checkout you run install.sh from keeps whatever branch you chose.)
    refresh_checkout "$install_dir"
    repo_dir=$install_dir
else
    cloned=0
    install_existed=0
    [ -e "$install_dir" ] && install_existed=1
    if need git; then
        echo "→ fetching LEO source into $install_dir"
        mkdir -p "$(dirname -- "$install_dir")"
        if clone_repo; then
            cloned=1
        fi
    fi
    if [ "$cloned" -ne 1 ] && [ "$install_existed" -eq 0 ]; then
        rm -rf "$install_dir"
    fi
    if [ "$cloned" -ne 1 ]; then
        echo "→ downloading LEO source archive"
        need tar || die "tar is required to unpack the LEO source archive."
        tmp=$(mktemp -d)
        download "$archive_url" "$tmp/leo.tar.gz" || die "could not download the LEO source archive."
        tar -xzf "$tmp/leo.tar.gz" -C "$tmp" || die "could not unpack the LEO source archive."
        src=
        for candidate in "$tmp"/*; do
            if [ -d "$candidate" ] && is_leo_checkout "$candidate"; then
                src=$candidate
                break
            fi
        done
        [ -n "$src" ] || die "the downloaded archive did not contain the LEO checkout."
        mkdir -p "$install_dir"
        cp -R "$src"/. "$install_dir"/
        rm -rf "$tmp"
    fi
    repo_dir=$install_dir
fi
cd "$repo_dir"

installed=0
if ensure_uv; then
    echo "→ creating/updating .venv with uv"
    # --clear makes a re-run deterministic: uv would otherwise ask whether to
    # replace an existing .venv, and under the one-line pipe install it read the answer from
    # the rest of the installer script.
    if "$UV_BIN" venv --clear --python 3.12 .venv && \
       "$UV_BIN" pip install --python .venv/bin/python -e .; then
        installed=1
    else
        echo "→ uv install failed; trying system Python" >&2
    fi
fi
if [ "$installed" -ne 1 ]; then
    if need python3; then
        if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
            die "Could not provision Python 3.12; uv failed and python3 is older than 3.11."
        fi
        echo "→ creating/updating .venv with python3"
        python3 -m venv --clear .venv
        .venv/bin/python -m pip install --upgrade pip >/dev/null
        .venv/bin/python -m pip install -e .
    else
        die "Could not provision Python 3.12; uv failed and python3 is not installed."
    fi
fi

echo "→ initializing local state"
mkdir -p "$HOME/.config/leo"
./.venv/bin/python -m leo.interfaces.cli init >/dev/null

bindir=${LEO_BIN_DIR:-$HOME/.local/bin}
mkdir -p "$bindir"
launcher="$bindir/leo"
cat > "$launcher" <<LAUNCHER
#!/bin/sh
# LEO launcher (generated by install.sh)
repo="$repo_dir"
env_file="\${LEO_ENV_FILE:-\$HOME/.config/leo/env}"
if [ -f "\$env_file" ]; then
    # set -a exports every assignment: a sourced file otherwise sets shell
    # variables the Python child never sees.
    set -a
    . "\$env_file"
    set +a
fi
cd "\$repo" || exit 1
exec "\$repo/.venv/bin/python" -m leo.interfaces.cli "\$@"
LAUNCHER
chmod +x "$launcher"

echo "→ installed $launcher"
case ":$PATH:" in
    *":$bindir:"*) ;;
    *) echo "Add $bindir to PATH (e.g. in ~/.zshrc: export PATH=\"$bindir:\$PATH\")" ;;
esac

# The one-line pipe install leaves stdin at EOF once the script is read, so the wizard's
# prompts would abort. Re-attach the user's keyboard through the controlling
# terminal; with no terminal at all (CI) skip onboarding instead of hanging.
if [ "${LEO_SKIP_ONBOARD:-0}" = "1" ]; then
    echo "→ onboarding skipped; run: leo onboard"
elif [ -t 0 ]; then
    echo "→ starting onboarding"
    exec "$launcher" onboard "$@"
elif [ -r /dev/tty ] && (exec 3</dev/tty) 2>/dev/null; then
    echo "→ starting onboarding"
    exec "$launcher" onboard "$@" </dev/tty
else
    echo "→ no terminal available; onboarding skipped; run: leo onboard"
fi
