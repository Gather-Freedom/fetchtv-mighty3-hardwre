#!/bin/sh
# Build hdfrd for the box and stage everything for transfer.
set -eu

GO=${GO-$(command -v go)}
HERE=$(cd "$(dirname "$0")" && pwd)

# Static, no cgo: the box has glibc 2014-era, do not link against it.
CGO_ENABLED=0 GOOS=linux GOARCH=arm GOARM=7 \
    "$GO" build -trimpath -ldflags "-s -w -X main.version=0.6.0-phase6-$(date -u +%Y%m%d)" \
    -o "hdfrd" .
