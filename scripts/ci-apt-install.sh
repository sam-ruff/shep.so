#!/usr/bin/env bash
# Installs Debian packages on a shared self-hosted runner.
# DPkg::Lock::Timeout covers the dpkg locks but not the package-list lock, which
# unattended-upgrades and other jobs also hold, so `update` waits for it here.
set -euo pipefail

if [ "$#" -eq 0 ]; then
  echo "usage: $0 PACKAGE..." >&2
  exit 2
fi

deadline=$((SECONDS + 300))
until sudo apt-get -o DPkg::Lock::Timeout=300 update -q; do
  if [ "$SECONDS" -ge "$deadline" ]; then
    echo "apt-get update did not succeed within 5 minutes" >&2
    exit 1
  fi
  echo "apt-get update failed, most likely while another process holds the package lists; retrying" >&2
  sleep 10
done

sudo apt-get -o DPkg::Lock::Timeout=300 install -y -q --no-install-recommends "$@"
