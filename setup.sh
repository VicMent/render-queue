#!/usr/bin/env bash
# Installs Blender and the render queue for this user. No sudo. Safe to run again, also after changing these files.
# Another Blender: change the two lines below. Take the checksum from download.blender.org/release/.
set -euo pipefail
version=4.5.18
sha=1109ac2261edee8d1074283ddefc6f150a7590e1d6c73ac00144ce64cc81ffad

here=$(cd "$(dirname "$0")" && pwd)
target=~/blender-$version
if [[ ! -x $target/blender ]]; then
  temp=$(mktemp -d ~/.blender-XXXX)
  trap 'rm -rf "$temp"' EXIT
  curl -fL --no-progress-meter -o "$temp/blender.tar.xz" "https://download.blender.org/release/Blender${version%.*}/blender-$version-linux-x64.tar.xz"
  echo "$sha  $temp/blender.tar.xz" | sha256sum -c
  mkdir "$temp/out"
  tar -xJf "$temp/blender.tar.xz" -C "$temp/out" --strip-components=1
  mv "$temp/out" "$target"
fi
ln -sfn "$target" ~/blender
~/blender/blender --version | head -1

mkdir -p ~/.config/systemd/user
cp "$here/render.service" ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable render.service
# A render in progress goes on from its last frame.
systemctl --user restart render.service
sleep 2
python3 "$here/render.py" list
