"""用本地小型 Git 仓库复现头文件的新增代码冲突，不下载内核。"""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
ECN_COMMIT = "fa451b93f15250d724945470e8cd131b6dbf26a9"
ECT_COMMIT = "dc9d84f1c22f6127961c639f4a438a0eae3de155"
HELPER = """static inline void tcp_set_ecn_low_from_dst(struct sock *sk,
                                          const struct dst_entry *dst)
{
\tstruct tcp_sock *tp = tcp_sk(sk);

\tif (dst_feature(dst, RTAX_FEATURE_ECN_LOW))
\t\ttp->ecn_flags |= TCP_ECN_LOW;
}

"""
HEADER = """#include <linux/tcp.h>
#include <net/dst.h>
#define TCP_ECN_OK 1
#define TCP_ECN_QUEUE_CWR 2
#define TCP_ECN_DEMAND_CWR 4
#define TCP_ECN_SEEN 8

enum tcp_tw_status { TCP_TW_SUCCESS = 0 };

static inline void tcp_fast_path_check(struct sock *sk)
{
\ttcp_fast_path_on(tcp_sk(sk));
}

u32 tcp_delack_max(const struct sock *sk);
"""
UBUNTU_HELPER = """static inline u32 ubuntu_tcp_timeout(const struct sock *sk)
{
\treturn inet_csk(sk)->icsk_rto_min;
}

"""


class PatchTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / ".tmp"
        scratch.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.out = self.root / "output"
        self.out.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@localhost")
        self.git("config", "core.autocrlf", "false")
        self.files = {
            "include/net/tcp.h": HEADER,
            "include/linux/tcp.h": "struct tcp_sock { u8 ecn_flags; };\n",
            "include/uapi/linux/rtnetlink.h": "#define RTAX_FEATURE_TCP_USEC_TS 16\n",
            "net/ipv4/tcp_minisocks.c": "void tcp_ca_openreq_child(struct sock *sk, const struct dst_entry *dst)\n{\n\tkeep_existing_child(sk);\n}\n",
            "net/ipv4/tcp_output.c": "void tcp_ecn_send_syn(struct sock *sk)\n{\n\tkeep_existing_syn(sk);\n}\n",
        }
        for name, text in self.files.items():
            self.write(name, text)
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()
        patched = HEADER.replace("#define TCP_ECN_SEEN 8\n", "#define TCP_ECN_SEEN 8\n#define\tTCP_ECN_LOW\t\t16\n")
        patched = patched.replace("u32 tcp_delack_max", HELPER + "u32 tcp_delack_max")
        self.write("include/net/tcp.h", patched)
        self.write("include/uapi/linux/rtnetlink.h", self.files["include/uapi/linux/rtnetlink.h"] + "#define RTAX_FEATURE_ECN_LOW 32\n")
        for name in ("net/ipv4/tcp_minisocks.c", "net/ipv4/tcp_output.c"):
            original = self.files[name]
            self.write(name, original.replace("\tkeep_existing_", "\ttcp_set_ecn_low_from_dst(sk, dst);\n\tkeep_existing_"))
        self.git("add", ".")
        self.git("commit", "-qm", "ECN low additions")
        self.upstream = self.git("rev-parse", "HEAD").stdout.strip()
        self.patch = self.root / "ecn.patch"
        self.patch.write_text(self.git("diff", "--binary", "--full-index", self.base, "HEAD").stdout,
                              encoding="utf-8", newline="\n")
        self.git("checkout", "-q", "-B", "ubuntu", self.base)
        self.ubuntu_header = HEADER.replace("u32 tcp_delack_max", UBUNTU_HELPER + "u32 tcp_delack_max")
        self.write("include/net/tcp.h", self.ubuntu_header)
        self.git("add", ".")
        self.git("commit", "-qm", "Ubuntu adjacent helper")

    def tearDown(self):
        self.temp.cleanup()

    def write(self, name, text):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def git(self, *args, check=True):
        env = os.environ.copy()
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
            env.pop(key, None)
        return subprocess.run(["git", "-C", str(self.source), *args], capture_output=True, text=True,
                              encoding="utf-8", check=check, env=env)

    def apply(self, commit=ECN_COMMIT, patch=None):
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        return subprocess.run([sys.executable, str(ROOT / "scripts/patches.py"), "apply", commit,
                               str(patch or self.patch), str(self.out)], cwd=self.source, capture_output=True,
                              text=True, encoding="utf-8", env=env)

    def prepare_ect_patch(self):
        """重现实际链：先插入 LOW/helper，再在同一区域加入 PERMANENT。"""
        self.git("checkout", "-q", "-B", "upstream-ect", self.upstream)
        # 这两个函数片段取自用户导出的 dc9d84f1 输入补丁上下文。
        bbr = """static void bbr_init(struct sock *sk)
{
\tbbr->plb.pause_until = 0;

\ttp->fast_ack_mode = bbr_fast_ack_mode ? 1 : 0;
}
"""
        output = """static void tcp_ecn_send(struct sock *sk, struct sk_buff *skb)
{
\t\t\t\tth->cwr = 1;
\t\t\t\tskb_shinfo(skb)->gso_type |= SKB_GSO_TCP_ECN;
\t\t\t}
\t\t} else if (!tcp_ca_needs_ecn(sk)) {
\t\t\t/* ACK or retransmitted segment: clear ECT|CE */
\t\t\tINET_ECN_dontxmit(sk);
\t\t}
}
"""
        self.write("net/ipv4/tcp_bbr.c", bbr)
        output_before = (self.source / "net/ipv4/tcp_output.c").read_text() + "\n" + output
        self.write("net/ipv4/tcp_output.c", output_before)
        self.git("add", ".")
        self.git("commit", "-qm", "BBRv3 init and ECN context")
        parent = self.git("rev-parse", "HEAD").stdout.strip()
        header = (self.source / "include/net/tcp.h").read_text()
        self.write("include/net/tcp.h", header.replace("#define\tTCP_ECN_LOW\t\t16\n",
                   "#define\tTCP_ECN_LOW\t\t16\n#define\tTCP_ECN_ECT_PERMANENT\t32\n"))
        self.write("net/ipv4/tcp_bbr.c", bbr.replace("\ttp->fast_ack_mode = bbr_fast_ack_mode ? 1 : 0;\n",
                   "\ttp->fast_ack_mode = bbr_fast_ack_mode ? 1 : 0;\n\n\tif (bbr_can_use_ecn(sk))\n\t\ttp->ecn_flags |= TCP_ECN_ECT_PERMANENT;\n"))
        self.write("net/ipv4/tcp_output.c", output_before.replace("} else if (!tcp_ca_needs_ecn(sk)) {",
                   "} else if (!(tp->ecn_flags & TCP_ECN_ECT_PERMANENT) &&\n\t\t\t!tcp_ca_needs_ecn(sk)) {"))
        self.git("add", ".")
        self.git("commit", "-qm", "ECN on retransmits")
        patch = self.root / "ect.patch"
        patch.write_text(self.git("diff", "--binary", "--full-index", parent, "HEAD").stdout,
                         encoding="utf-8", newline="\n")
        self.git("checkout", "-q", "ubuntu")
        # 只补齐后续修改所需的两个函数，模拟第 16 条 BBRv3 主体补丁。
        self.write("net/ipv4/tcp_bbr.c", bbr)
        self.write("net/ipv4/tcp_output.c", self.files["net/ipv4/tcp_output.c"] + "\n" + output)
        self.git("add", ".")
        self.git("commit", "-qm", "Target BBRv3 context")
        return patch

    def test_original_three_way_patch_reproduces_header_conflict(self):
        result = self.git("apply", "--3way", "--index", str(self.patch), check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("include/net/tcp.h", self.git("diff", "--name-only", "--diff-filter=U").stdout)
        self.assertIn("<<<<<<<", (self.source / "include/net/tcp.h").read_text())

    def test_ecn_rebase_preserves_ubuntu_code_and_all_other_patch_files(self):
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = (self.source / "include/net/tcp.h").read_text()
        self.assertIn(UBUNTU_HELPER, text)
        self.assertIn(HELPER, text)
        self.assertRegex(text, r"#define\s+TCP_ECN_LOW\s+16\b")
        self.assertNotIn("<<<<<<<", text)
        self.assertEqual(self.git("diff", "--name-only", "--diff-filter=U").stdout, "")
        self.assertEqual(self.git("diff", "--cached", "--check").returncode, 0)
        for name in ("net/ipv4/tcp_minisocks.c", "net/ipv4/tcp_output.c"):
            self.assertIn("tcp_set_ecn_low_from_dst(sk, dst);", (self.source / name).read_text())
        self.assertIn("RTAX_FEATURE_ECN_LOW", (self.source / "include/uapi/linux/rtnetlink.h").read_text())
        self.assertIn("applied-rebased", (self.out / "provenance/patch-status.tsv").read_text())

    def test_existing_ecn_bit_is_preserved_and_free_bit_is_used(self):
        self.write("include/net/tcp.h", self.ubuntu_header.replace("#define TCP_ECN_SEEN 8\n",
                   "#define TCP_ECN_SEEN 8\n#define TCP_ECN_ECT_PERMANENT (1U << 4)\n"))
        self.git("add", ".")
        self.git("commit", "-qm", "Existing private ECN bit")
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = (self.source / "include/net/tcp.h").read_text()
        self.assertIn("#define TCP_ECN_ECT_PERMANENT (1U << 4)", text)
        self.assertRegex(text, r"#define\s+TCP_ECN_LOW\s+32\b")

    def test_unknown_patch_conflict_is_stopped_and_diagnostics_are_exported(self):
        result = self.apply("0" * 40)
        self.assertNotEqual(result.returncode, 0)
        diagnostic = self.out / "logs/patch-conflicts" / ("0" * 40)
        self.assertTrue((diagnostic / "conflicts/include/net/tcp.h.merged").is_file())
        self.assertTrue((diagnostic / "conflicts/include/net/tcp.h.ours").is_file())
        self.assertTrue((diagnostic / "input.patch").is_file())

    def test_unexpected_ecn_patch_body_is_not_silently_rewritten(self):
        content = self.patch.read_text().replace("|= TCP_ECN_LOW;", "^= TCP_ECN_LOW;")
        self.patch.write_text(content, encoding="utf-8", newline="\n")
        result = self.apply()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.source / "include/net/tcp.h").read_text(), self.ubuntu_header)

    def test_reapplying_ecn_patch_is_idempotent(self):
        first = self.apply()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        before = (self.source / "include/net/tcp.h").read_text()
        second = self.apply()
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual((self.source / "include/net/tcp.h").read_text(), before)

    def test_relocated_fast_path_helper_is_not_moved_back(self):
        fast_path = "static inline void tcp_fast_path_check(struct sock *sk)\n{\n\ttcp_fast_path_on(tcp_sk(sk));\n}\n\n"
        moved = self.ubuntu_header.replace(fast_path, "") + "\n" + fast_path
        self.write("include/net/tcp.h", moved)
        self.git("add", ".")
        self.git("commit", "-qm", "Relocated TCP helper")
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = (self.source / "include/net/tcp.h").read_text()
        self.assertTrue(text.endswith(fast_path))
        self.assertEqual(text.count("void tcp_fast_path_check"), 1)
        self.assertIn(UBUNTU_HELPER, text)
        self.assertIn(HELPER, text)

    def test_unknown_flag_expression_fails_without_overwriting_header(self):
        text = self.ubuntu_header.replace("#define TCP_ECN_SEEN 8\n", "#define TCP_ECN_SEEN 8\n#define TCP_ECN_NEW BIT(5)\n")
        self.write("include/net/tcp.h", text)
        self.git("add", ".")
        self.git("commit", "-qm", "Unknown flag expression")
        result = self.apply()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.source / "include/net/tcp.h").read_text(), text)

    def test_partial_existing_low_flag_is_defined_before_new_helper(self):
        text = self.ubuntu_header.replace("#define TCP_ECN_SEEN 8\n", "#define TCP_ECN_SEEN 8\n#define TCP_ECN_LOW 16\n")
        self.write("include/net/tcp.h", text)
        self.git("add", ".")
        self.git("commit", "-qm", "Existing LOW flag without helper")
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = (self.source / "include/net/tcp.h").read_text()
        self.assertEqual(text.count("#define TCP_ECN_LOW"), 1)
        self.assertLess(text.index("#define TCP_ECN_LOW"), text.index("void tcp_set_ecn_low_from_dst"))

    def test_ecn_then_retransmit_patch_preserves_both_flags_and_helper(self):
        patch = self.prepare_ect_patch()
        first = self.apply()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        # 修正前序 helper 的位置后，常规后续补丁应能原样直接应用。
        self.assertEqual(self.git("apply", "--check", "--index", str(patch), check=False).returncode, 0)
        second = self.apply(ECT_COMMIT, patch)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        header = (self.source / "include/net/tcp.h").read_text()
        self.assertRegex(header, r"#define\s+TCP_ECN_LOW\s+16\b")
        self.assertRegex(header, r"#define\s+TCP_ECN_ECT_PERMANENT\s+32\b")
        self.assertEqual(header.count("void tcp_set_ecn_low_from_dst"), 1)
        self.assertGreater(header.index("void tcp_set_ecn_low_from_dst"), header.index("enum tcp_tw_status"))
        self.assertIn(UBUNTU_HELPER, header)
        self.assertNotIn("<<<<<<<", header)
        self.assertIn("bbr_can_use_ecn(sk)", (self.source / "net/ipv4/tcp_bbr.c").read_text())
        self.assertIn("!(tp->ecn_flags & TCP_ECN_ECT_PERMANENT)",
                      (self.source / "net/ipv4/tcp_output.c").read_text())
        self.assertEqual(self.git("diff", "--cached", "--check").returncode, 0)

    def check_occupied_bit_chain(self, occupied, low):
        patch = self.prepare_ect_patch()
        text = (self.source / "include/net/tcp.h").read_text().replace("#define TCP_ECN_SEEN 8\n",
                f"#define TCP_ECN_SEEN 8\n#define TCP_ECN_TARGET_PRIVATE {occupied}\n")
        self.write("include/net/tcp.h", text)
        self.git("add", ".")
        self.git("commit", "-qm", "Target ECN private bit")
        for commit, source in ((ECN_COMMIT, self.patch), (ECT_COMMIT, patch)):
            result = self.apply(commit, source)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        header = (self.source / "include/net/tcp.h").read_text()
        self.assertIn(f"#define TCP_ECN_TARGET_PRIVATE {occupied}", header)
        self.assertRegex(header, rf"#define\s+TCP_ECN_LOW\s+{low}\b")
        self.assertRegex(header, r"#define\s+TCP_ECN_ECT_PERMANENT\s+64\b")
        self.assertEqual(self.git("diff", "--cached", "--check").returncode, 0)

    def test_retransmit_avoids_bit_used_by_target(self):
        self.check_occupied_bit_chain(32, 16)

    def test_retransmit_avoids_reassigned_low_bit(self):
        self.check_occupied_bit_chain(16, 32)

    def test_retransmit_unknown_header_addition_is_rejected(self):
        patch = self.prepare_ect_patch()
        first = self.apply()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        before = (self.source / "include/net/tcp.h").read_text()
        patch.write_text(patch.read_text().replace("TCP_ECN_ECT_PERMANENT\t32", "TCP_ECN_ECT_PERMANENT\t64"),
                         encoding="utf-8", newline="\n")
        result = self.apply(ECT_COMMIT, patch)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.source / "include/net/tcp.h").read_text(), before)

    def test_retransmit_reapplying_is_idempotent(self):
        patch = self.prepare_ect_patch()
        for commit, source in ((ECN_COMMIT, self.patch), (ECT_COMMIT, patch)):
            result = self.apply(commit, source)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        before = (self.source / "include/net/tcp.h").read_text()
        result = self.apply(ECT_COMMIT, patch)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.source / "include/net/tcp.h").read_text(), before)


if __name__ == "__main__":
    unittest.main()
