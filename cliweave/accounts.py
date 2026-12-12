"""账号目录引用、模型路由与最小使用统计；不读取原生认证文件。"""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

PROVIDERS = {"claude": "claude-official", "codex": "codex-official", "agy": "agy-native"}
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/\[\]-]{0,127}")


def identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("标识须为1–96位字母、数字、点、横线或下划线")
    return value


def state_home():
    return Path(os.environ.get("CLIWEAVE_HOME", Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "cliweave"))


@dataclass(frozen=True)
class Account:
    id: str
    provider: str
    directory: str | None
    enabled: bool = True

    @property
    def environment(self):
        if not self.directory:
            return {}
        key = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME", "agy": "CLIWEAVE_AGY_DATA_DIR"}[self.provider]
        return {key: self.directory}


@dataclass(frozen=True)
class Target:
    model: str
    account: Account
    alias: str

    @property
    def provider(self):
        return PROVIDERS[self.account.provider]


class Store:
    def __init__(self, home=None):
        self.home = Path(home or state_home()).expanduser().absolute()
        if self.home.is_symlink():
            raise ValueError("状态目录不能是符号链接")
        if not self.home.exists():
            self.home.mkdir(parents=True, mode=0o700)
        self.path = self.home / "registry.sqlite3"
        if self.path.is_symlink():
            raise ValueError("账号数据库不能是符号链接")
        # 首次建库之前创建私有文件，避免 SQLite 短暂产生宽权限数据库。
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS accounts(
                    id TEXT PRIMARY KEY, provider TEXT NOT NULL, directory TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS routes(
                    alias TEXT NOT NULL, account_id TEXT NOT NULL REFERENCES accounts(id),
                    model TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                    uses INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(alias, account_id));
                CREATE TABLE IF NOT EXISTS usage(
                    account_id TEXT NOT NULL, alias TEXT NOT NULL, outcome TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0, updated REAL NOT NULL,
                    known_usage_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(account_id, alias, outcome));
            """)
            if "known_usage_count" not in {row[1] for row in db.execute("PRAGMA table_info(usage)")}:
                db.execute("ALTER TABLE usage ADD COLUMN known_usage_count INTEGER NOT NULL DEFAULT 0")

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def key(self, kind):
        if kind not in {"client", "management"}:
            raise ValueError("未知密钥类型")
        path = self.home / (kind + ".key")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            if path.is_symlink() or path.stat().st_mode & 0o077:
                raise ValueError("网关密钥必须是私有普通文件，不能为符号链接")
        else:
            with os.fdopen(fd, "w") as stream:
                stream.write(secrets.token_urlsafe(32) + "\n")
        value = path.read_text().strip()
        if len(value) < 32:
            raise ValueError("网关密钥长度不足")
        return value

    def add_account(self, account_id, provider, directory=None):
        identifier(account_id)
        if provider not in PROVIDERS:
            raise ValueError("provider 仅支持 claude、codex、agy")
        if directory is not None:
            if not isinstance(directory, str) or not Path(directory).expanduser().is_absolute():
                raise ValueError("原生账号目录须为绝对路径")
            path = Path(directory).expanduser().resolve()
            if not path.is_dir():
                raise ValueError("原生目录不存在；先通过 account add --isolated 创建或指定已有目录")
            directory = str(path)
        try:
            with self.db() as db:
                # 不把同一目录伪装为两个可隔离账号。
                if db.execute("SELECT 1 FROM accounts WHERE provider=? AND directory IS ?", (provider, directory)).fetchone():
                    raise ValueError("该原生目录已经登记；不会复制账号")
                db.execute("INSERT INTO accounts VALUES(?,?,?,?,?)", (account_id, provider, directory, 1, time.time()))
        except sqlite3.IntegrityError as exc:
            raise ValueError("账号标识已存在") from exc
        return self.account(account_id)

    def account(self, account_id):
        with self.db() as db:
            row = db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        if row is None:
            raise ValueError("账号不存在")
        return Account(row["id"], row["provider"], row["directory"], bool(row["enabled"]))

    def accounts(self):
        with self.db() as db:
            return [{**dict(row), "enabled": bool(row["enabled"]), "authentication": "unknown", "generation_verified": False}
                    for row in db.execute("SELECT * FROM accounts ORDER BY created,id")]

    def enable(self, account_id, enabled):
        if type(enabled) is not bool:
            raise ValueError("enabled 必须为布尔值")
        self.account(account_id)
        with self.db() as db:
            db.execute("UPDATE accounts SET enabled=? WHERE id=?", (int(enabled), account_id))

    def remove(self, account_id):
        self.account(account_id)
        with self.db() as db:
            db.execute("DELETE FROM routes WHERE account_id=?", (account_id,))
            db.execute("DELETE FROM accounts WHERE id=?", (account_id,))
        # 刻意不删除原生目录、登录或历史使用统计。

    def route(self, alias, account_id, model, enabled=True):
        if not isinstance(alias, str) or not MODEL.fullmatch(alias):
            raise ValueError("模型别名无效")
        if not isinstance(model, str) or not MODEL.fullmatch(model):
            raise ValueError("原生模型标识无效")
        if type(enabled) is not bool:
            raise ValueError("enabled 必须为布尔值")
        self.account(account_id)
        with self.db() as db:
            db.execute("""INSERT INTO routes(alias,account_id,model,enabled) VALUES(?,?,?,?)
                ON CONFLICT(alias,account_id) DO UPDATE SET model=excluded.model,enabled=excluded.enabled""",
                (alias, account_id, model, int(enabled)))

    def routes(self):
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM routes ORDER BY alias,account_id")]

    def unroute(self, alias, account_id):
        with self.db() as db:
            db.execute("DELETE FROM routes WHERE alias=? AND account_id=?", (alias, account_id))

    def select(self, alias):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT r.*,a.provider,a.directory FROM routes r JOIN accounts a ON a.id=r.account_id
                WHERE r.alias=? AND r.enabled=1 AND a.enabled=1 ORDER BY r.uses,a.id LIMIT 1""", (alias,)).fetchone()
            if row is None:
                raise ValueError("模型别名不存在或没有启用的账号")
            db.execute("UPDATE routes SET uses=uses+1 WHERE alias=? AND account_id=?", (alias, row["account_id"]))
            return Target(row["model"], Account(row["account_id"], row["provider"], row["directory"]), alias)

    def models(self):
        with self.db() as db:
            return [r[0] for r in db.execute("""SELECT DISTINCT r.alias FROM routes r JOIN accounts a
                ON a.id=r.account_id WHERE r.enabled=1 AND a.enabled=1 ORDER BY r.alias""")]

    def record(self, target, outcome, usage=None):
        usage = usage if isinstance(usage, dict) else {}
        tokens = [usage.get(k) if type(usage.get(k)) is int and usage[k] >= 0 else 0 for k in ("input_tokens", "output_tokens")]
        with self.db() as db:
            known = int(all(type(usage.get(k)) is int and usage[k] >= 0 for k in ("input_tokens", "output_tokens")))
            db.execute("""INSERT INTO usage(account_id,alias,outcome,count,input_tokens,output_tokens,updated,known_usage_count)
                VALUES(?,?,?,1,?,?,?,?) ON CONFLICT(account_id,alias,outcome)
                DO UPDATE SET count=count+1,input_tokens=input_tokens+excluded.input_tokens,
                output_tokens=output_tokens+excluded.output_tokens,updated=excluded.updated,
                known_usage_count=known_usage_count+excluded.known_usage_count""",
                (target.account.id, target.alias, outcome, *tokens, time.time(), known))

    def statistics(self):
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM usage ORDER BY account_id,alias,outcome")]

    def export(self):
        return json.dumps({"accounts": self.accounts(), "routes": self.routes()}, ensure_ascii=False)
