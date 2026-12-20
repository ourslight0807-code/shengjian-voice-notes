#!/bin/sh --
set -eu
unset CDPATH
script=$(realpath -e -- "$0")
cd -- "${script%/*}/"
exec /usr/bin/python3 -I -B ./desktop/launch.py
