#!/bin/sh --
set -eu
unset CDPATH
script=$(realpath -e -- "$0")
cd -- "${script%/*}/"
if [ -t 1 ] || [ -z "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ] || ! command -v zenity >/dev/null 2>&1; then
    exec python3 -I -B ./install.py --desktop --skills
fi
if result=$(python3 -I -B ./install.py --desktop --skills 2>&1); then
    zenity --info --no-markup --title="声笺" --width=420 --text="$result" || printf '%s\n' "$result"
else
    zenity --error --no-markup --title="安装未完成" --width=420 --text="$result" || printf '%s\n' "$result" >&2
    exit 1
fi
