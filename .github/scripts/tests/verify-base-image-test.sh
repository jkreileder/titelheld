#!/usr/bin/env bash
#
# Runs the base image check against a stubbed cosign.
#
# The stub knows one signed image and one signer. It shows that the script asks
# for the right image and signer and refuses everything else, not that cosign
# itself verifies signatures.

set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
script="${here}/../verify-base-image.sh"

work=$(mktemp -d "${TMPDIR:-/tmp}/verify-base-image.XXXXXX")
trap 'rm -rf "$work"' EXIT

signed="gcr.io/distroless/static-debian13:nonroot@sha256:$(printf 'a%.0s' {1..64})"
unsigned="gcr.io/distroless/static-debian13:nonroot@sha256:$(printf 'b%.0s' {1..64})"

mkdir "$work/bin"
cat >"$work/bin/cosign" <<EOF
#!/usr/bin/env bash
[ "\$*" = "verify ${signed} --certificate-oidc-issuer https://accounts.google.com --certificate-identity keyless@distroless.iam.gserviceaccount.com" ] && exit 0
echo "Error: no signatures found" >&2
exit 10
EOF
chmod +x "$work/bin/cosign"

failures=0

# check <name> <want-exit> <expected substring> <Dockerfile line>...
check() {
    local name="$1" want="$2" expected="$3" output status=0
    shift 3
    printf '%s\n' "$@" >"$work/Dockerfile"
    output=$(PATH="$work/bin:$PATH" bash "$script" "$work/Dockerfile" 2>&1) || status=$?

    if [ "$status" != "$want" ]; then
        printf 'FAIL %s: exit %d, want %d\n%s\n' "$name" "$status" "$want" "$output"
        failures=$((failures + 1))
        return
    fi

    case "$output" in
        *"$expected"*) printf 'ok   %s\n' "$name" ;;
        *)
            printf 'FAIL %s: output does not mention "%s"\n%s\n' "$name" "$expected" "$output"
            failures=$((failures + 1))
            ;;
    esac
}

check "a signed image" 0 "Google signed ${signed}" "FROM golang AS build" "FROM ${signed} AS runtime"
check "an unsigned image" 1 "could not verify that Google signed ${unsigned}" "FROM ${unsigned}"
check "cosign's own message is shown" 1 "no signatures found" "FROM ${unsigned}"
check "an unsigned image after a signed one" 1 "could not verify" "FROM ${signed} AS a" "FROM ${unsigned}"
check "an unsigned image that is only copied from" 1 "could not verify" "FROM ${signed}" "COPY --from=${unsigned} /a /a"
check "no digest" 1 "is not a distroless image on gcr.io pinned by digest" "FROM gcr.io/distroless/static-debian13:nonroot"
check "another registry" 1 "is not a distroless image on gcr.io" "FROM example.com/${signed}"
check "only a comment names the image" 1 "found no distroless image" "# FROM ${signed}" "FROM scratch"
check "an empty Dockerfile" 1 "found no distroless image" ""

if [ "$failures" -gt 0 ]; then
    printf '\n%d checks failed\n' "$failures"
    exit 1
fi

printf '\nall checks passed\n'
