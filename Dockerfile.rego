# Build policy for Dockerfile, loaded automatically by buildx (>= 0.31) for
# every build of it, local and CI alike. Deny by default: the build context is
# allowed, and images only from the repositories below and only when pinned by
# digest. Nothing else (ADD of URLs or git repositories) is allowed.
#
# Dockerfile_test.rego tests it; run `docker buildx policy test .`.
package docker

default allow := false

# Base images, the `# syntax=` frontend, and the SBOM generator that
# release-image.yaml passes to buildx.
allowed_repos := {
	"docker.io/docker/buildkit-syft-scanner",
	"docker.io/docker/dockerfile",
	"docker.io/library/golang",
	"gcr.io/distroless/static-debian13",
}

allow if input.local

allow if {
	input.image.fullRepo in allowed_repos
	input.image.isCanonical
}

deny_msg contains msg if {
	not allow
	input.image
	not input.image.fullRepo in allowed_repos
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
	not input.image
	not input.local
	msg := "only the build context and allowlisted images are allowed (no ADD of URLs or git repositories)"
}

decision := {"allow": allow, "deny_msg": deny_msg}
