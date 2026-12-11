# The voice bridge is pure Go (CGO off), so the build stage cross-compiles on
# the build host instead of running the compiler under emulation. The module
# and build image track the repository's Go 1.26 baseline.
FROM --platform=$BUILDPLATFORM golang:1.26-alpine AS build
ARG TARGETOS
ARG TARGETARCH
WORKDIR /src
COPY go.mod ./
COPY . .
RUN CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH \
    go build -trimpath -ldflags="-s -w" -o /out/voice ./cmd/voice

FROM alpine:3.22
# pacat/parec/pactl stream raw PCM and manage the configured Pulse sink.
# There is no model weight or credential in this image.
RUN apk add --no-cache ca-certificates tzdata pulseaudio-utils \
    && mkdir -p /data && chmod 1777 /data
COPY --from=build /out/voice /usr/local/bin/voice
# Compose runs this as the host UID that owns the Pulse socket. The state
# volume is seeded from this world-writable directory so the active-run marker
# stays writable without a root stage.
USER 1000:1000
WORKDIR /app
EXPOSE 8788 8789
ENTRYPOINT ["/usr/local/bin/voice"]
