#!/usr/bin/env python3
"""读取源码元数据、核验内核包，并输出不含环境凭据的构建清单。"""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import difflib


SOURCE_VERSION = re.compile(r"6\.8\.0-([0-9]+)\.([0-9]+)((?:\.[0-9]+)*)")
PROJECT_RELEASE = re.compile(r"[0-9][a-z0-9.-]{0,23}")


def kernel_version(original, suffix):
    if not SOURCE_VERSION.fullmatch(original):
        raise ValueError("原版本必须是 Noble 6.8 GA 的完整源包版本")
    if not PROJECT_RELEASE.fullmatch(suffix) or ".." in suffix or suffix.endswith("."):
        raise ValueError("新增后缀版本号不合法")
    result = f"{original}-bbrv3-{suffix}"
    if len(result) > 64:
        raise ValueError("内核版本超过 64 字符")
    return result


def normalize_makefile(path, provenance):
    original = path.read_text(encoding="utf-8")
    for field, value in (("VERSION", "6"), ("PATCHLEVEL", "8")):
        if not re.search(rf"^{field}\s*=\s*{value}\s*$", original, re.M):
            raise ValueError("Makefile 不属于 6.8 内核")
    updated = original
    # Noble 的版本前缀为 6.8.0；上游稳定补丁级别留在原始 Makefile 记录中。
    for field, value in (("SUBLEVEL", "0"), ("EXTRAVERSION", "")):
        updated, count = re.subn(rf"^{field}[^\S\n]*=.*$", f"{field} = {value}", updated, flags=re.M)
        if count != 1:
            raise ValueError(f"Makefile 中 {field} 字段异常")
    (provenance / "Makefile.original").write_text(original, encoding="utf-8")
    (provenance / "version-Makefile.patch").write_text("".join(difflib.unified_diff(
        original.splitlines(keepends=True), updated.splitlines(keepends=True),
        fromfile="a/Makefile", tofile="b/Makefile")), encoding="utf-8")
    path.write_text(updated, encoding="utf-8")


def add_dependencies(control, dependencies):
    match = re.search(r"^Depends:[^\n]*(?:\n[ \t][^\n]*)*", control, re.M)
    if match:
        existing = " ".join(match[0].removeprefix("Depends:").split())
        replacement = f"Depends: {existing}, {dependencies}"
        return control[:match.start()] + replacement + control[match.end():]
    return control.rstrip("\n") + f"\nDepends: {dependencies}\n"


def prepare_package(path, destination, release, arch):
    fields = subprocess.check_output([
        "dpkg-deb", "--show", "--showformat=${Package}\n${Version}\n${Architecture}\n", str(path)
    ], text=True).splitlines()
    name, version, actual_arch = fields
    if version != release or actual_arch != arch:
        raise ValueError("deb 版本或架构与目标不一致")
    if name == f"linux-image-{release}":
        dependencies = "kmod, linux-base, initramfs-tools | linux-initramfs-tool"
    elif name == f"linux-headers-{release}":
        dependencies = "make, gcc-13, libc6-dev, libelf-dev, libssl-dev"
    else:
        raise ValueError("只允许导出目标 image 和 headers deb")
    with tempfile.TemporaryDirectory(prefix="deb-control-", dir=path.parent) as temporary:
        subprocess.run(["dpkg-deb", "--raw-extract", str(path), temporary], check=True)
        control = Path(temporary) / "DEBIAN/control"
        control.write_text(add_dependencies(control.read_text(encoding="utf-8"), dependencies), encoding="utf-8")
        subprocess.run(["dpkg-deb", "--root-owner-group", "-Zxz", "--build", temporary,
                        str(destination / path.name)], check=True)


def select_version(text):
    candidates = []
    for paragraph in re.split(r"\n\s*\n", text):
        package = re.search(r"^Package: (\S+)$", paragraph, re.M)
        version = re.search(r"^Version: (\S+)$", paragraph, re.M)
        if package and package[1] == "linux" and version:
            match = SOURCE_VERSION.fullmatch(version[1])
            if match:
                key = tuple(int(n) for n in re.split(r"[.-]", version[1]))
                candidates.append((key, version[1]))
    if not candidates:
        raise ValueError("Ubuntu 源码索引中没有 6.8 GA linux 源包")
    return max(candidates)[1]


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def validate_inventory(packages, release, arch):
    image_name = f"linux-image-{release}"
    headers_name = f"linux-headers-{release}"
    if {p["name"] for p in packages} != {image_name, headers_name} or len(packages) != 2:
        raise ValueError("必须同时导出唯一的 image 与 headers 包，不能包含 linux-libc-dev")
    for package in packages:
        if package["architecture"] != arch:
            raise ValueError("Debian 包架构不匹配")
        if package.get("version") != release:
            raise ValueError("Debian 包版本与内核版本不匹配")
        dependencies = package.get("depends", "")
        if package["name"] == image_name:
            required_dependencies = ("kmod", "linux-base", "initramfs-tools")
        else:
            required_dependencies = ("make", "gcc-13", "libc6-dev", "libelf-dev", "libssl-dev")
        dependency_names = set(re.findall(r"(?:^|[,|])\s*([a-z0-9][a-z0-9+.-]*)", dependencies))
        if not set(required_dependencies).issubset(dependency_names):
            raise ValueError("Debian 包缺少 APT 安装依赖声明")
        names = package["files"]
        if package["name"] == image_name:
            if f"boot/vmlinuz-{release}" not in names:
                raise ValueError("image 包缺少目标内核镜像")
            module = re.compile(rf"(?:usr/)?lib/modules/{re.escape(release)}/.*tcp_bbr\.ko(?:\.(?:gz|xz|zst))?")
            if not any(module.fullmatch(name) for name in names):
                raise ValueError("image 包缺少目标版本 BBR 模块")
        else:
            prefix = f"usr/src/linux-headers-{release}/"
            for required in ("Makefile", "include/generated/autoconf.h"):
                if prefix + required not in names:
                    raise ValueError(f"headers 包缺少 {required}")


