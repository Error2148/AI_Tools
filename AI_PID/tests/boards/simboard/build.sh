#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
case "$PATH" in
    *';'*) export PATH="C:\msys64\ucrt64\bin;$PATH" ;;
    *) export PATH="/c/msys64/ucrt64/bin:$PATH" ;;
esac
mkdir -p build
gcc.exe -std=c99 -Wall -Wextra "$@" -O2 -Ibsp src/*.c bsp/libboard.a -lws2_32 -lm \
    -Wl,--image-base,0x400000 -Wl,--disable-dynamicbase -Wl,-Map=build/firmware.map \
    -o build/firmware.exe
