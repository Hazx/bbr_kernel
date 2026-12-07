#!/usr/bin/env python3
"""应用固定补丁，并对已知 ECN 插入位置差异作受约束的移植。"""
import ast
import difflib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

ECN_COMMIT = "fa451b93f15250d724945470e8cd131b6dbf26a9"
ECT_COMMIT = "dc9d84f1c22f6127961c639f4a438a0eae3de155"
HEADER_PATH = "include/net/tcp.h"
ECN_FILES = {HEADER_PATH, "include/uapi/linux/rtnetlink.h", "net/ipv4/tcp_minisocks.c", "net/ipv4/tcp_output.c"}
ECT_FILES = {HEADER_PATH, "net/ipv4/tcp_bbr.c", "net/ipv4/tcp_output.c"}
ECN_HELPER = """static inline void tcp_set_ecn_low_from_dst(struct sock *sk,
                                          const struct dst_entry *dst)
{
\tstruct tcp_sock *tp = tcp_sk(sk);

\tif (dst_feature(dst, RTAX_FEATURE_ECN_LOW))
\t\ttp->ecn_flags |= TCP_ECN_LOW;
}
"""


def git(*arguments, data=None, check=True):
    result = subprocess.run(["git", *arguments], input=data, text=True, encoding="utf-8",
                            errors="replace", capture_output=True)
    if check and result.returncode:
        raise ValueError(result.stderr.strip() or result.stdout.strip() or "Git 操作失败")
    return result


def compact(text):
    return re.sub(r"\s+", "", text)


def flag_value(expression, symbols):
    expression = re.split(r"/\*|//", expression, maxsplit=1)[0].strip()
    expression = re.sub(r"\b(0[xX][0-9a-fA-F]+|[0-9]+)[uUlL]+\b", r"\1", expression)

    def evaluate(node):
        if isinstance(node, ast.Constant) and type(node.value) is int:
            return node.value
        if isinstance(node, ast.Name) and node.id in symbols:
            return symbols[node.id]
        if isinstance(node, ast.BinOp):
            left, right = evaluate(node.left), evaluate(node.right)
            if isinstance(node.op, ast.BitOr):
                return left | right
            if isinstance(node.op, ast.BitAnd):
                return left & right
            if isinstance(node.op, ast.BitXor):
                return left ^ right
            if isinstance(node.op, (ast.LShift, ast.RShift)) and 0 <= right <= 7:
                return left << right if isinstance(node.op, ast.LShift) else left >> right
        raise ValueError("不能确认现有 TCP ECN 标志表达式，停止自动移植")

    try:
        value = evaluate(ast.parse(expression, mode="eval").body)
    except SyntaxError as error:
        raise ValueError("不能解析现有 TCP ECN 标志") from error
    if not 0 <= value <= 255:
        raise ValueError("TCP ECN 标志超出已知 u8 范围")
    return value


def ecn_definitions(text, linux_tcp):
    if not re.search(r"\bu8\s+ecn_flags\s*;", linux_tcp):
        raise ValueError("无法确认 tcp_sock.ecn_flags 的 u8 类型")
    symbols = {}
    definitions = list(re.finditer(r"^#define[ \t]+(TCP_ECN_[A-Z0-9_]+)[ \t]+([^\n]+)$", text, re.M))
    for definition in definitions:
        name = definition[1]
        if name in symbols:
            raise ValueError(f"重复的 ECN 标志：{name}")
        symbols[name] = flag_value(definition[2], symbols)
    for name, value in {"TCP_ECN_OK": 1, "TCP_ECN_QUEUE_CWR": 2, "TCP_ECN_DEMAND_CWR": 4, "TCP_ECN_SEEN": 8}.items():
        if symbols.get(name) != value:
            raise ValueError(f"现有 {name} 不符合已知 6.8 接口")
    return symbols, definitions


def select_flag(symbols, flag, preferred):
    used = 0
    for name, value in symbols.items():
        if name != flag:
            used |= value
    if flag in symbols:
        bit = symbols[flag]
        if bit == 0 or bit & (bit - 1) or bit & used:
            raise ValueError(f"现有 {flag} 与其他标志冲突")
    else:
        bit = next((candidate for candidate in (preferred, 16, 32, 64, 128) if not candidate & used), None)
        if bit is None:
            raise ValueError("TCP ECN 没有可用的独立标志位")
    return bit


