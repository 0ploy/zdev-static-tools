# zdev-static-tools

Static Linux builds (musl, amd64 and arm64) of tools that have no usable
static release upstream, built from signature-checked upstream sources, and
a small musl runtime.
They exist for zdev's agent sandboxes, but run on any Linux.

| Tool | Release assets |
|---|---|
| bash | `bash-linux-<arch>` |
| git | `git-linux-<arch>.tar.gz`: a tree (`bin/git`, `libexec/git-core`, `share`) that runs from wherever it is unpacked; client only |
| curl | `curl-linux-<arch>` |
| pi | `pi-linux-<arch>.tar.gz`: [pi](https://github.com/earendil-works/pi) compiled with Bun for musl; it needs musl's loader at `/lib/ld-musl-<arch>.so.1` and libstdc++ and libgcc_s (musl-runtime has all three), and then runs on glibc systems too |
| musl-runtime | `musl-runtime-linux-<arch>.tar.gz`: musl's loader, libstdc++ and libgcc_s, copied from the Alpine build image as Alpine ships them (not built here), for musl programs on systems without them |

git and curl use GnuTLS and read CA certificates from
`/etc/ssl/certs/ca-certificates.crt`; point them elsewhere with
`http.sslCAInfo` and `CURL_CA_BUNDLE`.

## Releases

Tags are `<tool>-<version>-<n>`, where `n` counts builds of the same
version. Every release has the binaries, `checksums.txt`, and
`<tag>-sources.tar.gz` with every upstream source file the binaries were
built from (with its signature) and this repository's scripts at the
building commit.

Verify a download:

```sh
sha256sum -c checksums.txt --ignore-missing
gh attestation verify bash-linux-amd64 --repo 0ploy/zdev-static-tools
```

The attestation shows which workflow run built the file. Releases are only
made by `.github/workflows/release.yml` on `main`.

## Build locally

Needs Docker, Python 3 and gpg.

```sh
python3 scripts/upstream.py fetch git src --musl 1.2.6   # sources, signatures checked
image=$(sed -n 's/^ALPINE_IMAGE=//p' pins.env)
docker run --rm -v "$PWD/src:/src:ro" -v "$PWD/out:/out" -v "$PWD/scripts:/scripts:ro" \
  "$image" sh /scripts/build-net.sh /src /out
scripts/test.sh git out/git && scripts/test.sh curl out/curl
```

`bash` works the same way (`fetch bash`, `build-bash.sh`). The musl version
must be the build image's (`apk info -v | grep musl`).

## License

The scripts here are MIT ([LICENSE](LICENSE)); the binaries are under their
upstream licenses ([NOTICE](NOTICE)).
