# build.ps1 - Windows equivalent of build.sh.
#
# Produces the same artifact: a static linux/armv7 `hdfrd` 
#

$ErrorActionPreference = "Stop"

$here = Split-Path -Parent $MyInvocation.MyCommand.Path

$ver = "0.6.0-phase6-" + (Get-Date).ToUniversalTime().ToString("yyyyMMdd")

# Static, no cgo: the box has 2014-era glibc, do not link against it.
$env:CGO_ENABLED = "0"
$env:GOOS        = "linux"
$env:GOARCH      = "arm"
$env:GOARM       = "7"

Push-Location $here
try {
    go build -trimpath -ldflags "-s -w -X main.version=$ver" -o "hdfrd" .
    if ($LASTEXITCODE -ne 0) { throw "go build failed" }
}
finally {
    Pop-Location
}
