#!/usr/bin/env bash
# Build libmaca-capture.so with the MACA SDK in MACA_ROOT (default /opt/maca).
# Usage: build_collector.sh OUTPUT_DIRECTORY
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
output=${1:?Usage: build_collector.sh OUTPUT_DIRECTORY}
sdk=${MACA_ROOT:-/opt/maca}
collector="$root/integrations/maca/collector"

mkdir -p "$output"
if [[ -e "$output/libmaca-capture.so" ]]; then
    echo "$output/libmaca-capture.so already exists" >&2
    exit 2
fi

"${CXX:-g++}" -std=c++17 -O2 -fPIC -shared \
    "$collector/src/capture.cpp" \
    -I"$collector/include" \
    -I"$sdk/include" -I"$sdk/include/mcr" -I"$sdk/include/common" -I"$sdk/include/mcpti" \
    -L"$sdk/lib" -Wl,-rpath,"$sdk/lib" -lmcpti -lpthread -ldl \
    -o "$output/libmaca-capture.so"

# Recorded so that a capture can be traced back to the collector build.
sha256sum "$collector/src/capture.cpp" "$output/libmaca-capture.so" > "$output/collector-sha256.txt"
