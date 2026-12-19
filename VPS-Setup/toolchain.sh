#!/usr/bin/env bash
# User-only Node.js, npm and pnpm for a development checkout on Linux.
set -euo pipefail
umask 077
[[ $(id -u) != 0 ]] || { echo "Run as the development user, without sudo." >&2; exit 1; }
cd "$HOME"
for c in curl tar xz gpgv sha256sum python3; do command -v "$c" >/dev/null || { echo "Missing $c"; exit 1; }; done
case "$(uname -sm)" in
 "Linux x86_64") arch=x64 ;;
 "Linux aarch64") arch=arm64 ;;
 *) echo "Expected Linux x64 or arm64 with glibc."; exit 1 ;;
esac
version=${NODE_VERSION:-22.24.0}
[[ $version =~ ^22\.[0-9]+\.[0-9]+$ ]] || exit 1
pn=10.29.1
[[ $pn =~ ^10\.[0-9]+\.[0-9]+$ ]] || { echo "Check the repo packageManager pin."; exit 1; }
bin="$HOME/.local/bin"
root="$HOME/.local/opt/claude-dev"
mkdir -p "$bin" "$root"
export PATH="$bin:$PATH"
dist="node-v$version-linux-$arch"
node="$root/$dist"
pm="$root/pnpm-$pn"
for cmd in node npm npx pnpm pnpx; do
 if [[ -e "$bin/$cmd" || -L "$bin/$cmd" ]]; then
   [[ -L "$bin/$cmd" && $(readlink "$bin/$cmd") == "$root/"* ]] || { echo "Won't replace existing $bin/$cmd"; exit 1; }
 fi
done
stage=$(mktemp -d "$root/.download.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
cd "$stage"
download() { curl --proto '=https' --proto-redir '=https' -fsSL --max-time 150 --retry 2 "$1" -o "$2"; }
if [[ ! -e "$node" ]]; then
 url="https://nodejs.org/dist/v$version"
 download "$url/SHASUMS256.txt" SHASUMS256.txt
 download "$url/SHASUMS256.txt.sig" SHASUMS256.txt.sig
 download https://raw.githubusercontent.com/nodejs/release-keys/HEAD/gpg/pubring.kbx keys.kbx
 gpgv --keyring "$stage/keys.kbx" SHASUMS256.txt.sig SHASUMS256.txt
 download "$url/$dist.tar.xz" "$dist.tar.xz"
 awk -v f="$dist.tar.xz" '$2 == f {print $0}' SHASUMS256.txt | sha256sum -c -
 tar -xJf "$dist.tar.xz" --no-same-owner
 [[ $("$stage/$dist/bin/node" -v) == "v$version" ]]
 mv -T "$stage/$dist" "$node"
fi
for cmd in node npm npx; do ln -sfnT "$node/bin/$cmd" "$bin/$cmd"; done
if [[ ! -x "$pm/node_modules/.bin/pnpm" ]]; then
 npm install --no-audit --no-fund --ignore-scripts --prefix "$stage/pm" --registry=https://registry.npmjs.org "pnpm@$pn"
 mv -T "$stage/pm" "$pm"
fi
for cmd in pnpm pnpx; do ln -sfnT "$pm/node_modules/.bin/$cmd" "$bin/$cmd"; done
hash -r
[[ $(node -v) == "v$version" && $(pnpm -v) == "$pn" ]]
# Prepend before Ubuntu's non-interactive shell guard. Preserve the original.
python3 - <<'PY'
import os,pathlib,shutil,tempfile
p=pathlib.Path.home()/'.bashrc'
assert not p.is_symlink()
old=p.read_bytes() if p.exists() else b''
block=b'''# Claude development tools (user only)
case ":${PATH:-}:" in
  *":$HOME/.local/bin:"*) ;;
  *) export PATH="$HOME/.local/bin:${PATH:-/usr/bin:/bin}" ;;
esac
'''
if block not in old:
 backup=p.with_name(".bashrc.before-claude-tools")
 if p.exists():
  if backup.exists() or backup.is_symlink(): raise SystemExit("Existing backup found. Review .bashrc before retrying.")
  shutil.copy2(p,backup)
 with tempfile.NamedTemporaryFile(dir=p.parent,delete=False) as f:
  f.write(block+old)
 if p.exists(): shutil.copymode(p,f.name)
 os.replace(f.name,p)
PY
echo "Installed Node $(node -v), npm $(npm -v), npx $(npx -v), pnpm $(pnpm -v) under ~/.local"
