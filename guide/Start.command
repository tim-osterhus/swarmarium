#!/bin/sh
# Runs setup.py with an installed Python that this kit fits, and passes every argument on. Changes nothing itself.
cd "$(dirname "$0")" || exit 1
native=
[ "$(/usr/sbin/sysctl -n hw.optional.arm64 2>/dev/null)" = 1 ] && native="/usr/bin/arch -arm64"
found=
IFS=:
for folder in $PATH /Library/Frameworks/Python.framework/Versions/*/bin /opt/homebrew/bin /opt/homebrew/opt/python@3.*/bin \
  /usr/local/bin "$HOME/.local/bin" "$HOME"/.pyenv/versions/*/bin; do
  unset IFS
  # Never the kit folder, nor Apple's stub in /usr/bin, which can open an installer.
  case $folder in /usr/bin | [!/]*) continue ;; esac
  for python in "$folder"/python3 "$folder"/python3.[0-9] "$folder"/python3.[0-9][0-9]; do
    [ -x "$python" ] || continue
    $native "$python" -IB setup.py verify >/dev/null 2>&1 && exec $native "$python" -IB setup.py "$@"
    found=$python
  done
done
# None fits, so setup.py says why.
[ "$found" ] && exec $native "$found" -IB setup.py "$@"
echo 'Python was not found. Nothing was installed or changed.'
echo 'Get it from https://www.python.org/downloads/ and run Start again. GUIDE.md lists the versions that fit.'
exit 1
