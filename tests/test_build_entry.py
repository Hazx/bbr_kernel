"""用假的 Docker 验证调度、导出与清理；不连接 daemon 或下载材料。"""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROXY_KEYS = tuple(f"{name}_proxy" for name in ("http", "https", "no", "all", "ftp"))
PROXY_KEYS += tuple(key.upper() for key in PROXY_KEYS)


def bash_path():
    if os.name == "nt":
        git = shutil.which("git")
        if git:
            candidate = Path(git).parents[1] / "bin/bash.exe"
            if candidate.exists():
                return str(candidate)
    return shutil.which("bash")


def posix(path):
    value = str(path).replace("\\", "/")
    if len(value) > 1 and value[1] == ":":
        value = "/" + value[0].lower() + value[2:]
    return value


FAKE_DOCKER = r'''#!/usr/bin/env bash
set -eu
printf '%s\n' "$*" >> "$FAKE_STATE/calls"
if [[ $1 == build || $1 == create ]]; then
    for key in http_proxy https_proxy no_proxy all_proxy ftp_proxy HTTP_PROXY HTTPS_PROXY NO_PROXY ALL_PROXY FTP_PROXY; do
        if [[ -v $key ]]; then printf '%s\0%s\0' "$key" "${!key}" >> "$FAKE_STATE/$1.proxy-env"; fi
    done
fi
case "$1" in
    info) exit 0;;
    image)
        if [[ $* == *io.bbrv3.recipe* ]]; then
            cat "$FAKE_STATE/recipe"
        elif [[ $* == *'{{.Id}}'* ]]; then echo sha256:fake;
        elif [[ $* == *'{{.Architecture}}'* ]]; then echo "${FAKE_IMAGE_ARCH:-amd64}";
        elif [[ ${FAKE_MISSING_IMAGE:-0} == 1 && ! -f $FAKE_STATE/recipe ]]; then exit 1;
        fi;;
    build)
        for arg in "$@"; do
            if [[ $arg == io.bbrv3.recipe=* ]]; then printf '%s\n' "${arg#*=}" > "$FAKE_STATE/recipe"; fi
        done;;
    create)
        [[ ${FAKE_CREATE_FAIL:-0} != 1 ]] || exit 1
        echo fake-container
        mkdir -p "$FAKE_STATE/out/packages" "$FAKE_STATE/out/logs"
        printf '6.8.0-100.101\n' > "$FAKE_STATE/out/source-version"
        printf 'success\n' > "$FAKE_STATE/out/STATUS"
        printf '{}\n' > "$FAKE_STATE/out/manifest.json"
        (cd "$FAKE_STATE/out"; sha256sum STATUS manifest.json source-version > SHA256SUMS)
        printf 'diagnostic\n' > "$FAKE_STATE/out/logs/build.log";;
    start) echo simulated-build; exit "${FAKE_ATTACH_EXIT:-0}";;
    inspect) echo "${FAKE_BUILD_EXIT:-0}";;
    cp)
        if [[ $2 == *:/opt/noble/out/. ]]; then
            [[ ${FAKE_EXPORT_FAIL:-0} != 1 ]] || exit 1
            cp -R "$FAKE_STATE/out/." "$3/"
            if [[ ${FAKE_CORRUPT_EXPORT:-0} == 1 ]]; then echo corrupt > "$3/manifest.json"; fi
        fi;;
    rm) exit 0;;
    *) echo "unexpected docker command: $*" >&2; exit 80;;
esac
'''


class EntryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bash = bash_path()
        if not cls.bash:
            raise unittest.SkipTest("需要本机 Bash")

    def setUp(self):
        temp_root = ROOT / ".tmp"
        temp_root.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=temp_root)
        self.path = Path(self.temp.name)
        (self.path / "bin").mkdir()
        self.state = self.path / "state"
        self.state.mkdir()
        docker = self.path / "bin/docker"
        docker.write_text(FAKE_DOCKER, encoding="utf-8", newline="\n")
        docker.chmod(0o755)
        self.output = self.path / "output with spaces"
        self.env = os.environ.copy()
        self.env["FAKE_STATE"] = posix(self.state)
        self.env["FAKE_MISSING_IMAGE"] = "1"
        self.env["PATH"] = str(self.path / "bin") + os.pathsep + self.env["PATH"]
        for key in ("ARCH", "JOBS", "BUILDER_IMAGE", "BASE_IMAGE", "OUTPUT_DIR", *PROXY_KEYS):
            self.env.pop(key, None)

    def tearDown(self):
        self.temp.cleanup()

    def run_build(self, *args, **overrides):
        env = dict(self.env, **overrides)
        return subprocess.run([self.bash, "--noprofile", "--norc", "build.sh", *args],
                              cwd=ROOT, env=env, text=True, capture_output=True, encoding="utf-8", timeout=20)

    def kernel(self, **overrides):
        return self.run_build("kernel", "--release", "1.0-r0", "--output", posix(self.output), **overrides)

    def calls(self):
        path = self.state / "calls"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def proxy_env(self, phase):
        path = self.state / f"{phase}.proxy-env"
        if not path.exists():
            return {}
        fields = path.read_bytes().decode("utf-8").split("\0")[:-1]
        return dict(zip(fields[::2], fields[1::2]))

    def assert_proxy_environments(self, expected):
        for phase in ("build", "create"):
            self.assertEqual(self.proxy_env(phase), expected, phase)

    def test_help_and_targets_do_not_call_docker(self):
        self.assertEqual(self.run_build("help").returncode, 0)
        self.assertEqual(self.run_build("targets").stdout.strip(), "ubuntu-24.04-ga")
        self.assertEqual(self.calls(), "")

    def test_invalid_options_do_not_call_docker(self):
        for args in [("kernel",), ("kernel", "--release", "../bad"),
                     ("kernel", "--jobs", "0"), ("kernel", "--target", "../bad"),
                     ("builder", "--arch", "riscv64"), ("builder", "--network", "bad"),
                     ("builder", "--base-image", "ubuntu:bad tag"),
                     ("builder", "--base-image", "https://registry.example/ubuntu:noble"),
                     ("kernel", "--output")]:
            with self.subTest(args=args):
                self.assertNotEqual(self.run_build(*args).returncode, 0)
        self.assertEqual(self.calls(), "")

    def test_success_builds_missing_image_exports_and_cleans(self):
        result = self.kernel()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        artifacts = list(self.output.glob("ubuntu-24.04-ga/6.8.0-100.101/amd64/1.0-r0/*/manifest.json"))
        self.assertEqual(len(artifacts), 1)
        self.assertIn("build --platform linux/amd64", self.calls())
        self.assertIn("--build-arg BASE_IMAGE=ubuntu:noble-20261120.1", self.calls())
        self.assertIn("--env BASE_IMAGE=ubuntu:noble-20261120.1", self.calls())
        self.assertIn("rm -f -v bbrv3-", self.calls())
        self.assertEqual(list(self.output.glob(".building.*")), [])

    def test_nonzero_container_exports_failed_logs_and_cleans(self):
        result = self.kernel(FAKE_BUILD_EXIT="2")
        self.assertNotEqual(result.returncode, 0)
        records = list(self.output.glob("failed/ubuntu-24.04-ga/amd64/*/STATUS"))
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].read_text().strip(), "failed")
        self.assertTrue((records[0].parent / "logs/build.log").exists())
        self.assertIn("rm -f -v bbrv3-", self.calls())

    def test_attach_failure_is_not_success_even_with_zero_exit_code(self):
        self.assertNotEqual(self.kernel(FAKE_ATTACH_EXIT="1").returncode, 0)
        self.assertEqual(len(list(self.output.glob("failed/*/*/*/docker.log"))), 1)

    def test_export_failure_retains_host_log_and_cleans(self):
        self.assertNotEqual(self.kernel(FAKE_EXPORT_FAIL="1").returncode, 0)
        self.assertEqual(len(list(self.output.glob("failed/*/*/*/docker.log"))), 1)
        self.assertIn("rm -f -v bbrv3-", self.calls())

    def test_repeated_builds_do_not_overwrite(self):
        self.assertEqual(self.kernel().returncode, 0)
        self.env["FAKE_MISSING_IMAGE"] = "0"
        self.assertEqual(self.kernel().returncode, 0)
        self.assertEqual(len(list(self.output.glob("ubuntu-24.04-ga/*/amd64/1.0-r0/*/manifest.json"))), 2)

    def test_corrupt_export_is_rejected(self):
        self.assertNotEqual(self.kernel(FAKE_CORRUPT_EXPORT="1").returncode, 0)
        self.assertEqual(len(list(self.output.glob("failed/*/*/*/STATUS"))), 1)
        self.assertIn("rm -f -v bbrv3-", self.calls())

    def test_create_failure_does_not_delete_existing_container(self):
        self.assertNotEqual(self.kernel(FAKE_CREATE_FAIL="1").returncode, 0)
        self.assertNotIn("rm -f -v", self.calls())

    def test_mismatched_builder_arch_rejected_before_create(self):
        self.assertNotEqual(self.kernel(FAKE_IMAGE_ARCH="arm64").returncode, 0)
        self.assertNotIn("create --name", self.calls())

    def test_proxy_is_forwarded_by_name(self):
        result = self.kernel(https_proxy="http://test-user:test-password@proxy.invalid:8080")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--env https_proxy", self.calls())
        self.assertIn("--build-arg https_proxy", self.calls())
        self.assertNotIn("test-password", self.calls())

    def test_uppercase_http_proxy_is_available_to_apt_and_https(self):
        value = "http://proxy.example:7890"
        result = self.kernel(HTTP_PROXY=value)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_proxy_environments(dict(http_proxy=value, HTTP_PROXY=value,
                                            https_proxy=value, HTTPS_PROXY=value))

    def test_explicit_https_and_no_proxy_are_preserved(self):
        result = self.kernel(http_proxy="http://plain.example:8080", HTTPS_PROXY="http://tls.example:8443",
                             NO_PROXY="localhost,.example,10.0.0.0/8")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_proxy_environments(dict(http_proxy="http://plain.example:8080", HTTP_PROXY="http://plain.example:8080",
                                            https_proxy="http://tls.example:8443", HTTPS_PROXY="http://tls.example:8443",
                                            no_proxy="localhost,.example,10.0.0.0/8", NO_PROXY="localhost,.example,10.0.0.0/8"))

    def test_lowercase_and_empty_values_take_precedence(self):
        value = "http://lower.example:8080"
        result = self.kernel(http_proxy=value, HTTP_PROXY="http://upper.example:8888",
                             https_proxy="", HTTPS_PROXY="http://disabled.example:8080",
                             no_proxy="", NO_PROXY="ignored.example")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_proxy_environments(dict(http_proxy=value, HTTP_PROXY=value, https_proxy="", HTTPS_PROXY="",
                                            no_proxy="", NO_PROXY=""))

    def test_all_proxy_is_forwarded_in_both_stages(self):
        value = "socks5h://proxy.example:1080"
        result = self.kernel(ALL_PROXY=value)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_proxy_environments(dict(all_proxy=value, ALL_PROXY=value))
        self.assertIn("--build-arg all_proxy", self.calls())
        self.assertIn("--build-arg ALL_PROXY", self.calls())

    def test_no_host_proxy_does_not_set_empty_proxy_overrides(self):
        result = self.kernel()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_proxy_environments({})
        for key in PROXY_KEYS:
            self.assertNotIn(f"--build-arg {key}", self.calls())

    def test_proxy_shell_characters_are_literal_and_not_logged(self):
        value = "http://test-user:p a;ss$()@proxy.example:8080"
        result = self.kernel(http_proxy=value)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_proxy_environments(dict(http_proxy=value, HTTP_PROXY=value, https_proxy=value, HTTPS_PROXY=value))
        self.assertNotIn("p a;ss$()", self.calls() + result.stdout + result.stderr)

    def test_host_network_is_used_for_builder_and_kernel_container(self):
        result = self.run_build("kernel", "--release", "1.0-r0", "--output", posix(self.output), "--network", "host")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls().splitlines()
        for phase in ("build ", "create "):
            self.assertIn("--network host", next(line for line in calls if line.startswith(phase)))

    def test_base_image_option_overrides_environment_in_both_phases(self):
        selected = "registry.example:5000/ubuntu:noble-20261120.1"
        result = self.run_build("kernel", "--release", "1.0-r0", "--output", posix(self.output),
                                "--base-image", selected, BASE_IMAGE="ubuntu:other-noble-snapshot")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"--build-arg BASE_IMAGE={selected}", self.calls())
        self.assertIn(f"--env BASE_IMAGE={selected}", self.calls())
        self.assertNotIn("other-noble-snapshot", self.calls())

    def test_base_image_environment_is_used(self):
        selected = "registry.example/ubuntu:noble-custom"
        result = self.kernel(BASE_IMAGE=selected)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"--build-arg BASE_IMAGE={selected}", self.calls())
        self.assertIn(f"--env BASE_IMAGE={selected}", self.calls())

    def test_changing_base_image_changes_builder_recipe_and_default_name(self):
        self.assertEqual(self.run_build("builder").returncode, 0)
        first_recipe = (self.state / "recipe").read_text()
        self.assertEqual(self.run_build("builder", "--base-image", "registry.example/ubuntu:noble-custom").returncode, 0)
        second_recipe = (self.state / "recipe").read_text()
        self.assertNotEqual(first_recipe, second_recipe)
        builds = [line for line in self.calls().splitlines() if line.startswith("build ")]
        names = [line.split(" -t ", 1)[1].split(" ", 1)[0] for line in builds]
        self.assertNotEqual(names[0], names[1])

    def test_default_output_is_inside_project_even_from_another_directory(self):
        project = self.path / "entry project"
        project.mkdir()
        shutil.copyfile(ROOT / "build.sh", project / "build.sh")
        for name in ("docker", "targets", "scripts"):
            shutil.copytree(ROOT / name, project / name, ignore=shutil.ignore_patterns("__pycache__"))
        elsewhere = self.path / "elsewhere"
        elsewhere.mkdir()
        result = subprocess.run([self.bash, "--noprofile", "--norc", posix(project / "build.sh"),
                                 "kernel", "--release", "1.0-r0"], cwd=elsewhere, env=self.env,
                                text=True, capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(list((project / "输出").glob("ubuntu-24.04-ga/*/amd64/1.0-r0/*/manifest.json"))), 1)
        self.assertFalse((self.path / "输出").exists())
        self.assertFalse((elsewhere / "输出").exists())


if __name__ == "__main__":
    unittest.main()
