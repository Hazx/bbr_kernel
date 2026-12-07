#!/usr/bin/env bash
set -Eeuo pipefail
export DEBIAN_FRONTEND=noninteractive

source /etc/os-release
[[ $ID == ubuntu && $VERSION_ID == 24.04 ]] || {
    echo '基底需提供 Ubuntu 24.04 Noble 用户态' >&2
    exit 1
}

case "$(dpkg --print-architecture)" in
    amd64) mirror=http://mirrors.tuna.tsinghua.edu.cn/ubuntu;;
    arm64) mirror=http://mirrors.tuna.tsinghua.edu.cn/ubuntu-ports;;
    *) echo '不支持的 builder 架构' >&2; exit 1;;
esac
cat > /etc/apt/sources.list.d/ubuntu.sources <<EOF
Types: deb deb-src
URIs: $mirror
Suites: noble noble-updates noble-security
Components: main restricted universe multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
EOF
apt-get update
apt-get install -y --no-install-recommends \
    ca-certificates git curl python3 python3-debian python3-setuptools \
    build-essential gcc-13 g++-13 bc bison flex libssl-dev libelf-dev \
    libncurses-dev dwarves debhelper dpkg-dev fakeroot rsync cpio kmod \
    xz-utils zstd file pkg-config openssl lsb-release
# 从 Noble 源码元数据安装该发行版的编译依赖，不使用容器 uname -r。
apt-get build-dep -y --no-install-recommends linux
mkdir -p /opt/bbrv3
dpkg-query -W -f='${binary:Package}\t${Version}\n' > /opt/bbrv3/builder-packages.tsv
apt-get clean
rm -rf /var/lib/apt/lists/*
