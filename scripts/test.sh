#!/bin/sh
# Smoke-tests a built tool the way zdev's agent sandboxes use it: mounted
# read-only into an image that lacks it, run as a non-root user, the CA bundle
# handed in explicitly. In a glibc image (Debian slim, which has no CA
# certificates of its own) and a musl one (the build image).
#   test.sh bash <bash binary> | git <git tree> | curl <curl binary>
#         | musl-runtime <build-runtime.sh out dir> | pi <build-pi.sh out dir>
# Needs docker and network (git clones over HTTPS, curl fetches a page).
set -eu
tool=$1 path=$(cd "$(dirname "$2")" && pwd)/$(basename "$2")
root=$(cd "$(dirname "$0")/.." && pwd)
version=$(python3 "$root/scripts/upstream.py" version "$tool")
alpine=$(sed -n 's/^ALPINE_IMAGE=//p' "$root/pins.env")
debian=$(sed -n 's/^TEST_IMAGE=//p' "$root/pins.env")

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
docker run --rm "$alpine" cat /etc/ssl/certs/ca-certificates.crt >"$work/ca.pem"

case "$tool" in
  bash)
    mount="$path:/opt/t/bash:ro"
    script='
      v=$(/opt/t/bash -c "echo \$BASH_VERSION")
      [ "$v" = "$VERSION(1)-release" ] || { echo "bash reports $v, want $VERSION"; exit 1; }
      /opt/t/bash -c "a=(1 2 3); [[ \${#a[@]} -eq 3 ]] && printf \"%s\n\" ~ >/dev/null"
      printf "#!/opt/t/bash\necho \"\$((6 * 7))\"\n" >/tmp/s && chmod +x /tmp/s && [ "$(/tmp/s)" = 42 ]'
    ;;
  git)
    mount="$path:/opt/zdev/git:ro"
    script='
      export PATH=/opt/zdev/git/bin:$PATH
      v=$(git --version); [ "$v" = "git version $VERSION" ] || { echo "git reports $v, want $VERSION"; exit 1; }
      [ "$(git --exec-path)" = /opt/zdev/git/libexec/git-core ] || { echo "not relocated: $(git --exec-path)"; exit 1; }
      cd /tmp
      git clone -q --depth 5 https://github.com/madler/zlib.git r
      cd r
      git ls-remote https://github.com/madler/zlib.git HEAD | grep -q HEAD
      echo x >>README && git commit -qam "test commit"
      git switch -qc feature && echo y >new.txt && git add new.txt && git commit -qm second
      git rebase -q --onto HEAD~2 HEAD~1
      echo z >>README && git stash -q && git stash pop -q
      git log --oneline -3 >/dev/null && git status --short --branch >/dev/null && git diff HEAD~1 --stat >/dev/null
      git worktree add -q ../wt && git -C ../wt status >/dev/null
      git init -q /tmp/fresh && git -C /tmp/fresh commit -q --allow-empty -m init'
    ;;
  curl)
    mount="$path:/opt/t/curl:ro"
    script='
      /opt/t/curl -V | head -1 | grep -q "^curl $VERSION .*GnuTLS" || { /opt/t/curl -V; echo "want curl $VERSION on GnuTLS"; exit 1; }
      /opt/t/curl -fsS -o /dev/null https://curl.se/
      /opt/t/curl -fsS -o /dev/null --compressed https://github.com/'
    ;;
  musl-runtime)
    # <path> is the build's out dir: runtime/ and the test program. Debian
    # has no musl at all, bare Alpine no libstdc++: the runtime brings both.
    mount="$path:/opt/t:ro"
    script='
      lib=/opt/t/runtime/lib
      ld=$(ls $lib/ld-musl-*.so.1)
      want=$(sed -n "s/^musl-\([0-9.]*\)-r.*/\1/p" /opt/t/runtime/PACKAGES)
      $ld 2>&1 | grep -q "^Version $want$" || { $ld; echo "want musl $want"; exit 1; }
      out=$($ld --library-path $lib /opt/t/test-hello)
      [ "$out" = "libstdc++ ok" ] || { echo "test program printed: $out"; exit 1; }'
    ;;
  pi)
    # <path> is the build's out dir (pi/). pi runs as zdev runs it: musl's
    # loader at its path (on Debian bind-mounted there, as zdev copies it into
    # the sandbox) and Alpine's libstdc++ and libgcc_s (what musl-runtime
    # ships) on LD_LIBRARY_PATH for pi alone. Copies owned by the caller, so
    # the cleanup can remove them on Linux too.
    docker run --rm -v "$work:/w" -e OWNER="$(id -u):$(id -g)" "$alpine" sh -c \
      'apk add -q libstdc++ >/dev/null && mkdir /w/lib && cp -L /usr/lib/libstdc++.so.6 /usr/lib/libgcc_s.so.1 /lib/ld-musl-*.so.1 /w/lib/ && chmod -R a+rX /w/lib && chown -R "$OWNER" /w/lib'
    ld=$(cd "$work/lib" && ls ld-musl-*.so.1)
    mount="$path/pi:/opt/t:ro"
    extra="-v $work/lib:/opt/lib:ro"
    loader="-v $work/lib/$ld:/lib/$ld:ro -v $work/lib/$ld:/lib/libc.musl-${ld#ld-musl-}:ro"
    script='
      export LD_LIBRARY_PATH=/opt/lib
      p=/opt/t/pi
      v=$($p --version 2>&1 | head -1)
      case "$v" in *"$VERSION"*) ;; *) echo "pi reports $v, want $VERSION"; exit 1 ;; esac'
    ;;
  *) echo "unknown tool $tool" >&2; exit 2 ;;
esac

for image in "$debian" "$alpine"; do
  echo ">>> $tool in $image"
  mounts=""
  [ "$image" = "$debian" ] && mounts="${loader:-}"
  docker run --rm --user 1000:1000 -e HOME=/tmp -e VERSION="$version" \
    -e CURL_CA_BUNDLE=/etc/zdev/ca.pem \
    -e GIT_CONFIG_COUNT=3 \
    -e GIT_CONFIG_KEY_0=http.sslCAInfo -e GIT_CONFIG_VALUE_0=/etc/zdev/ca.pem \
    -e GIT_CONFIG_KEY_1=user.name -e GIT_CONFIG_VALUE_1=test \
    -e GIT_CONFIG_KEY_2=user.email -e GIT_CONFIG_VALUE_2=test@example.com \
    -v "$work/ca.pem:/etc/zdev/ca.pem:ro" -v "$mount" ${extra:-} $mounts \
    "$image" sh -euc "$script"
done
echo "$tool $version: ok"