def rebase_header(text, linux_tcp, added_text):
    # 固定提交的头文件部分只能包含这个标志与这个函数，不能丢弃其他修改。
    expected = "#define TCP_ECN_LOW 16\n" + ECN_HELPER
    if compact(added_text) != compact(expected):
        raise ValueError("已知 ECN 补丁内容发生变化，拒绝自动改写")
    symbols, definitions = ecn_definitions(text, linux_tcp)
    bit = select_flag(symbols, "TCP_ECN_LOW", 16)
    matches = list(re.finditer(r"\bstatic\s+inline\s+void\s+tcp_set_ecn_low_from_dst\s*\([^)]*\)\s*\{[^}]*\}", text, re.S))
    if "tcp_set_ecn_low_from_dst" in text:
        if len(matches) != 1 or compact(matches[0][0]) != compact(ECN_HELPER):
            raise ValueError("现有 ECN helper 与固定补丁语义不同")
    if "TCP_ECN_LOW" not in symbols:
        anchor = next(definition for definition in definitions if definition[1] == "TCP_ECN_SEEN")
        end = anchor.end()
        if end < len(text) and text[end] == "\n":
            end += 1
        # 保持上游宏的格式及定义区布局，让后续 PERMANENT 补丁保持可直接应用。
        text = text[:end] + f"#define\tTCP_ECN_LOW\t\t{bit}\n" + text[end:]
    if not matches:
        # Noble 已移动 fast-path 函数，按唯一声明插入，不占用后续补丁的标志区。
        anchors = list(re.finditer(r"^u32 tcp_delack_max\(const struct sock \*sk\);$", text, re.M))
        if len(anchors) != 1:
            raise ValueError("无法唯一确定 ECN helper 的插入位置")
        end = anchors[0].start()
        text = text[:end] + ECN_HELPER + "\n" + text[end:]
    return text, bit


def rebase_permanent_header(text, linux_tcp, added_text):
    if compact(added_text) != compact("#define TCP_ECN_ECT_PERMANENT 32"):
        raise ValueError("已知重传 ECN 补丁内容发生变化，拒绝自动改写")
    symbols, definitions = ecn_definitions(text, linux_tcp)
    if "TCP_ECN_LOW" not in symbols:
        raise ValueError("缺少前序补丁的 TCP_ECN_LOW 定义")
    select_flag(symbols, "TCP_ECN_LOW", 16)
    bit = select_flag(symbols, "TCP_ECN_ECT_PERMANENT", 32)
    if "TCP_ECN_ECT_PERMANENT" not in symbols:
        anchor = next(definition for definition in definitions if definition[1] == "TCP_ECN_LOW")
        end = anchor.end()
        if end < len(text) and text[end] == "\n":
            end += 1
        text = text[:end] + f"#define\tTCP_ECN_ECT_PERMANENT\t{bit}\n" + text[end:]
    return text, bit


def rebased_ecn_patch(patch_text, commit=ECN_COMMIT):
    sections = re.findall(r"^diff --git .*?(?=^diff --git |\Z)", patch_text, re.M | re.S)
    paths = []
    for section in sections:
        match = re.match(r"diff --git a/(\S+) b/(\S+)\n", section)
        if not match or match[1] != match[2]:
            raise ValueError("ECN 补丁文件路径异常")
        paths.append(match[1])
    expected_files = ECN_FILES if commit == ECN_COMMIT else ECT_FILES
    if len(paths) != len(expected_files) or set(paths) != expected_files:
        raise ValueError("ECN 补丁文件集合发生变化")
    header_index = paths.index(HEADER_PATH)
    header_patch = sections[header_index]
    if any(line.startswith("-") and not line.startswith("---") for line in header_patch.splitlines()):
        raise ValueError("ECN 头文件补丁包含非预期删除操作")
    added = "\n".join(line[1:] for line in header_patch.splitlines()
                      if line.startswith("+") and not line.startswith("+++"))
    before = Path(HEADER_PATH).read_text(encoding="utf-8")
    rebase = rebase_header if commit == ECN_COMMIT else rebase_permanent_header
    after, bit = rebase(before, Path("include/linux/tcp.h").read_text(encoding="utf-8"), added)
    if before == after:
        sections[header_index] = ""
    else:
        old_hash = git("hash-object", "-w", "--stdin", data=before).stdout.strip()
        new_hash = git("hash-object", "-w", "--stdin", data=after).stdout.strip()
        difference = "".join(difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                             fromfile=f"a/{HEADER_PATH}", tofile=f"b/{HEADER_PATH}"))
        sections[header_index] = (f"diff --git a/{HEADER_PATH} b/{HEADER_PATH}\n"
                                  f"index {old_hash}..{new_hash} 100644\n" + difference)
    return "".join(sections), bit


