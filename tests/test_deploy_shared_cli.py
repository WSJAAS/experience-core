"""使用两个合成 Git 提交与真正的 CLI、SQLite 和 Windows 部署入口核验回退。"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
import venv
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

from tests.support.temp_dirs import temp_work_dir

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy-shared-cli.ps1"
DOCS = ("KNOWLEDGE_CLI_CONTRACT.md", "SKILL_CLI_CONTRACT.md")


@unittest.skipUnless(os.name == "nt", "共享 CLI 的部署脚本面向 Windows")
class SharedCliDeployTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = self.enterContext(temp_work_dir())
        self.repo = self.root / "candidate"
        self.deployed = self.root / "deployed"
        self.shared = self.root / "合成 共享 #1"
        self.data = self.shared / "data" / "knowledge"
        self.db = self.data / "experience_core.db"
        self.env = os.environ.copy()
        for key in ("PYTHONPATH", "EXPERIENCE_CORE_CONFIG_FILE", "EXPERIENCE_CORE_DATA_DIR"):
            self.env.pop(key, None)
        self.env.update(
            PYTHONUTF8="1",
            PYTHONDONTWRITEBYTECODE="1",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
        )
        self.repo.mkdir()
        self.git(self.repo, "init", "-b", "main")
        self.git(self.repo, "config", "user.email", "fixture@example.invalid")
        self.git(self.repo, "config", "user.name", "Fixture")
        (self.repo / "docs").mkdir()
        (self.shared / "docs").mkdir(parents=True)
        # 常规合成测试目录不继承宿主 TEMP 上可能存在的 CodexSandboxUsers，
        # 沙箱基础解释器门禁在专门的回归用例中显式验证。
        self._isolate_private_dir(self.shared)
        for name in DOCS:
            (self.repo / "docs" / name).write_text("new " + name, encoding="utf-8")
            (self.shared / "docs" / name).write_text("old " + name, encoding="utf-8")

        # 发布包可以只有一个脱敏提交。合成旧版使用真实 v1—v16 迁移与单上游读取，
        # 其余全部来自同一份当前源码，备份、恢复、锁竞争及读回都走真实 CLI。
        for name in ("pyproject.toml", "README.md", "LICENSE", ".python-version", "uv.lock"):
            shutil.copyfile(ROOT / name, self.repo / name)
        self.runtime = self.shared / "runtime/cli"
        self.current = self.runtime / "current.json"
        self.package = self.repo / "src" / "experience_core"
        shutil.copytree(
            ROOT / "src" / "experience_core",
            self.package,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        schema_path = self.package / "adapters" / "sqlite" / "schema.py"
        schema_text = schema_path.read_text(encoding="utf-8")
        marker = "LATEST_SCHEMA_VERSION: Final ="
        self.assertEqual(schema_text.count(marker), 1)
        schema_path.write_text(
            schema_text.replace(
                marker, "MIGRATIONS = tuple(m for m in MIGRATIONS if m.version <= 16)\n" + marker
            ),
            encoding="utf-8",
        )
        self.cli_source = self.package / "cli.py"
        self.actual_cli = self.cli_source.read_text(encoding="utf-8")
        bootstrap = (
            "from experience_core.adapters.sqlite.repository import SourceRepository\n"
            "SourceRepository.list_upstream_links = lambda *args, **kwargs: ()\n"
        )
        self.cli_source.write_text(
            self.actual_cli.replace("def main(", bootstrap + "\ndef main("), encoding="utf-8"
        )
        self.old = self.commit("synthetic v16")
        self.git(self.repo, "worktree", "add", "-b", "deployed", str(self.deployed), self.old)
        schema_path.write_text(schema_text, encoding="utf-8")
        self.cli_source.write_text(self.actual_cli, encoding="utf-8")
        self.target = self.commit("candidate")
        self.cli = self.deployed / ".venv" / "Scripts" / "experience-core.exe"
        self.install_cli()
        self.call(self.cli, "store", "init", "--data-dir", self.data)
        body = self.root / "entry.txt"
        body.write_text("合成事故回归", encoding="utf-8")
        self.call(
            self.cli,
            "knowledge",
            "submit",
            "--data-dir",
            self.data,
            "--json",
            "--asset-id",
            "fixture",
            "--partition",
            "personal",
            "--origin",
            "faithful",
            "--title",
            "fixture",
            "--summary",
            "fixture",
            "--source-name",
            "fixture",
            "--body-file",
            body,
        )
        self.assertEqual(self.version(), 16)

    def call(self, *args: str | Path, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            args,
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
        )
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def _isolate_private_dir(self, directory: Path) -> None:
        script = (
            "$acl = [Security.AccessControl.DirectorySecurity]::new();"
            "$acl.SetAccessRuleProtection($true, $false);"
            "$owner = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value;"
            "foreach ($sid in @($owner, 'S-1-5-18', 'S-1-5-32-544')) {"
            "  $p = [Security.Principal.SecurityIdentifier]::new($sid);"
            "  $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new("
            "    $p, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow'));"
            "}"
            f"Set-Acl -LiteralPath '{directory}' -AclObject $acl"
        )
        self.call(
            r"C:\Program Files\PowerShell\7.7.0\pwsh.exe",
            "-NoProfile",
            "-Command",
            script,
        )

    def git(self, directory: Path, *args: str) -> str:
        return self.call("git", "-C", directory, *args).stdout.strip()

    def commit(self, message: str) -> str:
        self.git(self.repo, "add", "--all")
        self.git(self.repo, "commit", "-m", message)
        return self.git(self.repo, "rev-parse", "HEAD")

    def install_cli(self) -> None:
        """离线安装只含 editable 路径和正式 console 入口的夹具 wheel。"""
        env_dir = self.deployed / ".venv"
        venv.EnvBuilder().create(env_dir)
        wheel = self.root / "fixture_cli-1-py3-none-any.whl"
        metadata = "fixture_cli-1.dist-info/"
        with ZipFile(wheel, "w") as archive:
            archive.writestr("fixture.pth", str(self.deployed / "src") + "\n")
            archive.writestr(
                metadata + "METADATA", "Metadata-Version: 2.1\nName: fixture-cli\nVersion: 1\n"
            )
            archive.writestr(
                metadata + "WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
            )
            archive.writestr(
                metadata + "entry_points.txt",
                "[console_scripts]\nexperience-core=experience_core.cli:main\n",
            )
            archive.writestr(
                metadata + "RECORD",
                "\n".join(path + ",," for path in [*archive.namelist(), metadata + "RECORD"]),
            )
        self.call(
            "uv",
            "pip",
            "install",
            "--offline",
            "--no-deps",
            "--python",
            env_dir / "Scripts" / "python.exe",
            wheel,
        )

    def version(self) -> int:
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as connection:
            return int(connection.execute("PRAGMA user_version").fetchone()[0])

    def deploy(
        self, *options: str, base_python: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.call(
            r"C:\Program Files\PowerShell\7.7.0\pwsh.exe",
            "-NoProfile",
            "-File",
            SCRIPT,
            "-Repository",
            self.repo,
            "-DeployedWorktree",
            self.deployed,
            "-ExperienceCoreHome",
            self.shared,
            "-BasePython",
            base_python or Path(sys.base_prefix) / "python.exe",
            *(options or ("-ConfirmDeploy",)),
            check=False,
        )

    def receipt(self, name: str) -> dict[str, object]:
        receipts = list((self.shared / "logs").glob("*/" + name))
        self.assertEqual(len(receipts), 1, name)
        value: object = json.loads(receipts[0].read_text(encoding="utf-8-sig"))
        self.assertIsInstance(value, dict)
        if not isinstance(value, dict):
            self.fail("回执必须为 JSON 对象")
        return dict(value)

    def test_successful_migration_and_document_sync(self) -> None:
        result = self.deploy()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git(self.deployed, "rev-parse", "HEAD"), self.old)
        self.assertEqual(json.loads(self.current.read_text())["commit"], self.target)
        self.assertEqual(self.version(), 17)
        self.assertEqual(self.receipt("receipt.json")["schema_version"], 17)
        release = json.loads(self.current.read_text())
        env = self.runtime / "releases" / self.target[:12] / ".venv"
        self.assertEqual(
            Path(release["package_file"]), env / "Lib/site-packages/experience_core/__init__.py"
        )
        self.assertEqual(
            Path(release["base_python"]), (Path(sys.base_prefix) / "python.exe").resolve()
        )
        entry = self.runtime / "current/.venv/Scripts/experience-core.exe"
        self.assertEqual((self.runtime / "current").resolve(), env.parent.resolve())
        profile = self.call(entry, "knowledge", "profile", "--data-dir", self.data, "--json")
        self.assertEqual(len(profile.stdout.splitlines()), 1)
        self.assertTrue(json.loads(profile.stdout)["ok"])
        cn_search = self.call(
            entry,
            "knowledge",
            "search-index",
            "--query",
            "fixture",
            "--data-dir",
            self.data,
            "--json",
        )
        self.assertEqual(len(json.loads(cn_search.stdout)["index"]["items"]), 1)
        # 通过 PowerShell 调用稳定入口，确保 & / | / % 不会触发 cmd.exe 命令截断或注入。
        for bad_id in ("a&b", "a|b", "%TEMP%"):
            pwsh_probe = self.call(
                r"C:\Program Files\PowerShell\7.7.0\pwsh.exe",
                "-NoProfile",
                "-Command",
                f"& '{entry}' knowledge formal-text --asset-id '{bad_id}' --data-dir '{self.data}' --json; exit $LASTEXITCODE",
                check=False,
            )
            self.assertEqual(pwsh_probe.returncode, 2, pwsh_probe.stdout + pwsh_probe.stderr)
            self.assertEqual(pwsh_probe.stderr.strip(), "")
            payload = json.loads(pwsh_probe.stdout)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"]["code"], "INVALID_INPUT")
        codes = []
        for exe in (entry, release["cli_exe"]):
            failure = self.call(
                exe,
                "knowledge",
                "formal-text",
                "--asset-id",
                "missing",
                "--data-dir",
                self.data,
                "--json",
                check=False,
            )
            self.assertNotEqual(failure.returncode, 0)
            self.assertFalse(json.loads(failure.stdout)["ok"])
            codes.append(failure.returncode)
        self.assertEqual(codes[0], codes[1])
        for name in DOCS:
            self.assertEqual(
                (self.shared / "docs" / name).read_text(encoding="utf-8"), "new " + name
            )

    def test_writer_lock_restores_old_cli_and_verifies_read_paths(self) -> None:
        with closing(sqlite3.connect(self.db)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            writer.execute("BEGIN IMMEDIATE")
            result = self.deploy()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.version(), 16)
        self.call(self.cli, "store", "status", "--data-dir", self.data)
        for command in ("profile", "search-index"):
            read = self.call(
                self.cli, "knowledge", command, "--data-dir", self.data, "--json", check=False
            )
            self.assertEqual(read.returncode, 0, read.stdout + read.stderr)
        self.assertEqual(self.git(self.deployed, "rev-parse", "HEAD"), self.old)
        receipt = self.receipt("failed-receipt.json")
        self.assertEqual(receipt["rollback_status"], "code_restored_and_verified")
        self.assertEqual(receipt["actual_schema_version"], 16)
        self.assertTrue(Path(str(receipt["pre_backup"])).is_dir())
        self.assertFalse(self.current.exists())
        self.assertFalse((self.runtime / "current").exists())

    def fail_after_live_migration(self, *, lose_database: bool) -> None:
        # 故障只放在临时目标提交的 CLI 内，恢复试演走正常路径。
        failure = (
            "        if paths.data_dir.name == 'knowledge':\n"
            + ("            paths.database_path.unlink()\n" if lose_database else "")
            + "            print('fixture-private-diagnostic', file=sys.stderr)\n"
            + "            return 3\n"
        )
        marker = "        applied = StorageService(paths).initialize()\n"
        self.assertEqual(self.actual_cli.count(marker), 1)
        self.cli_source.write_text(
            self.actual_cli.replace(marker, marker + failure), encoding="utf-8"
        )
        self.target = self.commit("inject live migration failure")
        result = self.deploy()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.git(self.deployed, "rev-parse", "HEAD"), self.old)
        self.assertEqual(json.loads(self.current.read_text())["commit"], self.target)
        receipt = self.receipt("failed-receipt.json")
        self.assertEqual(receipt["actual_schema_version"], None if lose_database else 17)
        self.assertIn("store restore", result.stdout + result.stderr)
        self.assertNotIn("fixture-private-diagnostic", result.stdout + result.stderr + str(receipt))
        recovered = Path(str(receipt["recovery_dir"]))
        self.call(self.cli, "store", "status", "--data-dir", recovered)

    def test_advanced_database_keeps_new_code(self) -> None:
        self.fail_after_live_migration(lose_database=False)
        self.assertEqual(self.version(), 17)

    def test_unreadable_database_keeps_new_code_and_does_not_create_database(self) -> None:
        self.fail_after_live_migration(lose_database=True)
        self.assertFalse(self.db.exists())

    def test_document_failure_restores_first_copy_and_keeps_migrated_code(self) -> None:
        (self.repo / "docs" / DOCS[1]).unlink()
        self.target = self.commit("omit second document")
        result = self.deploy()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.version(), 17)
        self.assertEqual(self.git(self.deployed, "rev-parse", "HEAD"), self.old)
        self.assertEqual(json.loads(self.current.read_text())["commit"], self.target)
        self.assertEqual(
            (self.shared / "docs" / DOCS[0]).read_text(encoding="utf-8"), "old " + DOCS[0]
        )
        receipt = self.receipt("failed-receipt.json")
        self.assertEqual(receipt["rollback_status"], "schema_changed_keep_code")
        self.assertEqual(receipt["actual_schema_version"], 17)

    def test_dry_run_and_rehearsal_leave_live_baseline(self) -> None:
        result = self.deploy("-DryRun", "-ConfirmDeploy")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.runtime.exists())
        backup = self.root / "backup"
        self.call(self.cli, "store", "backup", "--data-dir", self.data, "--to", backup)
        result = self.deploy("-Rehearse", "-BackupPath", str(backup))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.current.exists())
        self.assertEqual(self.version(), 16)
        receipt = json.loads(next(self.runtime.glob("rehearsals/*/receipt.json")).read_text())
        self.assertTrue(receipt["synthetic_readback"])
        self.assertTrue(Path(receipt["release"]).is_file())
        self.assertEqual((self.shared / "docs" / DOCS[0]).read_text(), "old " + DOCS[0])
        manifest = json.loads(Path(receipt["release"]).read_text())
        package = Path(manifest["package_file"]).parent
        package.rename(package.with_name("unused_fixture_package"))
        (package.parent / "fixture.pth").write_text(str(self.repo / "src"), encoding="utf-8")
        rejected = self.deploy("-Rehearse", "-BackupPath", str(backup))
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("实际导入", rejected.stdout + rejected.stderr)
        self.assertFalse(self.current.exists())

    def test_rejects_runtime_inside_worktree_and_ancestor_regression(self) -> None:
        rejected = self.deploy("-DryRun", "-RuntimeRoot", str(self.repo / "outside-by-name"))
        self.assertNotEqual(rejected.returncode, 0)
        self.assertFalse((self.repo / "outside-by-name").exists())
        rejected = self.deploy("-DryRun", base_python=self.cli.with_name("python.exe"))
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("所有 Git 工作树外", rejected.stdout + rejected.stderr)
        self.runtime.mkdir(parents=True)
        self.current.write_text(json.dumps({"commit": self.target}), encoding="utf-8")
        rejected = self.deploy("-DryRun", "-TargetRef", self.old)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("后代", rejected.stdout + rejected.stderr)

    def test_sandbox_gate_rejects_unreadable_base_python(self) -> None:
        base_py = (Path(sys.base_prefix) / "python.exe").resolve()
        probe = self.call(
            r"C:\Program Files\PowerShell\7.7.0\pwsh.exe",
            "-NoProfile",
            "-Command",
            f". '{ROOT / 'scripts' / 'cli-runtime.ps1'}'; "
            f"if ((Test-HasCodexSandboxAccess '{self.root}') -and -not (Test-SandboxReadable '{base_py}')) "
            "{ 'CHECK' } else { 'SKIP' }",
        )
        if probe.stdout.strip() != "CHECK":
            self.skipTest("当前环境无 CodexSandboxUsers 权限差异场景")
        sandbox_home = self.root / "sandbox-shared"
        sandbox_data = sandbox_home / "data" / "knowledge"
        sandbox_data.mkdir(parents=True)
        shutil.copyfile(self.db, sandbox_data / "experience_core.db")
        rejected = self.call(
            r"C:\Program Files\PowerShell\7.7.0\pwsh.exe",
            "-NoProfile",
            "-File",
            SCRIPT,
            "-Repository",
            self.repo,
            "-DeployedWorktree",
            self.deployed,
            "-ExperienceCoreHome",
            sandbox_home,
            "-BasePython",
            base_py,
            "-DryRun",
            check=False,
        )
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("CodexSandboxUsers", rejected.stdout + rejected.stderr)

    def test_second_release_failure_restores_previous_junction_and_manifest(self) -> None:
        first = self.deploy()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        first_commit = self.target
        first_env = self.runtime / "releases" / first_commit[:12]
        self.assertEqual((self.runtime / "current").resolve(), first_env.resolve())

        (self.repo / "docs" / DOCS[1]).unlink()
        self.target = self.commit("break second doc on same schema")
        second = self.deploy()
        self.assertNotEqual(second.returncode, 0)
        self.assertEqual(json.loads(self.current.read_text())["commit"], first_commit)
        self.assertEqual((self.runtime / "current").resolve(), first_env.resolve())
        entry = self.runtime / "current/.venv/Scripts/experience-core.exe"
        profile = self.call(entry, "knowledge", "profile", "--data-dir", self.data, "--json")
        self.assertTrue(json.loads(profile.stdout)["ok"])
