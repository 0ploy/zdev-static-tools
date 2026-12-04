#!/bin/sh
# Releases each tool whose inputs changed since its latest release.
#   release.sh <dist>
# <dist> holds the build workflow's artifacts: <tool>-linux-<arch>[.tar.gz]
# and sources-<group>/ (the checked upstream sources, SOURCES.txt,
# musl-version). Needs GH_TOKEN (contents: write); writes the released files
# to $GITHUB_OUTPUT as "subjects" for the provenance attestation.
set -eu
dist=$(cd "$1" && pwd)
root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"
up() { python3 scripts/upstream.py "$@"; }
commit=$(git rev-parse HEAD)
image=$(sed -n 's/^ALPINE_IMAGE=//p' pins.env)
subjects=""

for tool in bash git curl musl-runtime pi; do
  version=$(up version "$tool")
  inputs=$(up inputs "$tool")
  case $tool in bash) group=bash ;; musl-runtime) group=runtime ;; pi) group=pi ;; *) group=net ;; esac
  src="$dist/sources-$group"

  # The latest release of this version, and whether it was built from the same inputs
  last=$(gh release list -R "$GITHUB_REPOSITORY" --limit 200 --json tagName --jq '.[].tagName' |
    grep -E "^$tool-$(echo "$version" | sed 's/\./\\./g')-[0-9]+$" | sort -t- -k3 -n | tail -1 || true)
  if [ -n "$last" ] && gh release view "$last" -R "$GITHUB_REPOSITORY" --json body --jq .body | grep -q "^inputs: $inputs$"; then
    echo "$tool $version: unchanged since $last"
    continue
  fi
  n=1
  [ -n "$last" ] && n=$(( ${last##*-} + 1 ))
  tag="$tool-$version-$n"
  echo ">>> releasing $tag"

  out=$(mktemp -d)
  case $tool in
    git | musl-runtime) cp "$dist/$tool-linux-amd64.tar.gz" "$dist/$tool-linux-arm64.tar.gz" "$out/" ;;
    pi) cp "$dist"/pi-linux-*-glibc.tar.gz "$dist"/pi-linux-*-musl.tar.gz "$out/" ;;
    *) cp "$dist/$tool-linux-amd64" "$dist/$tool-linux-arm64" "$out/" ;;
  esac

  # Corresponding source: every upstream file the binaries were built from
  # (with its signature), musl (linked in), and this repository's scripts.
  s="$out/$tag-sources"
  mkdir -p "$s/upstream"
  musl=$(cat "$src/musl-version")
  # musl-runtime's sources are all of its group's (GCC, musl, Alpine's patches)
  [ "$tool" = musl-runtime ] && cp "$src"/* "$s/upstream/"
  for c in $(up components "$tool") musl; do
    case $c in
      bash) pat='bash-*.tar.gz* bash[0-9][0-9]-[0-9][0-9][0-9]*' ;;
      bun) pat='SHASUMS256.txt.asc' ;; # its builds are binaries, see NOTICE
      pi) pat='pi-*-source.tar.gz' ;;
      *) pat="$c-*" ;;
    esac
    for p in $pat; do
      for f in "$src"/$p; do
        [ -f "$f" ] && cp "$f" "$s/upstream/"
      done
    done
  done
  (cd "$s/upstream" && ls | while read -r f; do grep -F "  $f  " "$src/SOURCES.txt" || true; done) >"$s/SOURCES.txt"
  mv "$s/SOURCES.txt" "$s/upstream/SOURCES.txt"
  git archive --prefix=zdev-static-tools/ "$commit" | gzip -9 >"$s/zdev-static-tools-$commit.tar.gz"
  tar -C "$out" -czf "$out/$tag-sources.tar.gz" "$tag-sources"
  rm -rf "$s"

  (cd "$out" && sha256sum -- * >checksums.txt)

  {
    echo "Static $tool $version for Linux (amd64, arm64), built from upstream sources checked by signature or pinned hash, by [this commit](https://github.com/$GITHUB_REPOSITORY/commit/$commit)."
    echo
    echo '```'
    up pins "$tool"
    [ "$tool" = musl-runtime ] && sed 's/^/ALPINE_PACKAGE=/' "$src/alpine-packages"
    [ "$tool" = pi ] || echo "MUSL=$musl"
    echo '```'
    echo
    echo "Verify: \`sha256sum -c checksums.txt\` and \`gh attestation verify <file> --repo $GITHUB_REPOSITORY\`."
    echo "Sources and licenses: \`$tag-sources.tar.gz\`, [NOTICE](https://github.com/$GITHUB_REPOSITORY/blob/$commit/NOTICE)."
    echo
    echo "inputs: $inputs"
  } >"$out/notes.md"

  (cd "$out" && gh release create "$tag" -R "$GITHUB_REPOSITORY" --target "$commit" --title "$tool $version ($n)" \
    --notes-file notes.md $(ls | grep -v '^notes.md$'))
  for f in "$out"/*; do
    case $f in */notes.md | */checksums.txt) ;; *) subjects="$subjects$f
" ;; esac
  done
done

if [ -n "${GITHUB_OUTPUT:-}" ]; then
  { echo "subjects<<SUBJECTS"; printf '%s' "$subjects"; echo "SUBJECTS"; } >>"$GITHUB_OUTPUT"
fi
