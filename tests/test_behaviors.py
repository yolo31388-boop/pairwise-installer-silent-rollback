"""六个缺陷修复的行为测试。

每个用例对应一个真实失败现场，而不只是“返回非 None”的契约检查。
"""

import json
from pathlib import Path

import pytest

from desktop import installer as ins
from desktop.installer import (
    Version,
    Registry,
    Transaction,
    SilentInstaller,
    ElevationError,
    ConfigMigrationError,
    should_upgrade,
    compare_versions,
    migrate_config_dict,
    migrate_config_file,
    is_installation_complete,
    confirm_and_launch,
    cleanup_by_manifest,
    recover_interrupted_install,
    validate_installer,
)


# --- 1. 升级按版本语义比较 ----------------------------------------------------


class TestSemver:
    def test_string_compare_is_wrong_but_semver_is_right(self):
        # 缺陷现场：字符串比较把 1.10 判成低于 1.9
        assert ("1.10.0" < "1.9.0") is True
        assert compare_versions("1.10.0", "1.9.0") == 1
        assert should_upgrade("1.9.0", "1.10.0").allowed is True

    @pytest.mark.parametrize("a,b,expected", [
        ("1.9.0", "1.10.0", -1),
        ("1.10.0", "1.9.0", 1),
        ("1.10.0", "1.10.0", 0),
        ("2.0.0", "1.10.9", 1),
        ("1.10.0", "1.10.1", -1),
        ("1.10.0-rc1", "1.10.0", -1),   # 预发布版低于正式版
        ("1.10.0-alpha", "1.10.0-beta", -1),
        ("1.10.0+build.42", "1.10.0", 0),  # 构建元数据不参与比较
        ("v1.2.3", "1.2.3", 0),
    ])
    def test_compare_matrix(self, a, b, expected):
        assert compare_versions(a, b) == expected

    def test_downgrade_and_reinstall_rejected(self):
        assert should_upgrade("1.10.0", "1.9.0").allowed is False
        assert bool(should_upgrade("1.10.0", "1.10.0")) is False

    def test_invalid_version_raises(self):
        with pytest.raises(ValueError):
            Version.parse("not-a-version")

    def test_entry_demo_exposes_both_conclusions(self):
        report = ins.ins_semver_upgrade(1)
        assert report["string_compare_wrong"] is True
        assert report["semver_compare_right"] is True


# --- 2. 提权按结果中止 --------------------------------------------------------


class TestElevationAbort:
    def test_cancelled_uac_aborts_and_writes_nothing(self, tmp_path):
        report = ins.ins_elevation_abort(tmp_path, requires_admin=True, grant=False)
        assert report["status"] == "aborted"
        assert report["aborted"] is True
        assert report["registry_writes"] == 0
        assert not (tmp_path / ins.REGISTRY_FILE).exists()

    def test_granted_elevation_proceeds(self, tmp_path):
        report = ins.ins_elevation_abort(tmp_path, requires_admin=True, grant=True)
        assert report["status"] == "success"
        assert report["registry_writes"] == 1
        assert Registry(tmp_path).get("HKLM/Software/DesktopApp/InstallPath")

    def test_no_admin_required_does_not_prompt(self, tmp_path):
        report = ins.ins_elevation_abort(tmp_path, requires_admin=False, grant=False)
        assert report["status"] == "success"
        assert report["elevation"] == "not_required"

    def test_request_elevation_error_type(self):
        result = ins.request_elevation(True, False)
        assert result.granted is False
        with pytest.raises(ElevationError):
            if result.requested and not result.granted:
                raise ElevationError(result.reason)


# --- 3. 安装按事务日志回滚 ----------------------------------------------------


