#!/bin/sh
# Builds pi for glibc and musl in the Node build image, like pi's own release
# workflow (bundled model catalog), from one source archive.
#   build-pi.sh <sources> <out>
# <sources> holds what scripts/upstream.py fetched and checked: pi's source
# archive and Bun's builds for this architecture (bun-glibc/bun runs the
# build; it and bun-musl/bun are the bases of the two binaries, so nothing is
# downloaded unchecked). Writes <out>/pi/glibc and <out>/pi/musl: the binary
# and the files pi expects next to it. No launcher: a musl pi needs
# libstdc++ and libgcc_s (musl-runtime has them), which the user provides.
set -eu
src=$1 out=$2

case $(uname -m) in
  aarch64) barch=arm64 ;;
  x86_64) barch=x64 ;;
  *) echo "unsupported $(uname -m)" >&2; exit 1 ;;
esac
export PATH="$src/bun-glibc:$PATH" HOME=/tmp npm_config_cache=/tmp/npm

w=$(mktemp -d)
cd "$w"
log="$w/build.log"
run() { "$@" >>"$log" 2>&1 || { tail -60 "$log" >&2; exit 1; }; }
tar -xzf "$src"/pi-*-source.tar.gz
cd "$(find . -mindepth 1 -maxdepth 1 -type d | head -1)"
echo ">>> npm ci"
run npm ci --ignore-scripts --no-audit --no-fund
echo ">>> build"
run npm run build:offline
cd packages/coding-agent
for libc in glibc musl; do
  echo ">>> pi ($libc)"
  o="$out/pi/$libc"
  mkdir -p "$o"
  target="bun-linux-$barch"
  [ "$libc" = musl ] && target="$target-musl"
  [ "$barch" = x64 ] && target="$target-baseline"
  run bun build --compile --compile-executable-path="$src/bun-$libc/bun" --target="$target" \
    --no-compile-autoload-bunfig --no-compile-autoload-dotenv --compile-autoload-package-json \
    ./dist/bun/cli.js ./src/utils/image-resize-worker.ts ./src/extensions/codemode/worker.ts \
    --outfile "$o/pi"
  cp package.json README.md CHANGELOG.md ../../node_modules/@silvia-odwyer/photon-node/photon_rs_bg.wasm "$o/"
  mkdir -p "$o/theme" "$o/assets" "$o/native/linux/prebuilds"
  cp dist/modes/interactive/theme/*.json "$o/theme/"
  cp dist/modes/interactive/assets/* "$o/assets/"
  cp -r dist/core/export-html docs examples "$o/"
  cp -R "../tui/native/linux/prebuilds/linux-$barch" "$o/native/linux/prebuilds/"
done
"$out/pi/glibc/pi" --version
chown -R "$(stat -c %u:%g "$out")" "$out/pi"
