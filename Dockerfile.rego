# Build policy for Dockerfile, loaded automatically by buildx (>= 0.31) for
# every build of it, local and CI alike. Deny by default: the build context is
# allowed, and images only from the repositories below and only when pinned by
# digest; Docker's own images must also be signed. Nothing else (ADD of URLs or
# git repositories) is allowed.
#
# Dockerfile_test.rego tests it; run `docker buildx policy test .`.
package docker

default allow := false

# Repositories whose images carry no signature that a policy can read. The
# workflows verify distroless with cosign instead; golang has none.
unsigned_repos := {
	"docker.io/library/golang",
	"gcr.io/distroless/static-debian13",
}

# Repositories whose images must be signed by Docker's builder, with the source
# repository each must be built from and what its release tags have in front of
# the image's tag: the `# syntax=` frontend, the SBOM generator that
# release-image.yaml passes to buildx, and BuildKit itself, which the workflows
# check before starting it.
signed_repos := {
	"docker.io/docker/buildkit-syft-scanner": {"source": "https://github.com/docker/buildkit-syft-scanner", "tag_prefix": "v"},
	"docker.io/docker/dockerfile": {"source": "https://github.com/moby/buildkit", "tag_prefix": "dockerfile/"},
	"docker.io/moby/buildkit": {"source": "https://github.com/moby/buildkit", "tag_prefix": ""},
}

allowed_repo if input.image.fullRepo in unsigned_repos

allowed_repo if signed_repos[input.image.fullRepo]

# buildx lists only signatures it has verified against Sigstore. The builder
# signs branch builds too, so the release has to be the one the tag names.
signed if {
	expected := signed_repos[input.image.fullRepo]
	some signature in input.image.signatures
	signature.kind == "docker-github-builder"
	signature.signer.issuer == "https://token.actions.githubusercontent.com"
	startswith(signature.signer.buildSignerURI, "https://github.com/docker/github-builder/.github/workflows/")
	signature.signer.runnerEnvironment == "github-hosted"
	signature.signer.sourceRepositoryURI == expected.source
	signature.signer.sourceRepositoryRef == sprintf("refs/tags/%s%s", [expected.tag_prefix, input.image.tag])
}

allow if input.local

allow if {
	input.image.fullRepo in unsigned_repos
	input.image.isCanonical
}

allow if {
	input.image.isCanonical
	signed
}

deny_msg contains msg if {
	not allow
	input.image
	not allowed_repo
	msg := sprintf("image %s is not in the allowed repositories", [input.image.ref])
}

deny_msg contains msg if {
	not allow
	input.image
	not input.image.isCanonical
	msg := sprintf("image %s is not pinned by digest", [input.image.ref])
}

deny_msg contains msg if {
	not allow
	input.image.isCanonical
	expected := signed_repos[input.image.fullRepo]
	msg := sprintf("image %s is not signed by Docker's builder for that release of %s", [input.image.ref, expected.source])
}

deny_msg contains msg if {
	not allow
	not input.image
	not input.local
	msg := "only the build context and allowlisted images are allowed (no ADD of URLs or git repositories)"
}

decision := {"allow": allow, "deny_msg": deny_msg}
