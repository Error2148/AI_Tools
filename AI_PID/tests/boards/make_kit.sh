#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
case "$PATH" in
    *';'*) export PATH="C:\msys64\ucrt64\bin;$PATH" ;;
    *) export PATH="/c/msys64/ucrt64/bin:$PATH" ;;
esac
work=$(mktemp -d .make.XXXXXX)
trap 'rm -rf -- "$work"' EXIT
flags=(-std=c99 -Wall -Wextra -Werror -O2)
gcc.exe "${flags[@]}" -c simboard/simboard.c -o "$work/simboard.o"
gcc.exe "${flags[@]}" simboard/fake_openocd.c -o "$work/openocd.exe"
for scenario in balance_car laser_turret line_car; do
    project=$scenario/project
    mkdir -p "$project/bsp"
    gcc.exe "${flags[@]}" -Isimboard -I"$project/bsp" -c "$scenario/bsp_src/board.c" -o "$work/board.o"
    rm -f -- "$project/bsp/libboard.a"
    ar.exe rcs "$project/bsp/libboard.a" "$work/simboard.o" "$work/board.o"
    cp simboard/{build,flash,stop}.sh "$project/"
    if [[ $scenario != line_car ]]; then
        mkdir -p "$project/tools"
        cp "$work/openocd.exe" "$project/tools/"
        printf '%s\n' 'build/board.pid' > "$project/board.cfg"
    fi
    chmod +x "$project/"*.sh
    ( source "$project/build.sh" -Werror )
done
