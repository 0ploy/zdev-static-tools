#!/bin/sh
# Builds static git and curl (musl) in the Alpine build image, on GnuTLS:
# git is GPL-2.0-only, so its TLS library must be GPL-2.0 compatible (not
# OpenSSL), and GnuTLS is the maintained one that is (README.md).
#   build-net.sh <sources> <out>
# <sources> holds the tarballs scripts/upstream.py fetched and checked.
# Writes <out>/curl and <out>/git/ (bin/git, libexec/git-core, share), a
# tree that runs from any directory (RUNTIME_PREFIX).
set -eu
src=$1 out=$2

apk add -q --no-cache build-base perl m4 xz pkgconf linux-headers binutils >/dev/null

dep=/opt/dep
export PKG_CONFIG_PATH=$dep/lib/pkgconfig CPPFLAGS="-I$dep/include" LDFLAGS="-L$dep/lib"
jobs=$(nproc)
work=$(mktemp -d)
cd "$work"
for t in "$src"/*.tar.gz "$src"/*.tar.xz; do
  case "$t" in */musl-*) continue ;; esac
  tar xf "$t"
done
step() { echo ">>> $*"; }
quiet() { "$@" >build.log 2>&1 || { tail -50 build.log; exit 1; }; }

step zlib
cd "$work"/zlib-*/
quiet ./configure --static --prefix=$dep
quiet make -j"$jobs" install

step gmp
cd "$work"/gmp-*/
# gmp 6.3's configure tests are pre-C23 C, which GCC 15 rejects by default
quiet ./configure --prefix=$dep --libdir=$dep/lib --disable-shared --enable-static CFLAGS="-O2 -std=gnu17"
quiet make -j"$jobs" install

step nettle
cd "$work"/nettle-*/
quiet ./configure --prefix=$dep --libdir=$dep/lib --disable-shared --enable-static --disable-documentation --disable-openssl
quiet make -j"$jobs" install

step libtasn1
cd "$work"/libtasn1-*/
quiet ./configure --prefix=$dep --libdir=$dep/lib --disable-shared --enable-static --disable-doc
quiet make -j"$jobs" install

step gnutls
cd "$work"/gnutls-*/
quiet ./configure --prefix=$dep --libdir=$dep/lib --disable-shared --enable-static --with-included-unistring \
  --without-p11-kit --without-tpm --without-tpm2 --without-idn --without-brotli --without-zstd --without-zlib \
  --disable-doc --disable-tools --disable-tests --disable-cxx --disable-nls \
  --with-default-trust-store-file=/etc/ssl/certs/ca-certificates.crt
quiet make -j"$jobs" install

step curl
cd "$work"/curl-*/
# The CA bundle path is only a default: zdev points curl and git at its own
# bundle explicitly (CURL_CA_BUNDLE, http.sslCAInfo). memset_explicit:
# configure's link test finds gnulib's copy inside the static GnuTLS, but no
# header declares it (musl has none), so curl must not use it.
quiet env PKG_CONFIG="pkgconf --static" LIBS="$(pkgconf --static --libs gnutls)" ac_cv_func_memset_explicit=no ./configure \
  --prefix=$dep --disable-shared --enable-static --with-gnutls=$dep --with-zlib=$dep \
  --without-libpsl --without-brotli --without-zstd --without-nghttp2 --without-libidn2 \
  --disable-ldap --disable-ldaps --disable-rtsp --disable-dict --disable-telnet --disable-tftp --disable-pop3 \
  --disable-imap --disable-smtp --disable-gopher --disable-mqtt --disable-smb --disable-manual --disable-docs \
  --with-ca-bundle=/etc/ssl/certs/ca-certificates.crt
quiet make -j"$jobs" -C lib install
quiet make -C include install
# libtool links a program statically only with -all-static
quiet make -j"$jobs" -C src curl_LDFLAGS=-all-static
quiet make -C src install
quiet make install-binSCRIPTS install-pkgconfigDATA
strip -o "$out/curl" src/curl

step git
cd "$work"/git-*/
quiet make -j"$jobs" prefix=/ gitexecdir=libexec/git-core RUNTIME_PREFIX=YesPlease \
  CURL_CONFIG=$dep/bin/curl-config CURL_LDFLAGS="$($dep/bin/curl-config --static-libs)" \
  NO_OPENSSL=YesPlease NO_EXPAT=YesPlease NO_GETTEXT=YesPlease NO_PERL=YesPlease NO_PYTHON=YesPlease \
  NO_TCLTK=YesPlease NO_RUST=YesPlease NO_INSTALL_HARDLINKS=YesPlease NO_REGEX=NeedsStartEnd \
  CFLAGS=-O2 LDFLAGS="-static -L$dep/lib" DESTDIR="$work/git-install" install

step "git tree"
g="$work/git-install"
# Client only: no servers, no scalar, nothing needing perl or python, no
# dumb-HTTP fetching (git-http-fetch: servers without the smart protocol).
rm -f "$g"/bin/scalar "$g"/bin/git-cvsserver "$g"/bin/git-shell "$g"/bin/git-receive-pack \
  "$g"/bin/git-upload-archive "$g"/bin/git-upload-pack
for f in scalar git-daemon git-http-backend git-http-fetch git-shell git-cvsserver git-imap-send git-p4 \
  git-archimport git-cvsexportcommit git-cvsimport git-svn git-send-email git-instaweb; do
  rm -f "$g/libexec/git-core/$f"
done
rm -rf "$g/share/gitweb" "$g/share/perl5" "$g/share/git-gui" "$g/share/gitk"
# libexec's copy of git is the same binary: a link to bin/git
ln -sf ../../bin/git "$g/libexec/git-core/git"
for f in "$g"/bin/* "$g"/libexec/git-core/*; do
  [ -L "$f" ] || [ ! -f "$f" ] && continue
  head -c 4 "$f" | grep -q ELF || continue
  strip "$f"
  if readelf -l "$f" | grep -q INTERP; then
    echo "$f is not static" >&2
    exit 1
  fi
done
mkdir -p "$out/git"
cp -a "$g"/. "$out/git/"
"$out/git/bin/git" --version
"$out/curl" --version | head -1
