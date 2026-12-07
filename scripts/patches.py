#!/usr/bin/env python3
"""应用固定补丁、受约束的 ECN 移植及已审核的本地维护修复。"""
import ast
import difflib
import hashlib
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
SSTHRESH_FIX = "bbrv3-snd-ssthresh-write-once"
SSTHRESH_UPSTREAM = "fd571afb05ebaeac5d8f09460a0640d4cf6755f8"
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


def c_code(text):
    """屏蔽注释和字面量，保留偏移与换行，避免将说明文字识别为代码。"""
    pattern = r'/\*.*?\*/|//[^\n]*|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\''
    return re.sub(pattern, lambda match: re.sub(r"[^\n]", " ", match[0]), text, flags=re.S)


def c_function(code, name):
    matches = list(re.finditer(rf"\bvoid\s+{name}\s*\([^;{{}}]*\)\s*\{{", code))
    if len(matches) != 1:
        raise ValueError(f"无法唯一识别 {name} 函数")
    start = matches[0].end() - 1
    depth = 0
    for end in range(start, len(code)):
        if code[end] == "{":
            depth += 1
        elif code[end] == "}":
            depth -= 1
            if depth == 0:
                return start, end + 1
    raise ValueError(f"{name} 函数边界不完整")


def ssthresh_changes(text):
    code = c_code(text)
    if len(re.findall(r"^\s*#\s*define\s+BBR_VERSION\s+3\s*$", code, re.M)) != 1:
        raise ValueError("维护修复仅适用于已确认的 BBRv3 实现")
    targets = (
        ("bbr_check_drain", r"\btcp_sk\s*\(\s*sk\s*\)\s*->\s*snd_ssthresh",
         r"bbr_inflight\s*\(\s*sk\s*,\s*bbr_max_bw\s*\(\s*sk\s*\)\s*,\s*BBR_UNIT\s*\)",
         "WRITE_ONCE(tcp_sk(sk)->snd_ssthresh,\n{indent}\t   bbr_inflight(sk, bbr_max_bw(sk), BBR_UNIT));"),
        ("bbr_init", r"\btp\s*->\s*snd_ssthresh", r"TCP_INFINITE_SSTHRESH",
         "WRITE_ONCE(tp->snd_ssthresh, TCP_INFINITE_SSTHRESH);"),
    )
    edits, states = [], {}
    for name, field, value, replacement in targets:
        start, end = c_function(code, name)
        body = code[start:end]
        if len(re.findall(r"\bsnd_ssthresh\b", body)) != 1:
            raise ValueError(f"{name} 中 snd_ssthresh 的使用不符合已审核形式")
        old = list(re.finditer(field + r"\s*=\s*" + value + r"\s*;", body))
        fixed = list(re.finditer(r"\bWRITE_ONCE\s*\(\s*" + field + r"\s*,\s*" + value + r"\s*\)\s*;", body))
        if len(old) == 1 and not fixed:
            first, last = start + old[0].start(), start + old[0].end()
            indent = re.match(r"[ \t]*", text[text.rfind("\n", 0, first) + 1:first])[0]
            edits.append((first, last, replacement.format(indent=indent)))
            states[name] = "applied"
        elif len(fixed) == 1 and not old:
            states[name] = "already-present"
        else:
            raise ValueError(f"{name} 的 snd_ssthresh 写入发生未知变化，停止修复")
    # 两个函数全部核对完才生成结果，未知第二处不会留下第一处的部分修改。
    for first, last, replacement in sorted(edits, reverse=True):
        text = text[:first] + replacement + text[last:]
    return text, states


def apply_local_fix(fix, out):
    if fix != SSTHRESH_FIX:
        raise ValueError(f"不支持的本地维护修复：{fix}")
    path = Path("net/ipv4/tcp_bbr.c")
    try:
        if git("ls-files", "-u").stdout:
            raise ValueError("源码存在未合并文件，不能执行维护修复")
        git("ls-files", "--error-unmatch", "--", str(path))
        if git("diff", "--quiet", "--", str(path), check=False).returncode:
            raise ValueError("BBR 源码有未暂存修改，停止维护修复")
        raw = path.read_bytes()
        if b"\r" in raw:
            raise ValueError("BBR 源码行尾异常")
        before = raw.decode("utf-8")
        after, states = ssthresh_changes(before)
        after_hash = hashlib.sha256(after.encode()).hexdigest()
        directory = out / "provenance/local-fixes"
        directory.mkdir(parents=True, exist_ok=True)
        record_file = directory / f"{fix}.json"
        patch_file = directory / f"{fix}.patch"
        if record_file.exists():
            record = json.loads(record_file.read_text(encoding="utf-8"))
            if (before == after and record.get("after_sha256") == after_hash
                    and record.get("upstream_commit") == SSTHRESH_UPSTREAM
                    and patch_file.is_file()
                    and record.get("patch_sha256") == hashlib.sha256(patch_file.read_bytes()).hexdigest()):
                print(f"维护修复已核验，保留原追溯记录：{fix}")
                return
            raise ValueError("已有维护记录与当前源码或补丁不一致")
        delta = ""
        if before != after:
            old_hash = git("hash-object", "-w", "--stdin", data=before).stdout.strip()
            new_hash = git("hash-object", "-w", "--stdin", data=after).stdout.strip()
            delta = (f"diff --git a/{path.as_posix()} b/{path.as_posix()}\n"
                     f"index {old_hash}..{new_hash} 100644\n" + "".join(difflib.unified_diff(
                         before.splitlines(True), after.splitlines(True),
                         fromfile=f"a/{path.as_posix()}", tofile=f"b/{path.as_posix()}")))
        patch_file.write_text(delta, encoding="utf-8", newline="\n")
        if delta:
            git("apply", "--check", "--index", str(patch_file))
            git("apply", "--index", str(patch_file))
        record = {
            "id": fix, "upstream_commit": SSTHRESH_UPSTREAM,
            "stable_reference": "d8068252f0435938ccb36e24e9c07475e5dff381",
            "path": path.as_posix(), "functions": states,
            "before_sha256": hashlib.sha256(raw).hexdigest(), "after_sha256": after_hash,
            "patch": f"provenance/local-fixes/{fix}.patch",
            "patch_sha256": hashlib.sha256(patch_file.read_bytes()).hexdigest(),
        }
        record_file.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8", newline="\n")
        print(f"维护修复完成：{fix}；{states}")
    except (ValueError, OSError) as error:
        directory = out / "logs/local-fixes" / fix
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "error.txt").write_text(str(error) + "\n", encoding="utf-8")
        if path.is_file():
            shutil.copyfile(path, directory / "tcp_bbr.c")
        (directory / "index.diff").write_text(git("diff", "--cached", "--", str(path), check=False).stdout, encoding="utf-8")
        raise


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
        if len(sys.argv) == 5 and sys.argv[1] == "apply":
            apply_one(sys.argv[2], Path(sys.argv[3]).resolve(), Path(sys.argv[4]).resolve())
        elif len(sys.argv) == 4 and sys.argv[1] == "maintain":
            apply_local_fix(sys.argv[2], Path(sys.argv[3]).resolve())
        else:
            raise ValueError("用法：patches.py apply COMMIT PATCH OUT | maintain FIX OUT")
    except (ValueError, OSError) as error:
        print(f"错误：{error}", file=sys.stderr)
        sys.exit(1)
