"""本地 Git 仓库验证两处 BBRv3 并发标注，不下载内核或启动 Docker。"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIX = "bbrv3-snd-ssthresh-write-once"
SOURCE = """#define BBR_VERSION 3
static void bbr_check_drain(struct sock *sk, const struct rate_sample *rs)
{
\tstruct bbr *bbr = inet_csk_ca(sk);

\tif (bbr->mode == BBR_STARTUP && bbr_full_bw_reached(sk)) {
\t\tbbr->mode = BBR_DRAIN;
\t\t/* Export STARTUP completion for monitoring. */
\t\ttcp_sk(sk)->snd_ssthresh =
\t\t\t\tbbr_inflight(sk, bbr_max_bw(sk), BBR_UNIT);
\t\tbbr_reset_congestion_signals(sk);
\t}
}

__bpf_kfunc static void bbr_init(struct sock *sk)
{
\tstruct tcp_sock *tp = tcp_sk(sk);
\tstruct bbr *bbr = inet_csk_ca(sk);

\tbbr->initialized = 1;
\tbbr->prior_cwnd = tp->prior_cwnd;
\ttp->snd_ssthresh = TCP_INFINITE_SSTHRESH;
\tbbr->next_rtt_delivered = tp->delivered;
}
"""
INIT_OLD = "tp->snd_ssthresh = TCP_INFINITE_SSTHRESH;"
INIT_NEW = "WRITE_ONCE(tp->snd_ssthresh, TCP_INFINITE_SSTHRESH);"
DRAIN_OLD = "tcp_sk(sk)->snd_ssthresh =\n\t\t\t\tbbr_inflight(sk, bbr_max_bw(sk), BBR_UNIT);"
DRAIN_NEW = "WRITE_ONCE(tcp_sk(sk)->snd_ssthresh,\n\t\t\t   bbr_inflight(sk, bbr_max_bw(sk), BBR_UNIT));"


class LocalFixTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / ".tmp"
        scratch.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.out = self.root / "out"
        self.file = self.source / "net/ipv4/tcp_bbr.c"
        self.file.parent.mkdir(parents=True)
        self.git("init", "-q")
        self.git("config", "core.autocrlf", "false")
        self.write(SOURCE)

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args, check=True):
        return subprocess.run(["git", *args], cwd=self.source, check=check,
                              text=True, encoding="utf-8", capture_output=True)

    def write(self, text, stage=True):
        self.file.write_text(text, encoding="utf-8", newline="\n")
        if stage:
            self.git("add", "net/ipv4/tcp_bbr.c")

    def apply(self):
        return subprocess.run([sys.executable, str(ROOT / "scripts/patches.py"), "maintain", FIX, str(self.out)],
                              cwd=self.source, env=dict(os.environ, PYTHONIOENCODING="utf-8"),
                              text=True, encoding="utf-8", capture_output=True)

    def record(self):
        return json.loads((self.out / f"provenance/local-fixes/{FIX}.json").read_text(encoding="utf-8"))

    def test_missing_annotations_are_fixed_staged_and_traced(self):
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        expected = SOURCE.replace(INIT_OLD, INIT_NEW).replace(DRAIN_OLD, DRAIN_NEW)
        self.assertEqual(self.file.read_text(), expected)
        self.assertEqual(self.git("show", ":net/ipv4/tcp_bbr.c").stdout, expected)
        record = self.record()
        self.assertEqual(set(record["functions"].values()), {"applied"})
        self.assertEqual(record["upstream_commit"], "fd571afb05ebaeac5d8f09460a0640d4cf6755f8")
        self.assertEqual(record["before_sha256"], hashlib.sha256(SOURCE.encode()).hexdigest())
        self.assertEqual(record["after_sha256"], hashlib.sha256(expected.encode()).hexdigest())
        patch = self.out / record["patch"]
        self.assertIn("+\tWRITE_ONCE", patch.read_text())
        self.assertEqual(record["patch_sha256"], hashlib.sha256(patch.read_bytes()).hexdigest())
        self.git("diff", "--cached", "--check")

    def test_existing_annotations_are_preserved(self):
        fixed = SOURCE.replace(INIT_OLD, INIT_NEW).replace(DRAIN_OLD, DRAIN_NEW)
        self.write(fixed)
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.file.read_text(), fixed)
        self.assertEqual(set(self.record()["functions"].values()), {"already-present"})
        self.assertEqual((self.out / self.record()["patch"]).read_bytes(), b"")

    def test_only_missing_init_annotation_is_added(self):
        self.write(SOURCE.replace(DRAIN_OLD, DRAIN_NEW))
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.record()["functions"], {"bbr_check_drain": "already-present", "bbr_init": "applied"})

    def test_only_missing_drain_annotation_is_added(self):
        self.write(SOURCE.replace(INIT_OLD, INIT_NEW))
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.record()["functions"], {"bbr_check_drain": "applied", "bbr_init": "already-present"})

    def test_unknown_second_expression_aborts_without_partial_edit(self):
        text = SOURCE.replace(INIT_OLD, "tp->snd_ssthresh = custom_threshold(sk);")
        self.write(text)
        result = self.apply()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.file.read_text(), text)
        self.assertFalse((self.out / f"provenance/local-fixes/{FIX}.json").exists())
        self.assertTrue((self.out / f"logs/local-fixes/{FIX}/tcp_bbr.c").is_file())

    def test_duplicate_function_is_rejected(self):
        text = SOURCE + "\nstatic void bbr_init(struct sock *sk) {}\n"
        self.write(text)
        self.assertNotEqual(self.apply().returncode, 0)
        self.assertEqual(self.file.read_text(), text)

    def test_unknown_lvalue_receiver_is_rejected(self):
        text = SOURCE.replace(INIT_OLD, INIT_OLD.replace("tp->", "other_tp->"))
        self.write(text)
        self.assertNotEqual(self.apply().returncode, 0)
        self.assertEqual(self.file.read_text(), text)

    def test_comments_and_strings_do_not_change_matching(self):
        text = SOURCE.replace("#define BBR_VERSION", '/* static void bbr_init() { } */\n#define BBR_VERSION')
        text = text.replace("\tbbr->initialized = 1;", '\ttrace("} tp->snd_ssthresh = 12; {");\n\tbbr->initialized = 1;')
        self.write(text)
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.file.read_text(), text.replace(INIT_OLD, INIT_NEW).replace(DRAIN_OLD, DRAIN_NEW))

    def test_extra_write_in_target_function_is_rejected(self):
        self.write(SOURCE.replace(INIT_OLD, INIT_OLD + "\n\ttp->snd_ssthresh = 42;"))
        self.assertNotEqual(self.apply().returncode, 0)

    def test_other_bbr_version_is_rejected(self):
        self.write(SOURCE.replace("BBR_VERSION 3", "BBR_VERSION 1"))
        self.assertNotEqual(self.apply().returncode, 0)

    def test_unstaged_changes_are_rejected(self):
        self.write(SOURCE + "\n/* untracked edit */\n", stage=False)
        self.assertNotEqual(self.apply().returncode, 0)

    def test_reapplying_preserves_source_and_first_provenance(self):
        first = self.apply()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        before, record = self.file.read_bytes(), self.record()
        second = self.apply()
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(self.record(), record)


if __name__ == "__main__":
    unittest.main()
