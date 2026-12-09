#!/bin/sh
# Pins each image's Python dependencies, with hashes, from requirements/*.txt into
# requirements/lock/, which the Dockerfiles install with --require-hashes. build.txt
# is installed first: the sdists in the others build with it, offline.
# Pins already in a lock file are kept while the inputs still allow them; pass
# --upgrade (or --upgrade-package NAME) to move to newer releases.
set -eu
cd "$(dirname "$0")/.."

lock() {
    image=$1
    shift
    files=""
    for part in "$@"; do
        files="$files requirements/requirements-$part.txt"
    done
    # shellcheck disable=SC2086
    uv pip compile --universal --python-version 3.12 --generate-hashes --no-header --quiet \
        $BINARIES $UV_ARGS $files -o "requirements/lock/$image.txt"
}

# Wheels only, so installing runs no package's build code; the exceptions build from
# source with build.txt and must be listed in the Dockerfiles' pip install too.
BINARIES="--only-binary :all: --no-binary ebooklib"
UV_ARGS="$*"
lock build build
lock api common parsers api
lock workers common parsers workers
lock agents common parsers api workers
lock ingesters common parsers ingesters
lock migrations common parsers
# CI installs agents.txt (a superset of the api and workers images) and then this,
# so it tests the versions those images ship. ingesters.txt pins an older websockets
# and so can't share that environment.
UV_ARGS="$UV_ARGS -c requirements/lock/agents.txt"
lock dev dev
