#!/bin/sh
# Builds a static bash (musl) in the Alpine build image.
#   build-bash.sh <sources> <out>
# <sources> holds the tarball and patches scripts/upstream.py fetched and
# checked; writes <out>/bash.
set -eu
src=$1 out=$2

apk add -q --no-cache build-base bison patch binutils >/dev/null

work=$(mktemp -d)
cd "$work"
tar xzf "$src"/bash-*.tar.gz
cd bash-*/
for p in $(ls "$src" | grep -E '^bash[0-9]+-[0-9]{3}$' | sort); do
  patch -s -p0 <"$src/$p"
done
./configure -q --enable-static-link --without-bash-malloc --disable-nls >/dev/null
make -s -j"$(nproc)" >/dev/null 2>&1 || make
strip bash
if readelf -l bash | grep -q INTERP; then
  echo "bash is not static" >&2
  exit 1
fi
install -m 755 bash "$out/bash"
"$out/bash" -c 'echo "built bash $BASH_VERSION"'
