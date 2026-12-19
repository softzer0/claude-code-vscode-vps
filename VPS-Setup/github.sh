#!/usr/bin/env bash
set -euo pipefail
umask 077
[[ $(id -u) != 0 ]] || exit 1
export PATH="$HOME/.local/bin:$PATH"
if command -v gh >/dev/null; then gh --version; exit 0; fi
version=2.108.0
case "$(uname -sm)" in
 'Linux x86_64') arch=amd64; sha=09e70fd99387e52be0194131aafbac111d3404970ccc0a936f77654bba5f691e ;;
 'Linux aarch64') arch=arm64; sha=46bb1b078dc84ce817b6a14dc1eeb3e1d7c7e6c16f61a84b73ed8a2f4466df02 ;;
 *) echo "Unsupported Linux architecture"; exit 1 ;;
esac
name="gh_$version"_linux_"$arch"
mkdir -p "$HOME/.local/bin"
[[ ! -e "$HOME/.local/bin/gh" && ! -L "$HOME/.local/bin/gh" ]] || exit 1
temp=$(mktemp -d)
trap 'rm -f -- "$temp/gh.tgz" "$temp/gh"; rmdir -- "$temp"' EXIT
cd "$temp"
curl -fsSL --proto '=https' --proto-redir '=https' "https://github.com/cli/cli/releases/download/v$version/$name.tar.gz" -o gh.tgz
printf '%s  gh.tgz\n' "$sha" | sha256sum -c -
tar -xOzf gh.tgz "$name/bin/gh" > gh
install -m 700 gh "$HOME/.local/bin/gh"
gh --version
echo 'Run the separate GitHubLogin step to authenticate this account.'