def save_diagnostics(out, commit, patch_file, reason):
    directory = out / "logs/patch-conflicts" / commit
    directory.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(patch_file, directory / "input.patch")
    (directory / "error.txt").write_text(reason + "\n", encoding="utf-8")
    unmerged = git("-c", "core.quotePath=false", "ls-files", "-u", check=False).stdout
    for name, args in {"unmerged-index.txt": ("ls-files", "-u"),
                       "status.txt": ("status", "--porcelain"), "conflict.diff": ("diff", "--cc")}.items():
        (directory / name).write_text(git(*args, check=False).stdout, encoding="utf-8")
    paths = {line.split("\t", 1)[1] for line in unmerged.splitlines() if "\t" in line}
    if commit in (ECN_COMMIT, ECT_COMMIT):
        paths.add(HEADER_PATH)
    for name in paths:
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts:
            continue
        destination = directory / "conflicts" / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if relative.is_file():
            shutil.copyfile(relative, str(destination) + ".merged")
        for number, label in ((1, "base"), (2, "ours"), (3, "theirs")):
            result = subprocess.run(["git", "show", f":{number}:{name}"], capture_output=True)
            if result.returncode == 0:
                Path(str(destination) + "." + label).write_bytes(result.stdout)
    print(f"补丁诊断已保存：logs/patch-conflicts/{commit}/", file=sys.stderr)


def apply_one(commit, patch_file, out):
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("补丁 commit 不合法")
    provenance = out / "provenance"
    provenance.mkdir(parents=True, exist_ok=True)
    try:
        if git("ls-files", "-u").stdout:
            raise ValueError("源码存在未合并文件，不能继续应用补丁")
        # 两个 ECN 提交即使能直接应用，也必须先确认两个标志位互不重叠。
        known = commit in (ECN_COMMIT, ECT_COMMIT)
        if known:
            content, bit = rebased_ecn_patch(patch_file.read_text(encoding="utf-8"), commit)
        if git("apply", "--reverse", "--check", str(patch_file), check=False).returncode == 0:
            state = "already-present"
        else:
            effective = patch_file
            state = "applied"
            if known:
                flag, preferred = ("TCP_ECN_LOW", 16) if commit == ECN_COMMIT else ("TCP_ECN_ECT_PERMANENT", 32)
                # 原补丁能直接应用且标志位未占用时保留原始补丁。
                clean = git("apply", "--check", "--index", str(patch_file), check=False).returncode == 0
                if not clean or bit != preferred:
                    directory = provenance / "rebased-patches"
                    directory.mkdir(exist_ok=True)
                    effective = directory / f"{commit}.patch"
                    effective.write_text(content, encoding="utf-8", newline="\n")
                    (directory / f"{commit}.json").write_text(json.dumps({
                        "commit": commit, "header": HEADER_PATH, flag.lower() + "_bit": bit,
                        "reason": "Preserve target ECN definitions and adjacent TCP helpers",
                    }, indent=2) + "\n", encoding="utf-8")
                    state = "applied-rebased"
                    print(f"适配 ECN 头文件，{flag}={bit}")
            if git("apply", "--reverse", "--check", str(effective), check=False).returncode == 0:
                state = "already-present"
            else:
                result = git("apply", "--3way", "--index", str(effective), check=False)
                print(result.stdout, end="")
                print(result.stderr, end="", file=sys.stderr)
                if result.returncode:
                    raise ValueError(f"补丁冲突：{commit}")
        with (provenance / "patch-status.tsv").open("a", encoding="utf-8") as stream:
            stream.write(f"{commit}\t{state}\n")
    except (ValueError, OSError) as error:
        save_diagnostics(out, commit, patch_file, str(error))
        raise


if __name__ == "__main__":
    try:
        if len(sys.argv) != 5 or sys.argv[1] != "apply":
            raise ValueError("用法：patches.py apply COMMIT PATCH OUT")
        apply_one(sys.argv[2], Path(sys.argv[3]).resolve(), Path(sys.argv[4]).resolve())
    except (ValueError, OSError) as error:
        print(f"错误：{error}", file=sys.stderr)
        sys.exit(1)
