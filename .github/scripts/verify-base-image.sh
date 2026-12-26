#!/usr/bin/env bash
#
# Verifies that Google signed the distroless base image named in the Dockerfile.
#
# The digest pin says which image is used, not who published it, and Renovate
# merges digest updates without a review. The build policy (Dockerfile.rego)
# checks the other signed images, but buildx does not report the kind of
# signature distroless carries.
#
# Usage: verify-base-image.sh DOCKERFILE
#
# Exit 0 when every distroless image is signed. Anything that cannot be
# determined refuses, a Dockerfile without a distroless image included.

set -euo pipefail

dockerfile="${1:?usage: verify-base-image.sh DOCKERFILE}"

# Every mention outside comments, so that a form this does not understand is
# refused below instead of skipped.
images=$(sed '/^[[:space:]]*#/d' "$dockerfile" | grep -oE '[^[:space:]=,]*distroless[^[:space:],]*' || true)

if [ -z "$images" ]; then
    echo "::error::found no distroless image in ${dockerfile}; nothing was verified"
    exit 1
fi

while IFS= read -r image; do
    if ! grep -qE '^gcr\.io/distroless/[a-z0-9._-]+(:[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}$' <<<"$image"; then
        echo "::error::${image} is not a distroless image on gcr.io pinned by digest"
        exit 1
    fi

    # The identity is the one distroless documents for its releases. The
    # signature details go nowhere; errors stay visible on stderr.
    if ! cosign verify "$image" \
        --certificate-oidc-issuer https://accounts.google.com \
        --certificate-identity keyless@distroless.iam.gserviceaccount.com \
        >/dev/null; then
        echo "::error::could not verify that Google signed ${image}"
        exit 1
    fi

    echo "Google signed ${image}."
done <<<"$images"
