# BBRv3 Kernel

用于维护定制集成 BBRv3 的 Linux 内核。当前目标为 Ubuntu 24.04 的 6.8 GA 系列，提供 amd64、arm64 构建参数，产物按源码版本、架构及项目发行号隔离。

## 构建方式

在具备 Bash 4.2+、Docker BuildKit 和相应架构容器运行能力的 Linux 构建节点执行。宿主机只需要 Docker、Bash 和常规命令行工具，不需要安装内核编译工具链或 Python。

```bash
# 先准备可复用基础镜像
bash build.sh builder --arch amd64

# 编译内核；发行号为示例，请按自己的版本填写
bash build.sh kernel --arch amd64 --release 1.0-r0 --jobs 8
```

也可以直接执行 `kernel`，本地缺少对应 builder 时会自动构建。镜像配方变化后会使用新的默认镜像名，已有镜像可继续用于原配方。显式执行 `builder` 会拉取基底并重新安装依赖，不复用旧的安装层缓存；普通 `kernel` 会复用已有的对应镜像。

制作编译环境的阶段与最终 builder 阶段统一基于 **`ubuntu:noble-20261120.1`**，使用同一个 `BASE_IMAGE` 参数。最终镜像包含独立 Noble 用户态，实际编译和打包通过 chroot 在其中完成。

可在总入口 `build.sh` 顶部修改 `BASE_IMAGE` 的默认值，或通过命令行指定：

```bash
bash build.sh builder --arch amd64 --base-image ubuntu:noble-20261120.1
bash build.sh kernel --arch amd64 --release 1.0-r0 --base-image ubuntu:noble-20261120.1
```

也可先设置 `export BASE_IMAGE='ubuntu:noble-20261120.1'`，再执行两个命令；优先级为 `--base-image` > `BASE_IMAGE` 环境变量 > 入口默认值。更换为私有仓库镜像时，同样应提供 Ubuntu 24.04 Noble 用户态。构建和后续使用该 builder 时应采用相同配置。

基底选择参与配方哈希，变更后生成不同的默认 builder 镜像名。构建清单同时记录所选基底、用户态来源及实际 builder 镜像 ID。

内核源码、补丁来源、编译器和打包依赖均由脚本在运行时下载。APT 使用按架构区分的清华镜像源及 Ubuntu 签名索引，BBRv3 使用固定 Git 提交。

