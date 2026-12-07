#!/usr/bin/env bash
set -Eeuo pipefail
ROOTFS=/opt/noble
mkdir -p "$ROOTFS/out/logs"
cp /etc/resolv.conf "$ROOTFS/etc/resolv.conf"
# 日志在外层容器记录；不将代理环境、凭据或 shell 跟踪写入文件。
set +e
chroot "$ROOTFS" /bin/bash /opt/bbrv3/scripts/build-kernel.sh 2>&1 \
    | tee "$ROOTFS/out/logs/build.log"
statuses=("${PIPESTATUS[@]}")
result=${statuses[0]}
if ((statuses[1] != 0 && result == 0)); then result=1; fi
set -e
if ((result != 0)); then printf 'failed\n' > "$ROOTFS/out/STATUS"; fi
exit "$result"
