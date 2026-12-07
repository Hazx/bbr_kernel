#!/usr/bin/env bash
set -Eeuo pipefail
export LC_ALL=C.UTF-8 DEBIAN_FRONTEND=noninteractive
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
INPUT=/opt/bbrv3
OUT=/out
WORK=/work
die() { printf '错误：%s\n' "$*" >&2; exit 1; }
source "$INPUT/target/target.conf"
[[ $(dpkg --print-architecture) == "$TARGET_ARCH" ]] || die '容器架构与目标不一致'
[[ $(. /etc/os-release; printf '%s' "$VERSION_ID") == 24.04 ]] || die '需要 Noble 用户态'
[[ $PROJECT_RELEASE =~ ^[0-9][a-z0-9.-]{0,23}$ ]] || die '项目发行号不合法'
JOBS=${JOBS:-$(nproc)}
[[ $JOBS =~ ^[1-9][0-9]*$ ]] || die '编译并发数不合法'
mkdir -p "$WORK/download" "$OUT/config" "$OUT/logs" "$OUT/packages" "$OUT/provenance"
# 仅将空的下载目录交给 _apt，保留下载沙箱；源码展开仍由 root 完成。
chmod 0755 "$WORK"
chown _apt:root "$WORK/download"
chmod 0755 "$WORK/download"
cp "$INPUT/target/target.conf" "$INPUT/target/patches.list" "$OUT/provenance/"
cp "$INPUT/builder-packages.tsv" "$OUT/provenance/"
sha256sum "$INPUT"/scripts/* "$INPUT"/target/* > "$OUT/provenance/recipe-sha256.txt"

echo '读取经 Ubuntu 签名索引验证的 Noble 源码元数据'
export SOURCE_SELECTION=${SOURCE_VERSION:+explicit}
SOURCE_SELECTION=${SOURCE_SELECTION:-latest-6.8-ga-at-build-time}
apt-get update
apt-cache showsrc "$SOURCE_PACKAGE" > "$OUT/provenance/apt-source-metadata.txt"
if [[ -z ${SOURCE_VERSION:-} ]]; then
    SOURCE_VERSION=$(python3 "$INPUT/scripts/metadata.py" select-version "$OUT/provenance/apt-source-metadata.txt")
fi
[[ $SOURCE_VERSION =~ ^6\.8\.0-[0-9]+\.[0-9]+(\.[0-9]+)*$ ]] || die '目标源码不属于 6.8 GA'
printf '%s\n' "$SOURCE_VERSION" > "$OUT/source-version"
EXPECTED_RELEASE=$(python3 "$INPUT/scripts/metadata.py" kernel-version "$SOURCE_VERSION" "$PROJECT_RELEASE")
dpkg --validate-version "$EXPECTED_RELEASE"
printf '%s\n' "$EXPECTED_RELEASE" > "$OUT/package-version"
echo "下载 Ubuntu 源码：$SOURCE_PACKAGE=$SOURCE_VERSION"
cd "$WORK/download"
# APT 校验签名索引中的源文件哈希，dpkg-source 校验并展开完整 Ubuntu 源包。
apt-get source --only-source "$SOURCE_PACKAGE=$SOURCE_VERSION"
find . -maxdepth 1 -type f -print0 | sort -z | xargs -0 sha256sum > "$OUT/provenance/source-sha256.txt"
cp ./*.dsc "$OUT/provenance/"
find "$WORK/download" -mindepth 1 -maxdepth 1 -type d -name 'linux-*' > "$WORK/source-directories"
mapfile -t sources < "$WORK/source-directories"
((${#sources[@]} == 1)) || die '源码目录数量异常'
mv "${sources[0]}" "$WORK/src"
cd "$WORK/src"
KERNEL_VERSION=$(make -s kernelversion)
[[ $KERNEL_VERSION =~ ^6\.8\.[0-9]+$ ]] || die '源码版本与目标不一致'
python3 debian/scripts/misc/annotations --arch "$TARGET_ARCH" --flavour "$KERNEL_FLAVOUR" --export > "$OUT/config/ubuntu.config"
[[ -s $OUT/config/ubuntu.config ]] || die 'Ubuntu generic 配置导出失败'

echo '下载固定提交的 BBRv3 6.8 移植补丁及其 TCP 依赖'
PATCH_REPO="$WORK/bbr-patches"
git init -q "$PATCH_REPO"
git -C "$PATCH_REPO" remote add origin "$PATCH_REPOSITORY"
git -C "$PATCH_REPO" -c protocol.version=2 fetch --no-tags --filter=blob:none --depth="$PATCH_DEPTH" origin "$PATCH_HEAD"
[[ $(git -C "$PATCH_REPO" rev-parse FETCH_HEAD) == "$PATCH_HEAD" ]] || die '补丁来源提交不符'
sed '/^#/d; /^[[:space:]]*$/d' "$INPUT/target/patches.list" > "$WORK/expected-commits"
mapfile -t commits < "$WORK/expected-commits"
git -C "$PATCH_REPO" rev-list --reverse "${commits[0]}^..$PATCH_HEAD" > "$WORK/actual-commits"
cmp "$WORK/actual-commits" "$WORK/expected-commits" || die '补丁依赖链发生变化'
mkdir -p "$WORK/patches"
for commit in "${commits[@]}"; do
    [[ $commit =~ ^[0-9a-f]{40}$ ]] || die '补丁 commit 格式错误'
    git -C "$PATCH_REPO" diff --binary --full-index "$commit^" "$commit" > "$WORK/patches/$commit.patch"
    git -C "$PATCH_REPO" show -s --format='%H %s' "$commit" >> "$OUT/provenance/patch-subjects.txt"
done
sha256sum "$WORK"/patches/*.patch > "$OUT/provenance/patch-sha256.txt"

# 只跟踪补丁涉及的文件；完整源码仍由 Ubuntu 源包版本与哈希标识。
git init -q
git config user.name 'BBRv3 Kernel Builder'
git config user.email 'builder@localhost'
git -C "$PATCH_REPO" diff --name-only "${commits[0]}^" "$PATCH_HEAD" > "$WORK/touched-files"
while IFS= read -r path; do
    [[ $path == include/* || $path == net/* ]] || die "补丁包含非预期路径：$path"
    [[ ! -e $path ]] || git add -- "$path"
done < "$WORK/touched-files"
git commit -qm 'Ubuntu source files before BBRv3'
export GIT_ALTERNATE_OBJECT_DIRECTORIES="$PATCH_REPO/.git/objects"
for commit in "${commits[@]}"; do
    patch_file="$WORK/patches/$commit.patch"
    python3 "$INPUT/scripts/patches.py" apply "$commit" "$patch_file" "$OUT" \
        || die "补丁应用失败：$commit；详见 logs/patch-conflicts/"
done
for fix in ${LOCAL_FIXES:-}; do
    python3 "$INPUT/scripts/patches.py" maintain "$fix" "$OUT" \
        || die "本地维护修复失败：$fix；详见 logs/local-fixes/"
done
git diff --cached --binary > "$OUT/provenance/applied.patch"
git diff --cached --check
unset GIT_ALTERNATE_OBJECT_DIRECTORIES

echo '基于 Ubuntu generic 配置生成定制配置'
cp "$OUT/config/ubuntu.config" .config
# 系统默认拥塞控制保持 Ubuntu 设置，只提供 BBRv3 模块。
SUFFIX="-${SOURCE_VERSION#6.8.0-}-bbrv3-${PROJECT_RELEASE}"
python3 "$INPUT/scripts/metadata.py" normalize-makefile Makefile "$OUT/provenance"
# 显式传空 LOCALVERSION，避免临时 Git 仓库让 Kbuild 自动添加加号。
export LOCALVERSION=
scripts/config --module TCP_CONG_BBR --module NET_SCH_FQ \
    --set-str LOCALVERSION "$SUFFIX" --disable LOCALVERSION_AUTO \
    --set-str VERSION_SIGNATURE "BBRv3 $SOURCE_VERSION $PROJECT_RELEASE $TARGET_ARCH" \
    --set-str SYSTEM_TRUSTED_KEYS '' --set-str SYSTEM_REVOCATION_KEYS '' \
    --set-str MODULE_SIG_KEY certs/signing_key.pem
make CC=gcc-13 HOSTCC=gcc-13 olddefconfig
grep -qx 'CONFIG_TCP_CONG_BBR=m' .config || die 'BBR 配置未生效'
grep -qx 'CONFIG_MODULES=y' .config || die '需要模块支持'
cp .config "$OUT/config/kernel.config"
scripts/diffconfig "$OUT/config/ubuntu.config" .config > "$OUT/config/config.diff"
KERNEL_RELEASE=$(make -s CC=gcc-13 HOSTCC=gcc-13 kernelrelease)
[[ $KERNEL_RELEASE == "$EXPECTED_RELEASE" ]] || die "非预期 kernel release：$KERNEL_RELEASE"
printf '%s\n' "$KERNEL_RELEASE" > "$OUT/kernel-release"

# 保留 Ubuntu 源码及配置，使用 Kbuild 的二进制打包；不混用 Ubuntu debian/rules。
mv debian "$WORK/ubuntu-debian"
export KBUILD_BUILD_USER=builder KBUILD_BUILD_HOST=bbrv3
export KBUILD_BUILD_TIMESTAMP="$(date -u -d @"$(stat -c %Y Makefile)" '+%a %b %d %T UTC %Y')"
export KDEB_PKGVERSION="$EXPECTED_RELEASE"
export KDEB_SOURCENAME=linux-bbrv3
export DEBFULLNAME='BBRv3 Kernel Builder' DEBEMAIL=builder@localhost
gcc-13 --version > "$OUT/provenance/compiler.txt"
ld --version > "$OUT/provenance/linker.txt"
make -j"$JOBS" CC=gcc-13 HOSTCC=gcc-13 bindeb-pkg

for package in "$WORK"/*.deb; do
    name=$(dpkg-deb -f "$package" Package)
    case "$name" in
        "linux-image-$KERNEL_RELEASE"|"linux-headers-$KERNEL_RELEASE")
            python3 "$INPUT/scripts/metadata.py" prepare-package "$package" "$OUT/packages" "$KERNEL_RELEASE" "$TARGET_ARCH";;
    esac
done
python3 "$INPUT/scripts/metadata.py" check-packages "$OUT" "$KERNEL_RELEASE" "$TARGET_ARCH"

echo '使用导出的 headers 进行外部模块编译检查'
dpkg -i "$OUT"/packages/linux-headers-*.deb
mkdir -p "$WORK/module-check"
printf 'obj-m := check.o\n' > "$WORK/module-check/Makefile"
cat > "$WORK/module-check/check.c" <<'EOF'
#include <linux/module.h>
static int __init check_init(void) { return 0; }
static void __exit check_exit(void) {}
module_init(check_init);
module_exit(check_exit);
MODULE_LICENSE("GPL");
EOF
make -C "/usr/src/linux-headers-$KERNEL_RELEASE" M="$WORK/module-check" CC=gcc-13 HOSTCC=gcc-13 modules
modinfo "$WORK/module-check/check.ko" > "$OUT/provenance/headers-module-check.txt"
dpkg-query -W -f='${binary:Package}\t${Version}\n' > "$OUT/provenance/build-packages.tsv"
python3 "$INPUT/scripts/metadata.py" manifest "$OUT"
printf 'success\n' > "$OUT/STATUS"
cd "$OUT"
find . -type f ! -path './logs/*' ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS
echo "内核打包完成：$KERNEL_RELEASE"
