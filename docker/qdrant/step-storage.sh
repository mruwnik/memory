#!/usr/bin/env bash
# Qdrant opens storage only from its previous minor version, so storage last
# opened by 1.14 or older is opened once by 1.15 before the newer Qdrant starts.
# Storage carries no version of its own: the marker says it is past 1.15, and
# storage without collections gets it before Qdrant first writes there. A full
# snapshot (--storage-snapshot) written by 1.15 or older is restored by 1.15.
set -euo pipefail

marker=storage/.memory-past-qdrant-1.15
copied=storage/.memory-pre-1.15-copied
# Off the service port, so nothing waiting for this container's Qdrant takes
# 1.15 for it and stops the container while 1.16 migrates.
step_port=${QDRANT_STEP_PORT:-6399}

# tools/ops/rollback.sh was interrupted putting back the copy below: the
# storage is partial, and the copy is the only good one.
if [[ -e storage/.memory-putback-incomplete ]]; then
    echo "Putting back Qdrant's storage from before 1.15 did not finish; re-run tools/ops/rollback.sh" >&2
    exit 1
fi

ready() (
    { exec 3<>"/dev/tcp/localhost/$step_port"; } 2>/dev/null || exit 1
    printf 'GET /readyz HTTP/1.0\r\n\r\n' >&3
    grep -q ready <&3
)

# Qdrant before 1.15 misreads storage that 1.16 has opened, without an error,
# so tools/ops/rollback.sh puts this copy back when it goes back to a release
# that runs one. Skipped when it would leave less than 5 GiB free.
copy_storage() {
    local copy=snapshots/pre-1.15-storage need_kb free_kb
    mkdir -p snapshots
    rm -rf "$copy" "$copy.partial"
    need_kb=$(du -sk storage | cut -f1)
    free_kb=$(df -Pk snapshots | awk 'NR == 2 {print $4}')
    if ((free_kb - need_kb < 5 * 1024 * 1024)); then
        echo "No room to keep a copy of the storage from before Qdrant 1.15: rolling back past this upgrade will be refused" >&2
        return
    fi
    if ! cp -a storage "$copy.partial"; then
        rm -rf "$copy.partial"
        echo "Could not keep a copy of the storage from before Qdrant 1.15: rolling back past this upgrade will be refused" >&2
        return
    fi
    mv "$copy.partial" "$copy"
}

# Runs Qdrant 1.15 with the given arguments until it is ready, then stops it.
step() {
    echo "Opening the storage with Qdrant 1.15 first"
    # Loopback only: nothing else may reach it, or the API it still has.
    QDRANT__SERVICE__HOST=127.0.0.1 QDRANT__SERVICE__HTTP_PORT=$step_port ./qdrant-1.15 "$@" &
    pid=$!
    # docker stop must not kill it mid-load.
    trap 'kill -TERM "$pid"' TERM INT
    until ready; do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo "Qdrant 1.15 stopped before it was ready; the storage was not upgraded" >&2
            exit 1
        fi
        sleep 1
    done
    kill -TERM "$pid"
    wait "$pid"
    trap - TERM INT
}

# 1.16 keeps the payload indexes of appendable segments in Gridstore, a
# tracker.dat per field index, where 1.15 and older keep them in RocksDB. Every
# shard has an appendable segment, so a snapshot of a collection with payload
# indexes shows which wrote it.
written_before_1_16() {
    local collections=() segments=() name listing
    while IFS= read -r name; do collections+=("$name"); done < <(tar -tf "$1" | grep '\.snapshot$')
    ((${#collections[@]})) || return 0
    while IFS= read -r name; do segments+=("$name"); done < <(
        tar -xOf "$1" "${collections[@]}" | tar -t --ignore-zeros -f - | grep '^[0-9]*/segments/.*\.tar$')
    ((${#segments[@]})) || return 0
    listing=$(tar -xOf "$1" "${collections[@]}" | tar -xO --ignore-zeros -f - "${segments[@]}" | tar -t --ignore-zeros -f -)
    ! grep -Eq '^snapshot/files/payload_index/[^/]+/tracker\.dat$' <<<"$listing"
}

snapshot=""
plain=()
args=("$@")
for ((i = 0; i < $#; i++)); do
    case ${args[i]} in
        --storage-snapshot) snapshot=${args[i + 1]}; ((i += 1)) ;;
        --storage-snapshot=*) snapshot=${args[i]#*=} ;;
        --force-snapshot) ;;
        *) plain+=("${args[i]}") ;;
    esac
done

if [[ -n $snapshot ]] && written_before_1_16 "$snapshot"; then
    step "${@:2}"
    mkdir -p storage
    touch "$marker"
    exec "${plain[@]}"
fi
if [[ ! -e $marker ]]; then
    if compgen -G "storage/collections/*" > /dev/null; then
        # Once a step has started, the storage is no longer from before 1.15.
        if [[ ! -e $copied ]]; then
            copy_storage
            touch "$copied"
        fi
        step
    fi
    mkdir -p storage
    touch "$marker"
    rm -f "$copied"
fi
exec "$@"
