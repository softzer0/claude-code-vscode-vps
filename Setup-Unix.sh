#!/bin/sh
# Linux and macOS workers. Use --skip-claudewake to skip the local reset watcher.
set -eu
umask 077
root=$(CDPATH= cd -P "$(dirname "$0")" && pwd)
case "$(uname -s)" in
  Linux|Darwin) ;;
  *) echo "Use Setup-Windows.ps1 on Windows." >&2; exit 1 ;;
esac
command -v python3 >/dev/null || { echo 'Install Python 3.11 or later.' >&2; exit 1; }
python3 -I -B -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else "Install Python 3.11 or later.")'
exec python3 -I -B "$root/Linux-Worker/install.py" "$@"
