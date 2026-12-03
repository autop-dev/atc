#!/bin/bash
# CI only: route the runner's Docker Hub pulls through Google's mirror (#109).
# Unauthenticated Docker Hub pulls from shared GitHub runner IPs hit its rate
# limit (`toomanyrequests`); with `registry-mirrors` the daemon asks
# mirror.gcr.io first and falls back to Docker Hub on a miss. Covers
# `docker run`/`pull` and `docker build` with the default (docker) builder
# driver; a docker-container buildx builder would not read the daemon config.
set -euo pipefail

mirror=https://mirror.gcr.io
config=/etc/docker/daemon.json
current='{}'
if sudo test -s "$config"; then current=$(sudo cat "$config"); fi
merged=$(mktemp)
# jq writes a temp file first: a failure leaves the daemon config untouched.
# The input must be exactly one JSON object; whitespace alone would otherwise
# pass jq with no output and empty the daemon config.
jq --slurp --arg mirror "$mirror" '
  if length == 1 and (.[0] | type) == "object" then .[0]
  else error("daemon.json is not exactly one JSON object") end
  | .["registry-mirrors"] = ([$mirror] + ((.["registry-mirrors"] // []) - [$mirror]))' \
  <<<"$current" >"$merged"
sudo cp "$merged" "$config"
rm -f "$merged"
sudo systemctl restart docker
# Fail the job rather than pull from Docker Hub unmirrored.
docker info --format '{{json .RegistryConfig.Mirrors}}' | grep -F mirror.gcr.io

# Run 37991918410: the daemon mirror was active yet the daemon still reached
# Docker Hub (a mirror miss falls back to it) and hit `toomanyrequests`. Pull
# each named image from the mirror explicitly and tag it with its Docker Hub
# name, so later `docker run`/`build` find it locally; only if the mirror
# cannot serve it does the pull go to Docker Hub, with retries.
for image in "$@"; do
  for attempt in 1 2 3; do
    if docker pull "mirror.gcr.io/library/$image" && docker tag "mirror.gcr.io/library/$image" "$image"; then
      break
    fi
    if docker pull "$image"; then break; fi
    if [ "$attempt" = 3 ]; then exit 1; fi
    sleep $((attempt * 10))
  done
done
