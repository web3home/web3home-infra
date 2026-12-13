#!/bin/sh
# disk-check.sh - exit 1 (alert via OnFailure) when / or /games fill up or Ceph is not HEALTH_OK.
# The Ceph mon store lives on /, so a full / takes CephFS down with it.
rc=0
for m in /:80 /games:90; do
  p=${m%%:*}; lim=${m##*:}
  use=$(df --output=pcent "$p" | tail -1 | tr -dc 0-9)
  echo "$p ${use}% used (alert at ${lim}%)"
  [ "$use" -lt "$lim" ] || rc=1
done
h=$(timeout 30 /snap/bin/microceph.ceph health 2>&1) || h="ceph health check failed: $h"
echo "ceph: $h"
case "$h" in HEALTH_OK*) ;; *) rc=1 ;; esac
exit $rc