class TestTransactionRollback:
    def test_overwritten_file_is_restored(self, tmp_path):
        target = tmp_path / "app.exe"
        target.write_text("OLD")
        txn = Transaction(tmp_path)
        txn.write_file("app.exe", "NEW")
        assert target.read_text() == "NEW"
        txn.rollback()
        assert target.read_text() == "OLD"
        assert not (tmp_path / ins.JOURNAL_NAME).exists()

    def test_newly_created_file_is_removed_on_rollback(self, tmp_path):
        txn = Transaction(tmp_path)
        txn.write_file("plugin.dll", "X")
        txn.make_dir("runtime")
        assert (tmp_path / "plugin.dll").exists()
        txn.rollback()
        assert not (tmp_path / "plugin.dll").exists()
        assert not (tmp_path / "runtime").exists()

    def test_registry_write_rolled_back(self, tmp_path):
        registry = Registry(tmp_path)
        registry.set("k", "old")
        txn = Transaction(tmp_path)
        registry.set("k", "new", txn=txn)
        registry.set("brand_new", "v", txn=txn)
        txn.rollback()
        assert registry.get("k") == "old"
        assert registry.get("brand_new") is None

    def test_rollback_in_reverse_order(self, tmp_path):
        txn = Transaction(tmp_path)
        txn.write_file("a", "1")
        txn.write_file("b", "2")
        rolled = txn.rollback()
        assert [r["op_id"] for r in rolled] == [2, 1]

    def test_crash_recovery_after_restart(self, tmp_path):
        # 模拟断电：日志还在、没有 commit/rollback
        target = tmp_path / "app.exe"
        target.write_text("OLD")
        txn = Transaction(tmp_path)
        txn.write_file("app.exe", "NEW")
        txn.make_dir("runtime")
        assert (tmp_path / ins.JOURNAL_NAME).exists()

        # 新进程视角：重新打开事务并恢复
        recovery = recover_interrupted_install(tmp_path)
        assert recovery["recovered"] is True
        assert target.read_text() == "OLD"
        assert not (tmp_path / "runtime").exists()
        assert not (tmp_path / ins.JOURNAL_NAME).exists()

    def test_commit_clears_journal_and_keeps_files(self, tmp_path):
        txn = Transaction(tmp_path)
        txn.write_file("app.exe", "NEW")
        txn.commit()
        assert (tmp_path / "app.exe").read_text() == "NEW"
        assert not (tmp_path / ins.JOURNAL_NAME).exists()
        assert recover_interrupted_install(tmp_path)["recovered"] is False

    def test_demo_report_covers_failure_and_power_loss(self):
        report = ins.ins_txn_rollback(1)
        assert report["after_rollback"]["app_exe"] == "OLD-BINARY"
        assert report["after_rollback"]["plugin_exists"] is False
        assert report["after_rollback"]["registry_version"] == "1.9.0"
        assert report["crash_recovery"]["recovered"] is True


# --- 4. 配置按迁移脚本升级 ----------------------------------------------------


class TestConfigMigration:
    def test_migration_chain_v1_to_latest(self):
        result = migrate_config_dict(
            {"schema_version": 1, "server": "host-a"})
        assert result["schema_version"] == ins.LATEST_SCHEMA
        assert result["server"] == {"host": "host-a", "port": 8080}
        assert result["ui"]["theme"] == "light"
        assert result["_migrations_applied"] == [1, 2]

    def test_input_config_not_mutated(self):
        source = {"schema_version": 1, "server": "h"}
        before = json.dumps(source, sort_keys=True)
        migrate_config_dict(source)
        assert json.dumps(source, sort_keys=True) == before

    def test_file_migration_backs_up_original(self, tmp_path):
        cfg = tmp_path / "config.json"
        cfg.write_text(json.dumps({"schema_version": 1, "server": "old"}),
                       encoding="utf-8")
        migrated = migrate_config_file(cfg)
        assert migrated["schema_version"] == ins.LATEST_SCHEMA
        backup = json.loads((tmp_path / "config.json.bak").read_text(encoding="utf-8"))
        assert backup["schema_version"] == 1
        on_disk = json.loads(cfg.read_text(encoding="utf-8"))
        assert on_disk["server"]["host"] == "old"

    def test_failed_migration_keeps_original_file(self, tmp_path):
        cfg = tmp_path / "config.json"
        cfg.write_text(json.dumps({"schema_version": 99}), encoding="utf-8")

        def broken(_):
            raise RuntimeError("boom")
        ins._MIGRATIONS[99] = (100, broken)
        try:
            with pytest.raises(ConfigMigrationError):
                migrate_config_file(cfg, target_schema=100)
        finally:
            ins._MIGRATIONS.pop(99, None)
        # 原文件原封不动，且没有留下半成品备份
        assert json.loads(cfg.read_text(encoding="utf-8")) == {"schema_version": 99}
        assert not (tmp_path / "config.json.bak").exists()

    def test_newer_schema_refused(self):
        with pytest.raises(ConfigMigrationError):
            migrate_config_dict({"schema_version": 999}, target_schema=1)

    def test_demo_report(self):
        report = ins.ins_config_migrate(1)
        assert report["after"]["schema_version"] == ins.LATEST_SCHEMA
        assert report["failure_path"]["raised"] is True
        assert report["backup_kept"] is True


