# zdev-static-tools

Static Linux builds (musl, amd64 and arm64) of tools that have no usable
static release upstream, built from signature-checked sources and released
automatically when upstream moves. They exist for zdev's agent sandboxes,
which add them to service images that lack them, but they run on any Linux.

| Tool | Release assets | Built with |
|---|---|---|
| bash | `bash-linux-<arch>` | bash + all official patches |
| git | `git-linux-<arch>.tar.gz` (a tree: `bin/git`, `libexec/git-core`, `share`) | curl, GnuTLS, libtasn1, nettle, GMP, zlib |
| curl | `curl-linux-<arch>` | GnuTLS, libtasn1, nettle, GMP, zlib |

git runs from wherever the tree is unpacked (`RUNTIME_PREFIX`) and is client
only: no servers, no perl or python commands. curl and git read CA
certificates from `/etc/ssl/certs/ca-certificates.crt` by default; point them
elsewhere with `CURL_CA_BUNDLE` and `http.sslCAInfo`.

## Releases

Tags are `<tool>-<version>-<n>`: `n` counts builds of the same version (a
dependency, the build image or the build script changed). Every release has:

- the binaries for amd64 and arm64
- `checksums.txt` (SHA-256)
- `<tag>-sources.tar.gz`: every upstream file the binaries were built from,
  with its signature, and this repository's scripts at the building commit
- a build provenance attestation:
  `gh attestation verify <file> --repo 0ploy/zdev-static-tools`

## How a release comes about

1. **Hourly**, `scripts/upstream.py check` reads each upstream's own download
   listing (ftp.gnu.org, kernel.org, curl.se, gnupg.org, zlib.net) and
   proposes the newest release that is at least **3 days** old as a pull
   request changing `pins.env`. The cooldown keeps us from building a
   release in the hours when a compromised one is usually noticed.
2. **CI** downloads the sources, checks each signature against the key
   pinned in `keys/` (a source that doesn't verify fails the build), builds
   both architectures natively in the digest-pinned Alpine image and
   smoke-tests the results in a glibc and a musl image.
3. A patch or minor update **merges itself** when CI passes: `pins.env` has
   no code owner. A new major version or series waits for a review, as does
   every change to scripts, keys or workflows (`.github/CODEOWNERS`).
4. The merge **releases** each tool whose inputs changed
   (`.github/workflows/release.yml`); only that workflow can create tags.

An urgent security release can skip the cooldown: run the *Upstream*
workflow by hand with `skip_cooldown`.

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
must be the one in the build image (`apk info -v | grep musl`).

## Adding or rotating a signing key

`keys/<name>.asc` holds the key a component's releases must be signed with
(`scripts/upstream.py` says which file each component uses). When upstream
signs with a new key, CI fails until the new key is added here, by a
reviewed change: get it from the project's own published source and say
where it came from in the pull request.

## License

The scripts here are MIT ([LICENSE](LICENSE)); the binaries are under their
upstream licenses ([NOTICE](NOTICE)).
