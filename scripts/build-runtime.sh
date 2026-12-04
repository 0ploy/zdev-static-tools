#!/bin/sh
# Collects the musl runtime as the Alpine build image ships it, nothing
# compiled: the loader (which is also musl's libc), libstdc++ and libgcc_s.
#   build-runtime.sh <sources> <out>
# Writes <out>/runtime/ (lib/ and PACKAGES, the Alpine package versions) and
# <out>/test-hello, a C++ program scripts/test.sh runs with it (not released).
set -eu
out=$2

apk add -q --no-cache libstdc++ libgcc g++ >/dev/null
arch=$(uname -m)
r="$out/runtime"
mkdir -p "$r/lib"
cp "/lib/ld-musl-$arch.so.1" "$r/lib/"
# libstdc++ and libgcc_s name musl's libc by this name
ln -s "ld-musl-$arch.so.1" "$r/lib/libc.musl-$arch.so.1"
cp -L /usr/lib/libstdc++.so.6 /usr/lib/libgcc_s.so.1 "$r/lib/"
apk info -v 2>/dev/null | grep -E '^(musl|libstdc\+\+|libgcc)-[0-9]' | sort >"$r/PACKAGES"
cat "$r/PACKAGES"

printf '#include <iostream>\n#include <stdexcept>\nint main() { try { throw std::runtime_error("ok"); } catch (const std::exception &e) { std::cout << "libstdc++ " << e.what() << std::endl; } }\n' >/tmp/hello.cpp
g++ -O2 -o "$out/test-hello" /tmp/hello.cpp
