# syntax=docker/dockerfile:1.29.0@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
# check=experimental=all;error=true

# Cross-compiling on the build platform rather than emulating the target: Go
# needs no toolchain in the target architecture, so emulation would only be
# slower.

# build compiles the static binary.
FROM --platform=$BUILDPLATFORM docker.io/library/golang:1.27.5-alpine3.24@sha256:73ccbb50bd7aee45389a12248d61e76f144a841429551fd6208201b535b09868 AS build

ARG TARGETOS
ARG TARGETARCH

WORKDIR /src

# Nothing is copied into the build stage. The sources are bind-mounted for the
# duration of the command, so no layer holds them and the build context cannot
# end up in an image; the module and build caches are mounts too, so a rebuild
# reuses them without baking them in.
#
# CGO off and a static link, because the runtime image has no libc. -trimpath
# and an empty build id keep the binary reproducible.
RUN --mount=type=bind,target=/src \
    --mount=type=cache,id=go-mod,target=/go/pkg/mod \
    --mount=type=cache,id=go-build,target=/root/.cache/go-build \
    CGO_ENABLED=0 GOOS="$TARGETOS" GOARCH="$TARGETARCH" \
    go build -trimpath -buildvcs=false -ldflags='-s -w -buildid=' -o /out/titelheld ./cmd/titelheld


# runtime holds the binary and nothing else.
FROM gcr.io/distroless/static-debian13:nonroot@sha256:8ce6dd87e9823c5b48dcfb2c8604714ccb351ce59607327bcc4957448da279b5 AS runtime

# --link keeps this layer independent of the stages above it, so bumping the
# base image does not invalidate it.
COPY --link --from=build /out/titelheld /titelheld

EXPOSE 8080

USER nonroot:nonroot

ENTRYPOINT ["/titelheld"]
