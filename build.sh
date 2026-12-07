#!/usr/bin/env bash
set -Eeuo pipefail

ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
TARGET=ubuntu-24.04-ga
ARCH=${ARCH:-amd64}
RELEASE=
SOURCE_VERSION=
JOBS=${JOBS:-}
OUTPUT_DIR=${OUTPUT_DIR:-"$ROOT/输出"}
BUILDER_IMAGE=${BUILDER_IMAGE:-}
# 两个 Docker 阶段统一使用此基底，可由环境变量或 --base-image 覆盖。
BASE_IMAGE=${BASE_IMAGE:-ubuntu:noble-20261120.1}
NETWORK=default
CONTAINER=
CONTAINER_CREATED=0
STAGING=

die() { printf '错误：%s\n' "$*" >&2; exit 1; }
usage() {
    cat <<'EOF'
用法：bash build.sh <命令> [选项]

命令：
  builder     构建可复用编译镜像
  kernel      自动准备镜像，下载源码并编译、打包、导出内核
  targets     列出目标
  help        显示帮助

选项：
  --target NAME             默认 ubuntu-24.04-ga
  --arch amd64|arm64        默认 amd64；需要相应架构的 Docker 运行能力
  --release VERSION         kernel 必填，项目发行号，例如 1.0-r0
  --source-version VERSION  固定 Ubuntu 源包版本；省略时选择构建时的最新 6.8 GA
  --jobs N                  编译并发数，默认容器可用 CPU 数
  --output DIR              输出根目录，默认项目内的“输出”
  --image NAME:TAG          指定本地 builder 镜像名称
  --base-image IMAGE        两阶段统一基底，默认 ubuntu:noble-20261120.1
  --network default|host    构建与临时容器的网络模式，默认 default

环境变量：OUTPUT_DIR、ARCH、JOBS、BUILDER_IMAGE、BASE_IMAGE，以及主机已导出的 http_proxy、
https_proxy、no_proxy、all_proxy、ftp_proxy（兼容大写，小写优先）。
EOF
}

COMMAND=${1:-help}
if (($#)); then shift; fi
while (($#)); do
    case "$1" in
        --target|--arch|--release|--source-version|--jobs|--output|--image|--base-image|--network)
            (($# >= 2)) && [[ -n $2 && $2 != --* ]] || die "$1 缺少值"
            case "$1" in
                --target) TARGET=$2;; --arch) ARCH=$2;; --release) RELEASE=$2;;
                --source-version) SOURCE_VERSION=$2;; --jobs) JOBS=$2;;
                --output) OUTPUT_DIR=$2;; --image) BUILDER_IMAGE=$2;;
                --base-image) BASE_IMAGE=$2;;
                --network) NETWORK=$2;;
            esac
            shift 2;;
        -h|--help) usage; exit 0;;
        *) die "未知参数：$1";;
    esac
