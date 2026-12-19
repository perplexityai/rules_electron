#!/usr/bin/env bash
#
# release_prep.sh — produce the source archive and BCR-ready release notes for
# a `vX.Y.Z` tag.
#
# Usage: release_prep.sh <tag>           (e.g. v0.1.0)
#        TAG is also picked up from $GITHUB_REF_NAME when no arg is given.
#
# Stdout: release notes (markdown) ready to feed to softprops/action-gh-release.
# Side effect: writes ${MODULE}-${TAG}.tar.gz into the working directory.

set -o errexit -o nounset -o pipefail

TAG="${1:-${GITHUB_REF_NAME:-}}"
if [[ ! "${TAG}" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "release_prep.sh: expected a stable vX.Y.Z tag" >&2
    exit 1
fi

# source.template.json uses {VERSION} (no leading "v") for strip_prefix and
# {TAG} (with "v") in the URL — mirror both. The tarball *file* is named with
# {TAG}; the directory *inside* uses {VERSION}.
VERSION="${TAG#v}"
MODULE=rules_electron
PREFIX="${MODULE}-${VERSION}"
ARCHIVE="${MODULE}-${TAG}.tar.gz"

git archive --format=tar --prefix="${PREFIX}/" "refs/tags/${TAG}" | gzip -n -9 > "${ARCHIVE}"

# Subresource Integrity (SRI): "sha256-<base64(sha256(archive))>". This is what
# bazel_dep's source.json wants, and what publish-to-bcr will fill in for us —
# we compute it here too so the release notes stay self-contained.
SHA256_B64=$(openssl dgst -sha256 -binary "${ARCHIVE}" | openssl base64 -A)
INTEGRITY="sha256-${SHA256_B64}"

cat <<EOF
## Using Bzlmod with Bazel 9.2+

Add to your \`MODULE.bazel\`:

\`\`\`starlark
bazel_dep(name = "${MODULE}", version = "${VERSION}")
\`\`\`

## Using a non-registry override

\`\`\`starlark
bazel_dep(name = "${MODULE}", version = "${VERSION}")

archive_override(
    module_name = "${MODULE}",
    integrity = "${INTEGRITY}",
    strip_prefix = "${PREFIX}",
    urls = ["https://github.com/${GITHUB_REPOSITORY:-perplexityai/${MODULE}}/releases/download/${TAG}/${ARCHIVE}"],
)
\`\`\`
EOF