# --- 5. 启动按安装完成确认 ----------------------------------------------------


class TestLaunchConfirm:
    def test_launch_blocked_without_completion_marker(self, tmp_path):
        result = confirm_and_launch(tmp_path, ["app.exe"])
        assert result["launched"] is False
        assert result["status"] == "blocked"

    def test_launch_blocked_while_transaction_open(self, tmp_path):
        (tmp_path / ins.COMPLETE_MARKER).write_text("{}")
        txn = Transaction(tmp_path)
        txn.write_file("x", "y")  # 留下未决事务日志
        assert is_installation_complete(tmp_path) is False
        assert confirm_and_launch(tmp_path, ["app.exe"])["launched"] is False
        txn.rollback()

    def test_launch_after_commit_and_marker(self, tmp_path):
        txn = Transaction(tmp_path)
        txn.write_file("app.exe", "BIN")
        txn.commit()
        (tmp_path / ins.COMPLETE_MARKER).write_text("{}")
        assert is_installation_complete(tmp_path) is True
        result = confirm_and_launch(tmp_path, [str(tmp_path / "app.exe")])
        assert result["launched"] is True

    def test_demo_report(self):
        report = ins.ins_launch_confirm(1)
        assert report["before_complete"]["launched"] is False
        assert report["after_complete"]["launched"] is True


# --- 6. 残留按清单清理 --------------------------------------------------------


class TestResidueCleanup:
    def test_half_installed_files_and_uninstall_entry_cleaned(self, tmp_path):
        (tmp_path / "app" / "runtime").mkdir(parents=True)
        (tmp_path / "app" / "app.exe").write_text("HALF")
        registry = Registry(tmp_path)
        registry.set("HKLM/Software/DesktopApp", {"v": 1})
        registry.set("HKLM/Uninstall/DesktopApp", {"x": 2})
        (tmp_path / "userdata").mkdir()
        (tmp_path / "userdata" / "keep.txt").write_text("mine")

        manifest = {
            "files": ["app/app.exe", "app/missing.dll"],
            "directories": ["app/runtime", "app"],
            "registry_keys": ["HKLM/Software/DesktopApp", "HKLM/Uninstall/DesktopApp"],
        }
        result = cleanup_by_manifest(tmp_path, manifest)
        assert not (tmp_path / "app").exists()
        assert "app/missing.dll" in result["missing_files"]
        assert registry.get("HKLM/Software/DesktopApp") is None
        assert registry.get("HKLM/Uninstall/DesktopApp") is None
        # 清单外用户数据保留
        assert (tmp_path / "userdata" / "keep.txt").read_text() == "mine"

    def test_demo_report(self):
        report = ins.ins_residue_cleanup(1)
        assert report["status"] == "cleaned"
        assert report["user_data_preserved"] is True
        assert report["removed_registry_keys"]  # 卸载项被清掉