done
case "$COMMAND" in help) usage; exit 0;; targets) printf '%s\n' ubuntu-24.04-ga; exit 0;; builder|kernel) ;; *) die "未知命令：$COMMAND";; esac
[[ $TARGET =~ ^[a-z0-9][a-z0-9.-]*$ && -f $ROOT/targets/$TARGET/target.conf ]] || die "不支持的目标：$TARGET"
[[ $ARCH == amd64 || $ARCH == arm64 ]] || die '架构仅支持 amd64、arm64'
[[ $NETWORK == default || $NETWORK == host ]] || die 'network 仅支持 default、host'
[[ $BASE_IMAGE != -* && $BASE_IMAGE != *[[:space:]]* && $BASE_IMAGE != *://* ]] || die 'base-image 必须为 Docker 镜像引用，不能包含空白或 URL 协议前缀'
[[ -z $JOBS || $JOBS =~ ^[1-9][0-9]*$ ]] || die 'jobs 必须为正整数'
[[ -z $SOURCE_VERSION || $SOURCE_VERSION =~ ^6\.8\.0-[0-9]+\.[0-9]+(\.[0-9]+)*$ ]] || die 'source-version 必须为 Noble 6.8 GA 的完整源包版本'
if [[ $COMMAND == kernel ]]; then
    [[ $RELEASE =~ ^[0-9][a-z0-9.-]{0,23}$ && $RELEASE != *..* && $RELEASE != *. ]] || die '请用 --release 指定项目发行号（数字开头，最长 24 位，小写字母、数字、点、连字符）'
fi

command -v docker >/dev/null || die '未找到 Docker；请在安装 Docker 的 Linux/Bash 构建节点运行'
docker info >/dev/null || die '无法连接 Docker 服务'

# 镜像名随构建配方变化，避免复用旧依赖环境。
RECIPE=$({ printf '%s\n' "$BASE_IMAGE"; cat "$ROOT/docker/builder/Dockerfile" "$ROOT/docker/builder/install.sh"; } | sha256sum)
RECIPE=${RECIPE%% *}
BUILDER_IMAGE=${BUILDER_IMAGE:-"bbrv3-builder:noble-${ARCH}-${RECIPE:0:12}"}
PROXY_ARGS=()
BUILD_PROXY_ARGS=()
CONTAINER_NETWORK_ARGS=()
[[ $NETWORK != host ]] || CONTAINER_NETWORK_ARGS+=(--network host)

# 将主机代理同时导出为大小写形式，供 APT、Git 和其他下载工具读取。
# 小写变量存在时优先，显式空值也保留，不让大写值重新启用代理。
normalize_proxy_pair() {
    local lower_name=$1 upper_name=$2 proxy_value
    if [[ -v $lower_name ]]; then proxy_value=${!lower_name};
    elif [[ -v $upper_name ]]; then proxy_value=${!upper_name};
    else return 0;
    fi
    printf -v "$lower_name" '%s' "$proxy_value"
    printf -v "$upper_name" '%s' "$proxy_value"
    export "$lower_name" "$upper_name"
}
for key in http https no all ftp; do
    normalize_proxy_pair "${key}_proxy" "${key^^}_PROXY"
done
# 同一个 HTTP 代理可通过 CONNECT 代理 HTTPS；明确设置的 HTTPS 值不覆盖。
if [[ ! -v https_proxy && -v http_proxy ]]; then
    https_proxy=$http_proxy
    HTTPS_PROXY=$http_proxy
    export https_proxy HTTPS_PROXY
fi
for key in http_proxy https_proxy no_proxy all_proxy ftp_proxy HTTP_PROXY HTTPS_PROXY NO_PROXY ALL_PROXY FTP_PROXY; do
    if [[ -v $key ]]; then
        PROXY_ARGS+=(--env "$key")
        BUILD_PROXY_ARGS+=(--build-arg "$key")
    fi
done

build_builder() {
    docker build --platform "linux/$ARCH" --progress=plain --pull --no-cache \
        --network "$NETWORK" \
        --label "io.bbrv3.project=kernel-builder" --label "io.bbrv3.recipe=$RECIPE" \
        --label "io.bbrv3.base=$BASE_IMAGE" --build-arg "BASE_IMAGE=$BASE_IMAGE" \
        "${BUILD_PROXY_ARGS[@]}" -t "$BUILDER_IMAGE" \
        -f "$ROOT/docker/builder/Dockerfile" "$ROOT"
}
if [[ $COMMAND == builder ]]; then build_builder; exit 0; fi
if ! docker image inspect "$BUILDER_IMAGE" >/dev/null 2>&1; then build_builder; fi
[[ $(docker image inspect --format '{{index .Config.Labels "io.bbrv3.recipe"}}' "$BUILDER_IMAGE") == "$RECIPE" ]] || die 'builder 配方不匹配，请先执行 builder 命令更新该镜像'
[[ $(docker image inspect --format '{{.Architecture}}' "$BUILDER_IMAGE") == "$ARCH" ]] || die 'builder 架构不匹配，请为目标架构使用不同镜像名或重建'
BUILDER_ID=$(docker image inspect --format '{{.Id}}' "$BUILDER_IMAGE")

mkdir -p -- "$OUTPUT_DIR"
OUTPUT_DIR=$(cd -- "$OUTPUT_DIR" && pwd)
STAGING=$(mktemp -d "$OUTPUT_DIR/.building.XXXXXXXX")
BUILD_ID="$(date -u +%Y%m%dT%H%M%SZ)-${STAGING##*.}"
CONTAINER="bbrv3-${ARCH}-${BUILD_ID,,}"

cleanup() {
    local result=$?
    trap - EXIT INT TERM
    if [[ $CONTAINER_CREATED == 1 ]]; then
        if ! docker rm -f -v "$CONTAINER" >/dev/null 2>&1; then
            printf '临时容器清理失败，请检查 Docker 并清理：%s\n' "$CONTAINER" >&2
            result=1
        fi
    fi
    if [[ -n $STAGING && -d $STAGING ]]; then
        printf 'failed\n' > "$STAGING/STATUS"
        local failed="$OUTPUT_DIR/failed/$TARGET/$ARCH/$BUILD_ID"
        mkdir -p -- "$(dirname -- "$failed")"
        if mv -- "$STAGING" "$failed"; then printf '失败记录：%s\n' "$failed" >&2; fi
    fi
    exit "$result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# 容器先保留，导出成功或失败日志后再清理；只映射标准伪设备。
docker create --name "$CONTAINER" --platform "linux/$ARCH" \
    "${CONTAINER_NETWORK_ARGS[@]}" \
    --label io.bbrv3.project=kernel-build --label "io.bbrv3.build=$BUILD_ID" \
    --device /dev/null:/opt/noble/dev/null \
    --device /dev/zero:/opt/noble/dev/zero \
    --device /dev/random:/opt/noble/dev/random \
    --device /dev/urandom:/opt/noble/dev/urandom \
    "${PROXY_ARGS[@]}" --env "TARGET=$TARGET" --env "TARGET_ARCH=$ARCH" \
    --env "PROJECT_RELEASE=$RELEASE" --env "SOURCE_VERSION=$SOURCE_VERSION" \
    --env "JOBS=$JOBS" --env "BUILD_ID=$BUILD_ID" --env "BUILDER_ID=$BUILDER_ID" --env "BASE_IMAGE=$BASE_IMAGE" \
    "$BUILDER_ID" /bin/bash /opt/noble/opt/bbrv3/scripts/run-container.sh >/dev/null
CONTAINER_CREATED=1
for filename in run-container.sh build-kernel.sh metadata.py patches.py; do
    docker cp "$ROOT/scripts/$filename" "$CONTAINER:/opt/noble/opt/bbrv3/scripts/$filename"
done
docker cp "$ROOT/targets/$TARGET/." "$CONTAINER:/opt/noble/opt/bbrv3/target/"
set +e
docker start -a "$CONTAINER" 2>&1 | tee "$STAGING/docker.log"
ATTACH_STATUSES=("${PIPESTATUS[@]}")
ATTACH_STATUS=${ATTACH_STATUSES[0]}
if ((ATTACH_STATUSES[1] != 0 && ATTACH_STATUS == 0)); then ATTACH_STATUS=1; fi
set -e
EXIT_CODE=$(docker inspect --format '{{.State.ExitCode}}' "$CONTAINER")
docker cp "$CONTAINER:/opt/noble/out/." "$STAGING/" || die '容器产物/诊断信息导出失败'
[[ $ATTACH_STATUS == 0 && $EXIT_CODE == 0 ]] || die "构建失败（Docker=$ATTACH_STATUS，容器=$EXIT_CODE），详见导出日志"
[[ -s $STAGING/source-version && -s $STAGING/SHA256SUMS && -s $STAGING/manifest.json && $(cat "$STAGING/STATUS") == success ]] || die '产物不完整'
(cd -- "$STAGING" && sha256sum -c SHA256SUMS >/dev/null) || die '导出后的文件校验失败'
ACTUAL_VERSION=$(cat "$STAGING/source-version")
[[ $ACTUAL_VERSION =~ ^6\.8\.0-[0-9]+\.[0-9]+(\.[0-9]+)*$ ]] || die '导出的源码版本不合法'
DEST="$OUTPUT_DIR/$TARGET/$ACTUAL_VERSION/$ARCH/$RELEASE/$BUILD_ID"
mkdir -p -- "$(dirname -- "$DEST")"
[[ ! -e $DEST ]] || die "输出目录已存在：$DEST"
mv -- "$STAGING" "$DEST"
STAGING=
printf '构建产物：%s\n' "$DEST"
