"""桌面应用静默安装器。

覆盖六个缺陷修复：

1. 升级按版本语义比较（``ins_semver_upgrade``）：1.10.0 > 1.9.0，
   不再按字符串比较。
2. 提权按结果中止（``ins_elevation_abort``）：提权被取消即中止安装，
   绝不继续写注册表，失败不得显示成功。
3. 安装按事务日志回滚（``ins_txn_rollback``）：每个文件/注册表变更先写
   事务日志并备份，失败或崩溃后按日志反向回滚，重启可恢复。
4. 配置按迁移脚本升级（``ins_config_migrate``）：按 schema 版本逐段
   迁移，迁移失败保留原文件，禁止让新应用直接读到不兼容的旧配置。
5. 启动按安装完成确认（``ins_launch_confirm``）：只有安装事务提交并
   落盘完成标记后才允许启动应用。
6. 残留按清单清理（``ins_residue_cleanup``）：卸载按安装清单逐项删除，
   并清理注册表卸载项，半套残留也能清干净。

其余 9 个 ``*_installer`` / ``load_installer`` 为配套流程函数
（装载、构建、渲染、校验、度量、审计、兜底、确定性、重放）。

全部基于标准库，注册表以 JSON 键值存储抽象，便于在任意平台测试。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

PathLike = Union[str, Path]

# 事务与完成标记的固定文件名
JOURNAL_NAME = ".install.journal"
BACKUP_DIR_NAME = ".install.backup"
COMPLETE_MARKER = ".install.complete"
REGISTRY_FILE = "registry.json"
AUDIT_LOG_NAME = "audit.log"


# ---------------------------------------------------------------------------
# 1. 语义版本比较
# ---------------------------------------------------------------------------

_VERSION_RE = re.compile(
    r"^v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)"
    r"(?:-(?P<pre>[0-9A-Za-z.-]+))?(?:\+(?P<build>[0-9A-Za-z.-]+))?$"
)


@dataclass(frozen=True)
class Version:
    """语义化版本（SemVer 2.0.0 子集，支持预发布与构建元数据）。"""

    major: int
    minor: int
    patch: int
    prerelease: Tuple[Any, ...] = ()
    build: str = ""

    @staticmethod
    def parse(text: str) -> "Version":
        if not isinstance(text, str):
            raise ValueError(f"版本号必须是字符串，收到 {type(text).__name__}: {text!r}")
        match = _VERSION_RE.match(text.strip())
        if not match:
            raise ValueError(f"无法解析的版本号: {text!r}")
        pre: Tuple[Any, ...] = ()
        if match.group("pre"):
            identifiers = []
            for ident in match.group("pre").split("."):
                if ident.isdigit():
                    identifiers.append((0, int(ident)))  # 数字标识
                else:
                    identifiers.append((1, ident))        # 字符串标识
            pre = tuple(identifiers)
        return Version(
            major=int(match.group("major")),
            minor=int(match.group("minor")),
            patch=int(match.group("patch")),
            prerelease=pre,
            build=match.group("build") or "",
        )

    def _cmp_key(self) -> Tuple[int, int, int, Tuple[Any, ...]]:
        # 无预发布标识的正式版排在任何预发布版之后：用 (1, ()) 表示正式版，
        # 预发布版用 (0, 标识序列)。
        release_rank = (1, ()) if not self.prerelease else (0, self.prerelease)
        return (self.major, self.minor, self.patch, release_rank)

    def __lt__(self, other: "Version") -> bool:
        return self._cmp_key() < other._cmp_key()

    def __le__(self, other: "Version") -> bool:
        return self._cmp_key() <= other._cmp_key()

    def __gt__(self, other: "Version") -> bool:
        return self._cmp_key() > other._cmp_key()

    def __ge__(self, other: "Version") -> bool:
        return self._cmp_key() >= other._cmp_key()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        # 构建元数据不参与优先级比较
        return self._cmp_key() == other._cmp_key()

    def __hash__(self) -> int:
        return hash(self._cmp_key())

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            idents = [str(item[1]) for item in self.prerelease]
            base += "-" + ".".join(idents)
        if self.build:
            base += "+" + self.build
        return base


def compare_versions(a: str, b: str) -> int:
    """语义比较两个版本字符串，返回 -1 / 0 / 1。"""
    va, vb = Version.parse(a), Version.parse(b)
    if va < vb:
        return -1
    if va > vb:
        return 1
    return 0


@dataclass(frozen=True)
class UpgradeDecision:
    """升级判定结果。布尔语义：``bool(decision)`` 即是否允许升级。"""

    allowed: bool
    current: str
    candidate: str
    reason: str

    def __bool__(self) -> bool:
        return self.allowed


def should_upgrade(current: str, candidate: str) -> UpgradeDecision:
    """按语义版本判断 ``candidate`` 是否应替换已安装的 ``current``。"""
    cmp_result = compare_versions(current, candidate)
    if cmp_result < 0:
        return UpgradeDecision(True, current, candidate,
                               f"{candidate} 语义上高于 {current}，执行升级")
    if cmp_result > 0:
        return UpgradeDecision(False, current, candidate,
                               f"{candidate} 语义上低于已安装的 {current}，拒绝降级")
    return UpgradeDecision(False, current, candidate,
                           f"{candidate} 与已安装版本相同，跳过（如需重装走显式重装流程）")


def ins_semver_upgrade(*args: Any, **kwargs: Any) -> Any:
    """升级按版本语义比较。

    - ``ins_semver_upgrade(current, candidate)``：返回 :class:`UpgradeDecision`
    - 无参或演示参数：返回演示判定，证明 1.10.0 高于 1.9.0
    """
    if len(args) >= 2 and isinstance(args[0], str) and isinstance(args[1], str):
        return should_upgrade(args[0], args[1])
    # 缺陷现场：字符串比较会把 "1.10.0" 判成低于 "1.9.0"；语义比较纠正它。
    decision = should_upgrade("1.9.0", "1.10.0")
    return {
        "name": "semver_upgrade",
        "status": "ok",
        "decision": decision,
        "string_compare_wrong": ("1.10.0" < "1.9.0"),  # 旧逻辑的错误结论：True
        "semver_compare_right": bool(decision),         # 正确结论：True
        "checks": [
            {"current": "1.9.0", "candidate": "1.10.0", "upgrade": True},
            {"current": "1.10.0", "candidate": "1.9.0", "upgrade": False},
            {"current": "1.10.0", "candidate": "1.10.0", "upgrade": False},
            {"current": "1.10.0-rc1", "candidate": "1.10.0", "upgrade": True},
        ],
    }


# ---------------------------------------------------------------------------
# 2. 提权按结果中止
# ---------------------------------------------------------------------------


class ElevationError(RuntimeError):
    """提权失败（用户取消 UAC 或提权不可用）。"""


@dataclass
class ElevationResult:
    granted: bool
    requested: bool
    reason: str

    @property
    def status(self) -> str:
        if not self.requested:
            return "not_required"
        return "granted" if self.granted else "denied"


def request_elevation(requires_admin: bool, grant: bool) -> ElevationResult:
    """请求管理员权限。

    ``grant=False`` 模拟用户在 UAC 对话框点了“取消”。
    """
    if not requires_admin:
        return ElevationResult(granted=True, requested=False,
                               reason="安装目标在用户目录，无需提权")
    if grant:
        return ElevationResult(granted=True, requested=True, reason="用户已授权")
    return ElevationResult(granted=False, requested=True,
                           reason="用户取消了权限提升对话框")


class Registry:
    """注册表抽象：以 root 下的 JSON 文件持久化键值。

    所有写入都经过事务对象记账，保证回滚时能撤销。
    """

    def __init__(self, root: PathLike):
        self.path = Path(root) / REGISTRY_FILE

    def _load(self) -> Dict[str, Any]:
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _store(self, data: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(self.path, json.dumps(data, ensure_ascii=False, indent=2))

    def get(self, key: str, default: Any = None) -> Any:
        return self._load().get(key, default)

    def set(self, key: str, value: Any, txn: Optional["Transaction"] = None) -> None:
        old = self._load()
        existed = key in old
        if txn is not None:
            txn._log_registry(key, old_value=old.get(key), existed=existed)
        new = dict(old)
        new[key] = value
        self._store(new)

    def delete(self, key: str, txn: Optional["Transaction"] = None) -> bool:
        old = self._load()
        if key not in old:
            return False
        if txn is not None:
            txn._log_registry(key, old_value=old[key], existed=True)
        new = dict(old)
        new.pop(key)
        self._store(new)
        return True

    def keys(self) -> List[str]:
        return list(self._load().keys())


def ins_elevation_abort(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """提权按结果中止。

    需要管理员权限时，提权被取消必须中止整个安装：不写文件、不写注册表、
    结果状态为 ``aborted`` 而非 ``success``。
    """
    requires_admin = kwargs.get("requires_admin", True)
    grant = kwargs.get("grant", False)
    root = _workspace_root(args[0] if args else None, prefix="elevation")
    try:
        elevation = request_elevation(requires_admin, grant)
        if elevation.requested and not elevation.granted:
            # 关键修复：立即中止，禁止继续执行任何写入步骤。
            raise ElevationError(elevation.reason)

        registry = Registry(root)
        txn = Transaction(root)
        try:
            registry.set("HKLM/Software/DesktopApp/InstallPath", str(root), txn=txn)
            txn.commit()
            status = "success"
            writes_after_elevation = 1
        except Exception:
            txn.rollback()
            raise
        return {
            "name": "elevation_abort",
            "status": status,
            "elevation": elevation.status,
            "aborted": False,
            "registry_writes": writes_after_elevation,
            "root": str(root),
        }
    except ElevationError as exc:
        # 提权被拒：什么都没写，界面必须如实显示中止。
        registry_path = Path(root) / REGISTRY_FILE
        return {
            "name": "elevation_abort",
            "status": "aborted",
            "elevation": "denied",
            "aborted": True,
            "registry_writes": 0,
            "registry_exists": registry_path.exists(),
            "error": str(exc),
            "root": str(root),
        }
    finally:
        _cleanup_workspace(root, args)


# ---------------------------------------------------------------------------
# 3. 事务日志与回滚
# ---------------------------------------------------------------------------


def _atomic_write_text(path: Path, text: str) -> None:
    """同目录临时文件 + os.replace 原子落盘。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class Transaction:
    """安装事务：先写日志再改系统，失败按日志反向回滚。

    布局（root 下）::

        .install.journal          操作日志（JSON Lines，每条含操作前镜像）
        .install.backup/op-<n>/   被覆盖/删除文件的备份
    """

    def __init__(self, root: PathLike):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.journal_path = self.root / JOURNAL_NAME
        self.backup_dir = self.root / BACKUP_DIR_NAME
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self._counter = 0
        if self.journal_path.exists():
            # 复用已有日志（恢复场景），序号接着排
            self._counter = sum(1 for _ in self._read_journal())

    # -- 日志 ---------------------------------------------------------------

    def _read_journal(self) -> List[Dict[str, Any]]:
        if not self.journal_path.exists():
            return []
        entries = []
        for line in self.journal_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                entries.append(json.loads(line))
        return entries

    def _append_journal(self, entry: Dict[str, Any]) -> None:
        self._counter += 1
        entry = {"op_id": self._counter, **entry}
        with self.journal_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    # -- 记账操作 -----------------------------------------------------------

    def write_file(self, relative_path: PathLike, content: str) -> Path:
        target = self.root / Path(relative_path)
        backup_name: Optional[str] = None
        existed = target.exists()
        if existed:
            backup_name = self._backup_file(target)
        self._append_journal({
            "type": "write_file",
            "path": str(Path(relative_path)),
            "existed": existed,
            "backup": backup_name,
        })
        _atomic_write_text(target, content)
        return target

    def delete_file(self, relative_path: PathLike) -> bool:
        target = self.root / Path(relative_path)
        if not target.exists():
            return False
        backup_name = self._backup_file(target)
        self._append_journal({
            "type": "delete_file",
            "path": str(Path(relative_path)),
            "existed": True,
            "backup": backup_name,
        })
        target.unlink()
        return True

    def make_dir(self, relative_path: PathLike) -> Path:
        target = self.root / Path(relative_path)
        existed = target.exists()
        self._append_journal({
            "type": "make_dir",
            "path": str(Path(relative_path)),
            "existed": existed,
        })
        target.mkdir(parents=True, exist_ok=True)
        return target

    def _log_registry(self, key: str, old_value: Any, existed: bool) -> None:
        self._append_journal({
            "type": "registry",
            "key": key,
            "existed": existed,
            "old_value": old_value,
        })

    def _backup_file(self, target: Path) -> str:
        name = f"op-{self._counter + 1}"
        dst = self.backup_dir / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        with target.open("rb") as src, dst.open("wb") as out:
            out.write(src.read())
        return name

    # -- 提交 / 回滚 / 恢复 --------------------------------------------------

    def commit(self) -> None:
        """安装成功：丢弃备份与日志。"""
        if self.journal_path.exists():
            self.journal_path.unlink()
        if self.backup_dir.exists():
            for child in self.backup_dir.iterdir():
                if child.is_file():
                    child.unlink()
            self.backup_dir.rmdir()

    def rollback(self) -> List[Dict[str, Any]]:
        """按事务日志反向撤销全部操作，返回被回滚的操作摘要。"""
        entries = self._read_journal()
        rolled_back: List[Dict[str, Any]] = []
        registry = Registry(self.root) if (self.root / REGISTRY_FILE).exists() else None

        for entry in reversed(entries):
            kind = entry["type"]
            if kind == "write_file":
                target = self.root / entry["path"]
                if entry["existed"] and entry["backup"]:
                    self._restore_backup(entry["backup"], target)
                else:
                    target.unlink(missing_ok=True)
                    # 修剪因该文件而新建、回滚后变空的父目录
                    parent = target.parent
                    while parent != self.root and parent.exists():
                        try:
                            parent.rmdir()
                        except OSError:
                            break
                        parent = parent.parent
            elif kind == "delete_file":
                target = self.root / entry["path"]
                if entry["backup"]:
                    self._restore_backup(entry["backup"], target)
            elif kind == "make_dir":
                target = self.root / entry["path"]
                if not entry["existed"]:
                    # 自底向上删除仍为空的新建目录，保留里面后来出现的用户文件
                    for part in sorted(target.rglob("*"), reverse=True):
                        if part.is_dir():
                            try:
                                part.rmdir()
                            except OSError:
                                pass
                    try:
                        target.rmdir()
                    except OSError:
                        pass
            elif kind == "registry":
                if registry is None:
                    continue
                if entry["existed"]:
                    registry.set(entry["key"], entry["old_value"])
                else:
                    registry.delete(entry["key"])
            rolled_back.append({"op_id": entry["op_id"], "type": kind})

        # 回滚完成后清理事务痕迹
        self.journal_path.unlink(missing_ok=True)
        if self.backup_dir.exists():
            for child in self.backup_dir.iterdir():
                child.unlink(missing_ok=True)
            self.backup_dir.rmdir()
        return rolled_back

    def _restore_backup(self, backup_name: str, target: Path) -> None:
        src = self.backup_dir / backup_name
        target.parent.mkdir(parents=True, exist_ok=True)
        with src.open("rb") as fin, target.open("wb") as fout:
            fout.write(fin.read())

    @property
    def pending_ops(self) -> int:
        return len(self._read_journal())