固定 BBRv3 移植完成后，构建脚本会检查并补齐两处 `snd_ssthresh` 的 `WRITE_ONCE` 并发访问标注；已有修复自动保留。来源、实际修改与哈希写入构建清单，详见 [来源与维护](docs/来源与维护.md#bbrv3-本地维护修复)。

## 内核来源与版本

默认在实际构建时选择 Noble 仓库中最新的 `linux` 6.8 GA 源包版本，选定后本次构建使用该完整版本，并保存版本、源文件哈希和 `.dsc`。重建特定版本时显式指定：

```bash
bash build.sh kernel --release 1.0-r0 --source-version "$SOURCE_VERSION"
```

`SOURCE_VERSION` 应填写先前产物 `source-version` 中的完整值，且该版本仍需能从仓库取得。APT 仓库和基础用户态镜像会更新；构建清单记录实际输入，不保证重复构建的二进制逐字节一致。

产物版本统一使用 **`原版本号-新增后缀版本号`**：原版本号保留完整的 Ubuntu 源包版本，新增后缀为 `bbrv3-<项目发行号>`。例如原版本 `6.8.0-100.101`、`--release 1.0-r0`，得到：

```text
内核 release / deb Version：6.8.0-100.101-bbrv3-1.0-r0
image 包：linux-image-6.8.0-100.101-bbrv3-1.0-r0
headers 包：linux-headers-6.8.0-100.101-bbrv3-1.0-r0
deb 文件示例：linux-image-6.8.0-100.101-bbrv3-1.0-r0_6.8.0-100.101-bbrv3-1.0-r0_amd64.deb
```

以上版本仅为格式示例。架构记录在 deb 的 Architecture 字段、文件名和输出目录中，不追加到内核版本末尾。不同项目发行号使用独立包名和模块目录，可与官方内核并存。

BBRv3 采用 [XanMod 6.8.0-xanmod1](https://github.com/xanmod/linux/releases/tag/6.8.0-xanmod1) 中移植自 Google 的 19 个 TCP/BBRv3 配套提交，列表见 [patches.list](targets/ubuntu-24.04-ga/patches.list)。不使用 XanMod 的整棵内核，也不引入其调度器等其他修改。补丁通过 Git 对象获取和校验；已知 ECN 补丁的头文件新增内容按目标布局适配，保留目标已有代码及标志位，适配差异随产物留存。其他冲突立即停止并导出三方诊断。详细说明见 [来源与维护](docs/来源与维护.md)。

## 输出与清理

默认输出在 **`build.sh` 所在项目内的 `输出/`**，不受执行命令时的工作目录影响，可通过 `--output` 或 `OUTPUT_DIR` 修改。例如项目位于 `/path/to/bbrv3` 时，默认输出到 `/path/to/bbrv3/输出/`；该目录已加入 Git 忽略规则。

```text
输出/ubuntu-24.04-ga/<源包版本>/<架构>/<项目发行号>/<构建标识>/
├── packages/       # image（包含模块）、headers
├── config/         # Ubuntu 原始配置、定制配置和差异
├── provenance/     # 来源、补丁、依赖版本和 headers 模块检查信息
├── logs/
├── manifest.json
├── SHA256SUMS
├── source-version
├── kernel-release
├── package-version
└── STATUS
```

内核 release 与 deb Version 均保留 Ubuntu 原版本并追加项目后缀；每次运行另外使用独立构建标识隔离输出。

构建结束后导出产物并清理本次容器；失败记录存放于项目内的 `输出/failed/`。补丁失败时，`logs/patch-conflicts/<提交>/` 包含输入补丁、错误、Git 状态、冲突差异及相关文件的 base/ours/theirs/merged 版本。源码、中间文件及临时签名私钥随容器删除。可复用 builder 和 Docker 管理的镜像层/构建缓存保留，不执行全局清理。需要更新依赖时重新运行 `builder`；删除旧镜像时使用具体镜像名。

## 安装 deb 内核包

最终交付为可通过 **APT 安装的 `.deb` 安装包**，位于产物的 `packages/` 下。image 包包含内核镜像及对应模块，headers 包提供编译外部模块所需的头文件和工具；不另拆 modules 包，不导出 `linux-libc-dev`。

将整份构建输出拷贝至相同架构的 Ubuntu 24.04 目标机。以下命令在目标机执行，将 `/path/to/build-output` 替换为实际产物目录：

```bash
cd /path/to/build-output
lsb_release -ds
dpkg --print-architecture
sha256sum -c SHA256SUMS
KERNEL_RELEASE=$(cat kernel-release)
sudo apt update
sudo apt install ./packages/*.deb
dpkg-query -W "linux-image-${KERNEL_RELEASE}" "linux-headers-${KERNEL_RELEASE}"
```

APT 会按包内依赖声明安装模块管理、initramfs 及 headers 所需工具。image 的安装脚本调用系统内核安装 hooks 生成 initramfs、更新启动项；保留原官方内核及其元包，以便回退和继续接收官方更新。

本项目产物不带 Canonical Secure Boot 签名。启用 Secure Boot 的机器需先完成内核签名和信任配置，或在关闭 Secure Boot 的测试环境使用；模块使用构建时生成的临时密钥签名。

## 选择新内核启动

下面适用于采用 GRUB 的 Ubuntu；其他引导方式需按对应平台配置启动项。安装后检查镜像和 initramfs，更新 GRUB 并重启：

```bash
ls -l "/boot/vmlinuz-${KERNEL_RELEASE}"
test -f "/boot/initrd.img-${KERNEL_RELEASE}" || sudo update-initramfs -c -k "$KERNEL_RELEASE"
sudo update-grub
sudo reboot
```

在 GRUB 的“Advanced options for Ubuntu / Ubuntu 高级选项”中选择带 `bbrv3` 后缀的新内核。系统若已有版本更高的 HWE 内核，默认启动项可能仍指向 HWE，安装完成不代表已切换。

启动后重新进入产物目录并核对：

```bash
cd /path/to/build-output
cat kernel-release
uname -r
test "$(uname -r)" = "$(cat kernel-release)"
modinfo -F filename tcp_bbr
```

`uname -r` 应与产物 `kernel-release` 完全一致，模块路径应属于该版本。

如需固定默认启动项，在确认新内核正常启动后配置 GRUB 保存的默认项：

```bash
sudo tee /etc/default/grub.d/99-bbrv3.cfg >/dev/null <<'EOF'
GRUB_DEFAULT=saved
GRUB_SAVEDEFAULT=false
GRUB_TIMEOUT_STYLE=menu
GRUB_TIMEOUT=5
EOF
sudo update-grub
sudo grep -E '^[[:space:]]*(submenu|menuentry) ' /boot/grub/grub.cfg
```

从实际输出中复制高级选项父菜单的 ID 和目标内核菜单项的 ID；将下方占位内容替换后执行，使用 `>` 连接两级 ID：

```bash
sudo grub-set-default '父菜单ID>目标内核菜单项ID'
sudo grub-editenv list
```

不要手工编辑自动生成的 `/boot/grub/grub.cfg`。官方或 HWE 内核更新后，可重新核实默认项是否仍为所需版本。

## 配置并启用 BBRv3

构建和安装均沿用 Ubuntu 的默认拥塞控制设置。启动到本项目内核后，先临时启用 BBR：

```bash
sudo modprobe tcp_bbr
sysctl net.ipv4.tcp_available_congestion_control
sudo sysctl -w net.ipv4.tcp_congestion_control=bbr
sysctl net.ipv4.tcp_congestion_control
```

确认可用后，配置重启时加载模块并持久选择 BBR：

```bash
printf '%s\n' tcp_bbr | sudo tee /etc/modules-load.d/bbrv3.conf >/dev/null
sudo tee /etc/sysctl.d/99-bbrv3.conf >/dev/null <<'EOF'
net.ipv4.tcp_congestion_control=bbr
EOF
sudo sysctl -p /etc/sysctl.d/99-bbrv3.conf
```

可选配置 `fq` 排队规则；执行前记下 `sysctl net.core.default_qdisc` 的原值：

```bash
sudo modprobe sch_fq
printf '%s\n' sch_fq | sudo tee /etc/modules-load.d/bbrv3-fq.conf >/dev/null
sudo tee /etc/sysctl.d/99-bbrv3-fq.conf >/dev/null <<'EOF'
net.core.default_qdisc=fq
EOF
sudo sysctl -p /etc/sysctl.d/99-bbrv3-fq.conf
```

修改默认 qdisc 不会替换已存在网卡上的排队规则；可在后续重启后检查 `tc qdisc show`，已有网络服务显式指定的 qdisc 仍按其配置执行。

持久配置后重启并检查 `uname -r`、`sysctl net.ipv4.tcp_congestion_control`，应分别为目标版本和 `bbr`。拥塞控制默认值作用于新建 TCP 连接，应用仍可单独指定算法。`bbr` 名称本身不能区分算法版本，应结合当前内核对应产物的补丁来源和运行测试判断。配置完整差异保存在 `config/config.diff` 中。

## 回退与卸载

如果新内核启动或运行异常，先在 GRUB 高级选项中启动保留的官方内核。若不再使用本项目的默认启动配置，删除该配置并更新 GRUB：

```bash
sudo rm -f /etc/default/grub.d/99-bbrv3.cfg
sudo update-grub
```

如需撤销本文的 BBR 持久配置，删除对应文件，再按原配置恢复拥塞控制和可选的默认 qdisc；例如 Ubuntu 通常使用 `cubic`：

```bash
sudo rm -f /etc/modules-load.d/bbrv3.conf /etc/sysctl.d/99-bbrv3.conf
sudo rm -f /etc/modules-load.d/bbrv3-fq.conf /etc/sysctl.d/99-bbrv3-fq.conf
sudo sysctl -w net.ipv4.tcp_congestion_control=cubic
```

若曾设置 `fq`，还需将 `net.core.default_qdisc` 恢复为先前记下的值；删除配置文件不会自动恢复当前运行值。

确认已经运行其他内核后，可精确卸载本次 image 和 headers 包，不使用通配符删除所有内核：

```bash
cd /path/to/build-output
CUSTOM_RELEASE=$(cat kernel-release)
uname -r
if [ "$(uname -r)" != "$CUSTOM_RELEASE" ]; then
    sudo apt purge "linux-image-${CUSTOM_RELEASE}" "linux-headers-${CUSTOM_RELEASE}"
    sudo update-grub
else
    printf '请先启动到其他内核后再卸载\n'
fi
```

构建完成时会核验包结构、BBR 模块和架构，并使用导出的 headers 编译一个外部模块；安装启动与网络行为应在目标测试机验证。构建容器共享宿主机内核，不能验证新内核启动。

安装与启动流程参考 [Ubuntu 内核构建/安装说明](https://ubuntu.com/kernel/docs/how-to/develop-customise/build-kernel/)，持久参数配置参考 [Ubuntu sysctl.d 手册](https://manpages.ubuntu.com/manpages/noble/man5/sysctl.d.5.html)。

## 更多命令

```bash
bash build.sh targets
bash build.sh help
bash build.sh builder --arch arm64
bash build.sh kernel --arch arm64 --release 1.0-r0
```

优先使用目标架构的原生构建节点；使用其他架构节点时，需要节点已配置相应的容器架构仿真。编译环境、完整 generic 配置和调试信息可能占用较多 Docker 磁盘空间，应为容器存储留足空间。

## 构建代理

入口与 OP-Tools 一样读取主机执行脚本时已导出的代理环境变量，自动用于基础镜像构建时的依赖下载，以及临时容器中的 APT/Git 源码下载。已在主机配置好环境变量时，直接运行 `build.sh` 即可；也可以先设置：

```bash
export http_proxy='http://proxy.example.com:7890'
export https_proxy="$http_proxy"
export no_proxy='localhost,127.0.0.1,::1'
bash build.sh builder --arch amd64
bash build.sh kernel --arch amd64 --release 1.0-r0
```

将示例地址替换为实际代理地址。使用 `sudo` 启动脚本时，需要保证代理变量仍被传入执行环境。

- 支持 `http_proxy`、`https_proxy`、`no_proxy`、`all_proxy`、`ftp_proxy` 及对应大写变量，并统一导出为两种大小写，兼容不同下载工具。
- 大小写同时存在时小写优先，显式空值也保留。仅设置 HTTP 代理、未设置 HTTPS 代理时，HTTPS 下载沿用该 HTTP 代理；明确设置的 HTTPS 值不覆盖。
- 未设置某类变量时不主动传入空值，保留 Docker 自身的代理默认配置。仅设置 `ALL_PROXY` 不足以配置 APT，应提供 HTTP/HTTPS 代理。
- 镜像构建使用 Docker 预定义的代理 build args，临时容器使用环境变量，并由 chroot 内的构建进程继承；不生成代理配置文件或写入镜像 `ENV`。

如果代理只监听主机的 `127.0.0.1`，在原生 Linux Docker 节点上可指定 host 网络，使两个阶段都访问主机网络：

```bash
export http_proxy='http://127.0.0.1:7890'
bash build.sh builder --arch amd64 --network host
bash build.sh kernel --arch amd64 --release 1.0-r0 --network host
```

`--network host` 需要所用 Docker/BuildKit 支持并允许 host 网络。默认网络中，容器内的 `127.0.0.1` 指向容器自身，应使用容器可访问的代理地址。远程 Docker 节点需要能从该节点访问代理，客户端的回环地址不能指向远程主机。

上述变量配置容器构建过程。基础镜像拉取由 Docker daemon / BuildKit 自身联网，使用其代理设置。代理变量的标准构建行为见 [Docker 代理参数说明](https://docs.docker.com/build/building/variables/#proxy-arguments)。

离线调度与元数据测试的命令和覆盖范围见 [测试说明](tests/README.md)。