def inspect_package(path):
    fields = subprocess.check_output(
        ["dpkg-deb", "--show", "--showformat=${Package}\n${Version}\n${Architecture}\n${Depends}\n", str(path)],
        text=True,
    ).splitlines()
    process = subprocess.Popen(["dpkg-deb", "--fsys-tarfile", str(path)], stdout=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
            names = [member.name.removeprefix("./").rstrip("/") for member in archive]
    finally:
        process.stdout.close()
        result = process.wait()
    if result:
        raise ValueError(f"无法读取 Debian 包：{path.name}")
    return dict(name=fields[0], version=fields[1], architecture=fields[2],
                depends=fields[3] if len(fields) > 3 else "", files=names,
                filename=path.name, sha256=digest(path))


def check_packages(root, release, arch):
    packages = [inspect_package(path) for path in sorted((root / "packages").glob("*.deb"))]
    validate_inventory(packages, release, arch)
    for package in packages:
        del package["files"]
    (root / "provenance" / "packages.json").write_text(
        json.dumps(packages, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def manifest(root):
    env = os.environ
    commits = [line.strip() for line in (root / "provenance" / "patches.list").read_text().splitlines()
               if line.strip() and not line.startswith("#")]
    result = {
        "schema": 1,
        "target": env["TARGET"],
        "target_system": "ubuntu-24.04",
        "architecture": env["TARGET_ARCH"],
        "project_release": env["PROJECT_RELEASE"],
        "build_id": env["BUILD_ID"],
        "source": {
            "package": "linux",
            "version": (root / "source-version").read_text().strip(),
            "selection": env["SOURCE_SELECTION"],
            "checksums": "provenance/source-sha256.txt",
            "authentication": "Ubuntu signed APT source index and source archive hashes",
        },
        "kernel_release": (root / "kernel-release").read_text().strip(),
        "version_format": "original-version-suffix-version",
        "original_version": (root / "source-version").read_text().strip(),
        "suffix_version": f"bbrv3-{env['PROJECT_RELEASE']}",
        "package_version": (root / "package-version").read_text().strip(),
        "builder": {"image_id": env["BUILDER_ID"], "base": env["BASE_IMAGE"], "userspace_base": env["BASE_IMAGE"],
                    "userspace": "Ubuntu 24.04", "packages": "provenance/build-packages.tsv"},
        "patches": {"repository": "https://github.com/xanmod/linux.git", "commits": commits,
                    "checksums": "provenance/patch-sha256.txt", "status": "provenance/patch-status.tsv",
                    "local_fixes": [json.loads(path.read_text(encoding="utf-8")) for path in sorted(
                        (root / "provenance/local-fixes").glob("*.json"))]},
        "config_sha256": digest(root / "config" / "kernel.config"),
        "packages": json.loads((root / "provenance" / "packages.json").read_text()),
        "headers_external_module_check": "passed",
        "boot_test": "not-performed",
        "bbr_runtime_test": "not-performed",
    }
    (root / "manifest.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main():
    command, *args = sys.argv[1:]
    if command == "select-version" and len(args) == 1:
        print(select_version(Path(args[0]).read_text(encoding="utf-8")))
    elif command == "kernel-version" and len(args) == 2:
        print(kernel_version(*args))
    elif command == "normalize-makefile" and len(args) == 2:
        normalize_makefile(Path(args[0]), Path(args[1]))
    elif command == "prepare-package" and len(args) == 4:
        prepare_package(Path(args[0]), Path(args[1]), args[2], args[3])
    elif command == "check-packages" and len(args) == 3:
        check_packages(Path(args[0]), args[1], args[2])
    elif command == "manifest" and len(args) == 1:
        manifest(Path(args[0]))
    else:
        raise ValueError("metadata.py 参数错误")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError, tarfile.TarError) as error:
        print(f"错误：{error}", file=sys.stderr)
        sys.exit(1)
