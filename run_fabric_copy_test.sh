#!/bin/sh
set -eu

mode=overwrite
case "${1:-}" in
    --append)
        mode=append
        shift
        ;;
    --overwrite)
        shift
        ;;
esac

if [ "$#" -lt 3 ] || [ -z "$1" ]; then
    printf 'Usage: %s [--overwrite | --append] TARGET_FOLDER INPUT_NOTEBOOK OUTPUT_NOTEBOOK [PAPERMILL_OPTIONS...]\n' "$0" >&2
    exit 2
fi

target_folder=$1
shift
if [ "$mode" = append ]; then
    run_timestamp=$(date -u +%Y%m%d%H%M%S)
    target_folder="${target_folder}_${run_timestamp}"
fi
exec python3 -m papermill "$@" -r command copy -r target_folder "$target_folder"
