# 测试说明

测试需要 Python 3.10+ 与 Bash 4.2+，不会调用真实 Docker 服务或下载构建材料。

```bash
python3 -m unittest discover -s tests -v
bash -n build.sh docker/builder/install.sh scripts/run-container.sh scripts/build-kernel.sh
```

Windows 可使用 Python 与 Git for Windows 中的 Bash；测试会优先寻找 Git 附带的 Bash。

覆盖范围：

- 参数校验，以及帮助、目标列表不触发 Docker。
- 缺少 builder 时自动构建。
- 两阶段基底的默认值、环境变量覆盖和命令行优先级；基底变化时配方/镜像名隔离，以及构建清单记录实际选择。
- 成功导出、失败日志保留、临时容器清理。
- Docker attach、容器退出、导出失败及校验和不匹配的错误处理。
- 带空格的输出路径、重复构建隔离、按变量名传递代理，以及基础镜像/临时容器实际收到的代理值。
- 默认输出位于入口所在项目内，从其他工作目录调用时不向项目外输出。
- 代理大小写兼容、小写及空值优先、HTTP 到 HTTPS 的缺省回退、no_proxy/ALL_PROXY、特殊字符原样传递、无代理环境和两个阶段的 host 网络参数。
- 6.8 GA 源包的版本选择、包架构、image/headers 配对、BBR 模块及 headers 内容检查。
- 原版本号完整保留及后缀格式、Makefile 版本字段规范、deb Version 一致性，以及 APT 依赖字段补齐与校验。
- 本地小型 Git 仓库复现原 ECN 三方冲突，检查适配后保留目标已有函数、其他三个补丁文件和已用 ECN 位；覆盖幂等应用、未知修改拒绝处理及失败诊断导出。
- 连续应用 LOW/helper 与 ECT_PERMANENT 两条 ECN 补丁，确认 helper 不占用标志定义区、常规后续补丁可原样应用；覆盖已有标志占用 16/32 时两个新标志不重叠、重传补丁幂等性和未知头文件新增内容拒绝处理。
- 本地维护修复按函数检查 BBRv3 的两处 `snd_ssthresh` 写入，覆盖缺失、完整/部分已修复、重复调用、未知表达式、重复函数、额外写入、其他 BBR 版本及未暂存编辑的拒绝；确认 Git 索引、实际差异、源文件/补丁哈希和 manifest 追溯记录。

这些测试不覆盖镜像拉取、APT/Git 实际联网、完整补丁链在真实 Ubuntu 源码上的应用、完整编译、目标机安装启动及网络行为。Git 冲突回归使用本地最小复现；真实构建与目标机验证另行完成。