# --- 端到端：SilentInstaller 把六个修复串起来 --------------------------------


class TestSilentInstallerEndToEnd:
    def _package(self, version="1.10.0"):
        return {
            "name": "desktopapp", "version": version,
            "entrypoint": "app/app.exe", "requires_admin": True,
            "files": [{"path": "app/app.exe", "content": "BIN-" + version}],
        }

    def test_full_install_then_upgrade(self, tmp_path):
        first = SilentInstaller(tmp_path, self._package("1.9.0")).run()
        assert first.ok and first.launched
        assert is_installation_complete(tmp_path)

        second = SilentInstaller(tmp_path, self._package("1.10.0")).run()
        assert second.ok
        assert second.upgrade is True
        assert Registry(tmp_path).get("HKLM/Software/DesktopApp/Version") == "1.10.0"

    def test_denied_elevation_aborts_before_any_write(self, tmp_path):
        result = SilentInstaller(
            tmp_path, self._package(), grant_elevation=False).run()
        assert result.status == "aborted"
        assert result.launched is False
        assert not (tmp_path / "app").exists()
        assert not (tmp_path / ins.REGISTRY_FILE).exists()

    def test_lower_version_is_skipped(self, tmp_path):
        SilentInstaller(tmp_path, self._package("1.10.0")).run()
        result = SilentInstaller(tmp_path, self._package("1.9.0")).run()
        assert result.status == "skipped"
        assert Registry(tmp_path).get("HKLM/Software/DesktopApp/Version") == "1.10.0"

    def test_failure_rolls_back_and_reports_failure(self, tmp_path):
        package = self._package()
        installer = SilentInstaller(tmp_path, package)
        # 让配置迁移在事务中途失败
        (tmp_path / "config.json").write_text(
            json.dumps({"schema_version": 999}), encoding="utf-8")
        result = installer.run()
        assert result.status == "failed"
        assert not (tmp_path / "app").exists()
        assert not is_installation_complete(tmp_path)

    def test_upgrade_runs_config_migration(self, tmp_path):
        SilentInstaller(tmp_path, self._package("1.9.0")).run()
        (tmp_path / "config.json").write_text(
            json.dumps({"schema_version": 1, "server": "h"}), encoding="utf-8")
        result = SilentInstaller(tmp_path, self._package("1.10.0")).run()
        assert result.ok
        assert result.migrations == [1, 2]
        on_disk = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
        assert on_disk["server"] == {"host": "h", "port": 8080}


# --- 9 个配套流程函数 --------------------------------------------------------


class TestSupportingFunctions:
    def test_load_build_validate_roundtrip(self, tmp_path):
        manifest = ins.build_installer(tmp_path, {
            "name": "pkg", "version": "1.2.3",
            "files": [{"path": "a/b.txt", "content": "hi"}]})
        loaded = ins.load_installer(tmp_path)
        assert loaded["file_count"] == 1
        assert validate_installer(manifest)["valid"] is True

    def test_validate_rejects_path_traversal(self):
        bad = {"name": "x", "version": "1.0.0",
               "files": [{"path": "../evil.txt"}]}
        with pytest.raises(ValueError):
            validate_installer(bad)

    def test_render_contains_key_steps(self):
        text = ins.render_installer(1)
        assert "语义版本" in text and "事务" in text

    def test_metrics_audit_fallback_determinism_replay(self):
        assert ins.metrics_installer(1)["file_count"] == 3
        audit = ins.audit_installer(1)
        # 提权 1 条 + 3 个负载文件 + 注册表 + 完成标记
        assert audit["event_count"] == 6
        fallback = ins.fallback_installer(1)
        assert fallback["status"] == "fallback_used"
        det = ins.determinism_installer(1)
        assert det["manifest_identical"] and det["payload_identical"]
        replay = ins.replay_installer(1)
        assert replay["state_verified"] is True