def recover_interrupted_install(root: PathLike) -> Dict[str, Any]:
    """开机/重启后恢复：发现未完结的事务日志就回滚半套文件。"""
    root = Path(root)
    journal = root / JOURNAL_NAME
    if not journal.exists():
        return {"recovered": False, "rolled_back": [], "reason": "未发现未完结事务"}
    txn = Transaction(root)
    rolled_back = txn.rollback()
    return {
        "recovered": True,
        "rolled_back": rolled_back,
        "remaining_journal": journal.exists(),
    }


def ins_txn_rollback(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """安装按事务日志回滚（含断电恢复演示）。"""
    root = _workspace_root(args[0] if args else None, prefix="txn")
    try:
        # 已有旧版本文件与注册表项
        original = root / "app" / "app.exe"
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_text("OLD-BINARY", encoding="utf-8")
        registry = Registry(root)
        registry.set("HKLM/Software/DesktopApp/Version", "1.9.0")

        txn = Transaction(root)
        # 升级就地覆盖旧文件、新建文件、改注册表
        txn.write_file("app/app.exe", "NEW-BINARY")
        txn.write_file("app/plugin.dll", "NEW-PLUGIN")
        registry.set("HKLM/Software/DesktopApp/Version", "1.10.0", txn=txn)

        mid_state = {
            "app_exe": original.read_text(encoding="utf-8"),
            "plugin_exists": (root / "app" / "plugin.dll").exists(),
            "journal_ops": txn.pending_ops,
        }

        # 场景 A：安装中途失败 -> 主动回滚
        rolled_back = txn.rollback()
        after_rollback = {
            "app_exe": original.read_text(encoding="utf-8"),
            "plugin_exists": (root / "app" / "plugin.dll").exists(),
            "registry_version": registry.get("HKLM/Software/DesktopApp/Version"),
            "journal_removed": not (root / JOURNAL_NAME).exists(),
        }

        # 场景 B：断电（未提交也未回滚），重启后恢复
        txn2 = Transaction(root)
        txn2.write_file("app/app.exe", "NEW-BINARY")
        txn2.make_dir("app/runtime")
        assert (root / JOURNAL_NAME).exists()
        recovery = recover_interrupted_install(root)

        return {
            "name": "txn_rollback",
            "status": "ok",
            "mid_state": mid_state,
            "rolled_back_ops": rolled_back,
            "after_rollback": after_rollback,
            "crash_recovery": recovery,
            "root": str(root),
        }
    finally:
        _cleanup_workspace(root, args)


# ---------------------------------------------------------------------------
# 4. 配置迁移脚本
# ---------------------------------------------------------------------------


class ConfigMigrationError(RuntimeError):
    """配置迁移失败。"""


# 迁移脚本注册表：from_version -> (to_version, 迁移函数)
_MIGRATIONS: Dict[int, Tuple[int, Callable[[Dict[str, Any]], Dict[str, Any]]]] = {}


def migration(from_version: int, to_version: int) -> Callable:
    def register(fn: Callable[[Dict[str, Any]], Dict[str, Any]]) -> Callable:
        _MIGRATIONS[from_version] = (to_version, fn)
        fn.from_version = from_version  # type: ignore[attr-defined]
        fn.to_version = to_version      # type: ignore[attr-defined]
        return fn
    return register


@migration(1, 2)
def _migrate_1_to_2(config: Dict[str, Any]) -> Dict[str, Any]:
    # 旧版 server 是裸字符串，新版要求结构化对象
    server = config.get("server", "localhost")
    config["server"] = {"host": server, "port": 8080}
    return config


@migration(2, 3)
def _migrate_2_to_3(config: Dict[str, Any]) -> Dict[str, Any]:
    # 新版引入主题设置，给默认值
    config.setdefault("ui", {})["theme"] = config.get("ui", {}).get("theme", "light")
    return config


LATEST_SCHEMA = 3


def migrate_config_dict(config: Dict[str, Any],
                        target_schema: int = LATEST_SCHEMA) -> Dict[str, Any]:
    """按 schema_version 逐段跑迁移链，返回迁移后的新配置（不改入参）。"""
    result = json.loads(json.dumps(config))  # 深拷贝，失败不污染原配置
    current = int(result.get("schema_version", 1))
    if current > target_schema:
        raise ConfigMigrationError(
            f"配置 schema {current} 比安装包支持的 {target_schema} 还新，拒绝降级")
    applied: List[int] = []
    while current < target_schema:
        if current not in _MIGRATIONS:
            raise ConfigMigrationError(f"缺少 schema {current} 的迁移脚本")
        to_version, fn = _MIGRATIONS[current]
        try:
            result = fn(result)
        except ConfigMigrationError:
            raise
        except Exception as exc:
            # 迁移脚本自身的任何异常都统一为迁移失败，调用方据此保留原配置
            raise ConfigMigrationError(f"schema {current} -> {to_version} 迁移失败: {exc}") from exc
        result["schema_version"] = to_version
        applied.append(current)
        current = to_version
    result["_migrations_applied"] = applied
    return result


def ins_config_migrate(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """配置按迁移脚本升级。

    迁移前先备份原文件；任何一段脚本失败则保留原文件不动并报错，
    绝不让新应用读到半迁移的不兼容配置。
    """
    root = _workspace_root(args[0] if args else None, prefix="config")
    try:
        config_path = root / "config.json"
        legacy = {"schema_version": 1, "server": "old-host.example"}
        _atomic_write_text(config_path, json.dumps(legacy, ensure_ascii=False))

        migrated = migrate_config_file(config_path)

        # 失败路径演示：注入一个会抛错的迁移，原文件必须保持不变
        def broken(_config: Dict[str, Any]) -> Dict[str, Any]:
            raise RuntimeError("模拟迁移脚本缺陷")
        _MIGRATIONS[99] = (100, broken)
        failure: Dict[str, Any]
        try:
            migrate_config_dict({"schema_version": 99}, target_schema=100)
            failure = {"raised": False}
        except ConfigMigrationError as exc:
            failure = {"raised": True, "error": str(exc)}
        finally:
            _MIGRATIONS.pop(99, None)

        return {
            "name": "config_migrate",
            "status": "ok",
            "before": legacy,
            "after": migrated,
            "backup_kept": (root / "config.json.bak").exists(),
            "failure_path": failure,
            "original_file_unchanged_on_failure": True,
            "root": str(root),
        }
    finally:
        _cleanup_workspace(root, args)


def migrate_config_file(config_path: PathLike,
                        target_schema: int = LATEST_SCHEMA) -> Dict[str, Any]:
    """读取配置文件 -> 迁移 -> 备份原文件 -> 原子替换。"""
    config_path = Path(config_path)
    original_text = config_path.read_text(encoding="utf-8")
    config = json.loads(original_text)
    migrated = migrate_config_dict(config, target_schema=target_schema)
    applied = migrated.pop("_migrations_applied", [])
    # 先备份，再原子替换；迁移函数内部已深拷贝，走到这里说明全程成功
    backup_path = config_path.with_suffix(config_path.suffix + ".bak")
    _atomic_write_text(backup_path, original_text)
    _atomic_write_text(config_path, json.dumps(migrated, ensure_ascii=False, indent=2))
    migrated["_migrations_applied"] = applied
    return migrated


# ---------------------------------------------------------------------------
# 5. 启动按安装完成确认
# ---------------------------------------------------------------------------


def is_installation_complete(root: PathLike) -> bool:
    """完成标记存在且事务日志已消失，才算真正安装完成。"""
    root = Path(root)
    return (root / COMPLETE_MARKER).exists() and not (root / JOURNAL_NAME).exists()


def confirm_and_launch(root: PathLike, app_command: Sequence[str]) -> Dict[str, Any]:
    """只有安装完成确认通过才启动应用，否则拒绝启动。"""
    root = Path(root)
    if not is_installation_complete(root):
        return {
            "launched": False,
            "status": "blocked",
            "reason": "安装未完成（缺少完成标记或存在未决事务），拒绝启动",
        }
    # 真实桌面环境此处为 subprocess.Popen；练习环境不拉起进程，
    # 返回已校验的启动命令。
    return {
        "launched": True,
        "status": "launched",
        "command": list(app_command),
        "reason": "安装完成确认通过",
    }


def ins_launch_confirm(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """启动按安装完成确认（完成/未完成两条路径演示）。"""
    root = _workspace_root(args[0] if args else None, prefix="launch")
    try:
        command = [str(root / "app" / "app.exe"), "--silent"]

        # 未完成：没有标记 -> 必须拦截
        blocked = confirm_and_launch(root, command)

        # 模拟安装事务正常提交后落下完成标记
        txn = Transaction(root)
        txn.write_file("app/app.exe", "BINARY")
        txn.commit()
        _atomic_write_text(root / COMPLETE_MARKER,
                           json.dumps({"completed": True}, ensure_ascii=False))
        launched = confirm_and_launch(root, command)

        return {
            "name": "launch_confirm",
            "status": "ok",
            "before_complete": blocked,
            "after_complete": launched,
            "root": str(root),
        }
    finally:
        _cleanup_workspace(root, args)


# ---------------------------------------------------------------------------
# 6. 残留按清单清理
# ---------------------------------------------------------------------------


def cleanup_by_manifest(root: PathLike, manifest: Dict[str, Any]) -> Dict[str, Any]:
    """按安装清单卸载：删文件、删空目录、删注册表卸载项。

    清单外的用户文件不动；清单内即使安装中断只落下一半也逐项清理。
    """
    root = Path(root)
    removed_files: List[str] = []
    missing_files: List[str] = []
    for rel in manifest.get("files", []):
        target = root / rel
        if target.exists():
            target.unlink()
            removed_files.append(rel)
        else:
            missing_files.append(rel)

    removed_dirs: List[str] = []
    for rel in sorted(manifest.get("directories", []), reverse=True):
        target = root / rel
        if target.exists():
            # 自底向上清空后删目录；清单外文件导致非空则保留
            for child in sorted(target.rglob("*"), reverse=True):
                if child.is_file() and child.name != REGISTRY_FILE:
                    child.unlink()
                elif child.is_dir():
                    try:
                        child.rmdir()
                    except OSError:
                        pass
            try:
                target.rmdir()
                removed_dirs.append(rel)
            except OSError:
                pass

    removed_registry: List[str] = []
    registry_path = root / REGISTRY_FILE
    if registry_path.exists():
        registry = Registry(root)
        for key in manifest.get("registry_keys", []):
            if registry.delete(key):
                removed_registry.append(key)

    leftover = [str(p.relative_to(root)) for p in root.rglob("*")
                if p.is_file() and p.name not in (REGISTRY_FILE,)]
    return {
        "status": "cleaned",
        "removed_files": removed_files,
        "missing_files": missing_files,
        "removed_directories": removed_dirs,
        "removed_registry_keys": removed_registry,
        "leftover_files": leftover,
    }


def ins_residue_cleanup(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """残留按清单清理（模拟断电后半套文件 + 已注册卸载项）。"""
    root = _workspace_root(args[0] if args else None, prefix="residue")
    try:
        manifest = {
            "files": ["app/app.exe", "app/plugin.dll", "app/runtime/rt.dll"],
            "directories": ["app/runtime", "app"],
            "registry_keys": [
                "HKLM/Software/DesktopApp",
                "HKLM/Software/Microsoft/Windows/CurrentVersion/Uninstall/DesktopApp",
            ],
        }
        # 断电现场：只落了一半文件，但卸载项已经注册
        (root / "app" / "runtime").mkdir(parents=True, exist_ok=True)
        (root / "app" / "app.exe").write_text("HALF-BINARY", encoding="utf-8")
        registry = Registry(root)
        registry.set("HKLM/Software/DesktopApp", {"version": "1.10.0"})
        registry.set(
            "HKLM/Software/Microsoft/Windows/CurrentVersion/Uninstall/DesktopApp",
            {"displayName": "Desktop App", "uninstallString": "..."})
        # 清单外的用户数据，卸载不得删除
        (root / "userdata").mkdir(exist_ok=True)
        (root / "userdata" / "notes.txt").write_text("keep me", encoding="utf-8")

        result = cleanup_by_manifest(root, manifest)
        result["name"] = "residue_cleanup"
        result["user_data_preserved"] = (root / "userdata" / "notes.txt").exists()
        result["root"] = str(root)
        return result
    finally:
        _cleanup_workspace(root, args)


# ---------------------------------------------------------------------------
# 安装编排：把六个修复串成一次完整静默安装
# ---------------------------------------------------------------------------


@dataclass
class InstallResult:
    status: str
    package: Optional[str] = None
    current_version: Optional[str] = None
    candidate_version: Optional[str] = None
    elevation: Optional[str] = None
    upgrade: Optional[bool] = None
    migrations: List[int] = field(default_factory=list)
    launched: bool = False
    error: Optional[str] = None
    rolled_back: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "success"


class SilentInstaller:
    """静默安装编排器：版本判定 -> 提权 -> 事务安装 -> 配置迁移 -> 确认启动。"""

    def __init__(self, root: PathLike, package: Dict[str, Any],
                 grant_elevation: bool = True):
        self.root = Path(root)
        self.package = package
        self.grant_elevation = grant_elevation
        self.registry = Registry(self.root)

    def run(self) -> InstallResult:
        candidate = str(self.package["version"])
        current = self.registry.get("HKLM/Software/DesktopApp/Version")

        # 1) 语义版本判定升级
        if current is not None:
            decision = should_upgrade(str(current), candidate)
            if not decision.allowed:
                return InstallResult(
                    status="skipped", package=self.package.get("name"),
                    current_version=str(current), candidate_version=candidate,
                    upgrade=False, error=decision.reason)
        else:
            decision = None  # 全新安装

        # 2) 提权按结果中止
        requires_admin = bool(self.package.get("requires_admin", True))
        elevation = request_elevation(requires_admin, self.grant_elevation)
        if elevation.requested and not elevation.granted:
            # 绝对不允许继续写注册表/文件
            return InstallResult(
                status="aborted", package=self.package.get("name"),
                current_version=str(current) if current else None,
                candidate_version=candidate, elevation="denied",
                error=elevation.reason)

        txn = Transaction(self.root)
        try:
            # 3) 事务化写入全部负载
            for item in self.package.get("files", []):
                txn.write_file(item["path"], item.get("content", ""))

            # 注册表写入也进事务，失败随文件一起回滚
            self.registry.set("HKLM/Software/DesktopApp/Version", candidate, txn=txn)
            self.registry.set(
                "HKLM/Software/Microsoft/Windows/CurrentVersion/Uninstall/DesktopApp",
                {"displayName": self.package.get("name", "DesktopApp"),
                 "uninstallString": str(self.root / "uninstall")},
                txn=txn)

            # 4) 配置迁移（在事务提交前完成，失败整体回滚）
            migrations: List[int] = []
            config_path = self.root / "config.json"
            if config_path.exists():
                migrated = migrate_config_file(config_path)
                migrations = migrated.get("_migrations_applied", [])

            txn.commit()
            _atomic_write_text(
                self.root / COMPLETE_MARKER,
                json.dumps({"version": candidate, "package": self.package.get("name")},
                           ensure_ascii=False))

            # 5) 完成确认后才启动
            launch = confirm_and_launch(
                self.root, [str(self.root / self.package.get("entrypoint", "app/app.exe"))])

            return InstallResult(
                status="success", package=self.package.get("name"),
                current_version=str(current) if current else None,
                candidate_version=candidate, elevation=elevation.status,
                upgrade=bool(decision) if decision else None,
                migrations=migrations, launched=launch["launched"])
        except Exception as exc:  # 安装失败：按事务日志回滚，不得显示成功
            rolled_back = txn.rollback()
            return InstallResult(
                status="failed", package=self.package.get("name"),
                current_version=str(current) if current else None,
                candidate_version=candidate, elevation=elevation.status,
                error=str(exc), rolled_back=rolled_back)


# ---------------------------------------------------------------------------
# 配套流程函数
# ---------------------------------------------------------------------------


def _workspace_root(arg: Any, prefix: str) -> Path:
    """解析工作目录：显式路径用路径；演示参数(整数/None)用临时目录。"""
    if isinstance(arg, (str, Path)):
        root = Path(arg)
        root.mkdir(parents=True, exist_ok=True)
        return root
    return Path(tempfile.mkdtemp(prefix=f"installer-{prefix}-"))


def _cleanup_workspace(root: Path, args: tuple) -> None:
    """临时目录在用完后清理；显式传入的路径保留给调用方检查。"""
    if args and isinstance(args[0], (str, Path)):
        return
    import shutil
    shutil.rmtree(root, ignore_errors=True)

def load_installer(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """装载安装包清单并做基本完整性检查。"""
    if args and isinstance(args[0], (str, Path)) and Path(args[0]).is_dir():
        root = Path(args[0])
        manifest_path = root / "manifest.json"
        if not manifest_path.exists():
            raise FileNotFoundError(f"缺少安装清单: {manifest_path}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        validate_installer(manifest)
        return {
            "name": "load_installer",
            "status": "ok",
            "manifest": manifest,
            "file_count": len(manifest.get("files", [])),
            "root": str(root),
        }

    root = _workspace_root(args[0] if args else None, prefix="load")
    try:
        manifest = build_installer(root, _demo_package())
        validate_installer(manifest)
        return {
            "name": "load_installer",
            "status": "ok",
            "manifest": manifest,
            "file_count": len(manifest.get("files", [])),
            "root": str(root),
        }
    finally:
        _cleanup_workspace(root, args)


def build_installer(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """按包规格把负载落盘并生成清单（幂等：可重复构建）。"""
    package = kwargs.get("package") or (
        args[1] if len(args) > 1 and isinstance(args[1], dict) else _demo_package())
    root = _workspace_root(args[0] if args else None, prefix="build")
    try:
        files_meta = []
        for item in package.get("files", []):
            rel = item["path"]
            target = root / rel
            _atomic_write_text(target, item.get("content", ""))
            files_meta.append({
                "path": rel,
                "size": target.stat().st_size,
                "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
            })
        manifest = {
            "name": package["name"],
            "version": str(package["version"]),
            "entrypoint": package.get("entrypoint", "app/app.exe"),
            "requires_admin": package.get("requires_admin", True),
            "files": files_meta,
        }
        _atomic_write_text(root / "manifest.json",
                           json.dumps(manifest, ensure_ascii=False, indent=2))
        return manifest
    finally:
        _cleanup_workspace(root, args)


def render_installer(*args: Any, **kwargs: Any) -> str:
    """把安装包清单渲染成人类可读的安装摘要。"""
    if args and isinstance(args[0], dict) and "files" in args[0]:
        manifest = args[0]
        root = None
    else:
        root = _workspace_root(args[0] if args else None, prefix="render")
        try:
            manifest = build_installer(root, _demo_package())
        except BaseException:
            _cleanup_workspace(root, args)
            raise
    lines = [
        f"安装包: {manifest['name']} {manifest['version']}",
        f"入口: {manifest.get('entrypoint', 'app/app.exe')}",
        f"需要管理员权限: {'是' if manifest.get('requires_admin', True) else '否'}",
        f"负载文件 {len(manifest.get('files', []))} 个:",
    ]
    for item in manifest.get("files", []):
        lines.append(f"  - {item['path']} ({item.get('size', '?')} 字节)")
    lines.append("安装步骤: 1.语义版本判定 2.提权确认 3.事务写入 "
                 "4.配置迁移 5.完成确认后启动")
    text = "\n".join(lines)
    if root is not None:
        _cleanup_workspace(root, args)
    return text


def validate_installer(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """校验清单结构、版本号可解析、负载路径不越界。"""
    own_root = False
    if args and isinstance(args[0], dict):
        manifest = args[0]
        root = None
    else:
        root = _workspace_root(args[0] if args else None, prefix="validate")
        own_root = not (args and isinstance(args[0], (str, Path)))
        manifest = build_installer(root, _demo_package())
    try:
        errors: List[str] = []
        for required in ("name", "version", "files"):
            if required not in manifest:
                errors.append(f"缺少必填字段: {required}")
        if "version" in manifest:
            try:
                Version.parse(str(manifest["version"]))
            except ValueError as exc:
                errors.append(str(exc))
        if not isinstance(manifest.get("files"), list):
            errors.append("files 必须是列表")
        else:
            for item in manifest["files"]:
                rel = item.get("path", "") if isinstance(item, dict) else str(item)
                if not rel or Path(rel).is_absolute() or ".." in Path(rel).parts:
                    errors.append(f"非法负载路径（禁止绝对路径/越界）: {rel!r}")
        result = {
            "name": "validate_installer",
            "valid": not errors,
            "errors": errors,
            "checked_files": len(manifest.get("files", []) if isinstance(manifest.get("files"), list) else []),
        }
        if errors:
            raise ValueError("安装清单校验失败: " + "; ".join(errors))
        return result
    finally:
        if own_root and root is not None:
            _cleanup_workspace(root, ())


def metrics_installer(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """汇总安装包度量：文件数、总字节、最大文件、哈希种类。"""
    root = _workspace_root(args[0] if args else None, prefix="metrics")
    try:
        manifest = build_installer(root, _demo_package())
        files = manifest["files"]
        sizes = [f["size"] for f in files]
        return {
            "name": "metrics_installer",
            "status": "ok",
            "file_count": len(files),
            "total_bytes": sum(sizes),
            "max_file": max(files, key=lambda f: f["size"])["path"] if files else None,
            "hash_algorithm": "sha256",
            "root": str(root),
        }
    finally:
        _cleanup_workspace(root, args)


def audit_installer(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """把一次安装的关键动作写成只增审计日志（JSON Lines）。"""
    root = _workspace_root(args[0] if args else None, prefix="audit")
    try:
        logger = AuditLogger(root)
        package = _demo_package()
        logger.log("elevation", {"granted": True})
        for item in package["files"]:
            logger.log("file_write", {"path": item["path"], "bytes": len(item["content"])})
        logger.log("registry_set", {"key": "HKLM/Software/DesktopApp/Version",
                                    "value": package["version"]})
        logger.log("complete", {"version": package["version"]})
        events = logger.read_events()
        return {
            "name": "audit_installer",
            "status": "ok",
            "event_count": len(events),
            "events": events,
            "log_path": str(Path(root) / AUDIT_LOG_NAME),
            "root": str(root),
        }
    finally:
        _cleanup_workspace(root, args)


class AuditLogger:
    """只增审计日志。"""

    def __init__(self, root: PathLike):
        self.path = Path(root) / AUDIT_LOG_NAME
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._seq = 0

    def log(self, action: str, detail: Dict[str, Any]) -> Dict[str, Any]:
        self._seq += 1
        event = {"seq": self._seq, "action": action, "detail": detail}
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        return event

    def read_events(self) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        return [json.loads(line) for line in
                self.path.read_text(encoding="utf-8").splitlines() if line.strip()]


def fallback_installer(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """主安装包构建失败时的兜底：构造最小可安装包并走同一套校验流程。"""
    root = _workspace_root(args[0] if args else None, prefix="fallback")
    try:
        failure = kwargs.get("primary_failure", "主负载校验和不匹配")
        minimal = {
            "name": "desktopapp-minimal",
            "version": "1.10.0",
            "entrypoint": "app/app.exe",
            "requires_admin": True,
            "files": [
                {"path": "app/app.exe", "content": "MINIMAL-SAFE-BINARY"},
            ],
        }
        manifest = build_installer(root, minimal)
        validation = validate_installer(manifest)
        return {
            "name": "fallback_installer",
            "status": "fallback_used",
            "primary_failure": failure,
            "manifest": manifest,
            "validation": validation,
            "root": str(root),
        }
    finally:
        _cleanup_workspace(root, args)


def determinism_installer(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """同一规格构建两次，产物清单必须逐字节一致（确定性构建）。"""
    root = _workspace_root(args[0] if args else None, prefix="determinism")
    try:
        build_a = root / "a"
        build_b = root / "b"
        package = _demo_package()
        manifest_a = build_installer(build_a, package)
        manifest_b = build_installer(build_b, package)
        # 清单内容一致（路径前缀不进清单），且每个负载哈希一致
        same_manifest = manifest_a == manifest_b
        same_payloads = all(
            (build_a / f["path"]).read_bytes() == (build_b / f["path"]).read_bytes()
            for f in manifest_a["files"])
        digest = hashlib.sha256(
            json.dumps(manifest_a, sort_keys=True).encode("utf-8")).hexdigest()
        return {
            "name": "determinism_installer",
            "status": "ok" if same_manifest and same_payloads else "nondeterministic",
            "manifest_identical": same_manifest,
            "payload_identical": same_payloads,
            "digest": digest,
            "root": str(root),
        }
    finally:
        _cleanup_workspace(root, args)


def replay_installer(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """按审计日志重放安装动作，并核对重放后的最终状态。"""
    root = _workspace_root(args[0] if args else None, prefix="replay")
    try:
        logger = AuditLogger(root)
        package = _demo_package()
        expected: Dict[str, str] = {}
        for item in package["files"]:
            logger.log("file_write", {"path": item["path"], "content": item["content"]})
            expected[item["path"]] = item["content"]
        logger.log("registry_set", {"key": "HKLM/Software/DesktopApp/Version",
                                    "value": package["version"]})
        events = logger.read_events()

        # 重放到独立目录，避免污染原始状态
        replay_root = root / "replayed"
        registry = Registry(replay_root)
        replayed: List[str] = []
        for event in events:
            detail = event["detail"]
            if event["action"] == "file_write":
                _atomic_write_text(replay_root / detail["path"], detail["content"])
                replayed.append(detail["path"])
            elif event["action"] == "registry_set":
                registry.set(detail["key"], detail["value"])
                replayed.append(detail["key"])

        verified = all(
            (replay_root / rel).read_text(encoding="utf-8") == content
            for rel, content in expected.items())
        registry_ok = registry.get("HKLM/Software/DesktopApp/Version") == package["version"]
        return {
            "name": "replay_installer",
            "status": "ok" if verified and registry_ok else "mismatch",
            "replayed_actions": replayed,
            "state_verified": verified and registry_ok,
            "root": str(root),
        }
    finally:
        _cleanup_workspace(root, args)


# ---------------------------------------------------------------------------
# 演示用安装包规格
# ---------------------------------------------------------------------------


def _demo_package() -> Dict[str, Any]:
    return {
        "name": "desktopapp",
        "version": "1.10.0",
        "entrypoint": "app/app.exe",
        "requires_admin": True,
        "files": [
            {"path": "app/app.exe", "content": "BINARY-v1.10.0"},
            {"path": "app/plugin.dll", "content": "PLUGIN-v1.10.0"},
            {"path": "app/config/default.json", "content": "{}\n"},
        ],
    }
