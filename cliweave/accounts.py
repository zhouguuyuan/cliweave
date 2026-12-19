"""Account directory references, model routes, and minimal usage statistics; native authentication files are never read."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

AFFINITY_TTL = 6 * 3600
PROVIDERS = {"claude": "claude-official", "codex": "codex-official", "agy": "agy-native"}
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/\[\]-]{0,127}")


def identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("Identifiers require 1–96 letters, digits, dots, hyphens, or underscores")
    return value


def state_home():
    return Path(os.environ.get("CLIWEAVE_HOME", Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "cliweave"))


@dataclass(frozen=True)
class Account:
    id: str
    provider: str
    directory: str | None
    enabled: bool = True
    node_config: str | None = field(default=None, repr=False, compare=False)
    node_pool: tuple[str, ...] = field(default=(), repr=False, compare=False)
    egress_mode: str = field(default="sticky", compare=False)

    @property
    def environment(self):
        environment = {}
        if self.directory:
            key = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME", "agy": "CLIWEAVE_AGY_DATA_DIR"}[self.provider]
            environment[key] = self.directory
        from .nodes import fingerprint_environment
        environment.update(fingerprint_environment(self))
        return environment


@dataclass(frozen=True)
class Target:
    model: str
    account: Account
    alias: str
    registered_at: float

    @property
    def provider(self):
        return PROVIDERS[self.account.provider]


class PluginDenied(Exception):
    pass


class UnsupportedRouteOption(ValueError):
    """Otherwise eligible routes cannot enforce the requested native controls."""


class Store:
    def __init__(self, home=None):
        self._codex_limits = OrderedDict()
        self.home = Path(home or state_home()).expanduser().absolute()
        if self.home.is_symlink():
            raise ValueError("State directory must not be a symlink")
        if not self.home.exists():
            self.home.mkdir(parents=True, mode=0o700)
        self.path = self.home / "registry.sqlite3"
        if self.path.is_symlink():
            raise ValueError("Account database must not be a symlink")
        # Create a private file before initializing SQLite to avoid briefly exposing a permissive database.
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS accounts(
                    id TEXT PRIMARY KEY, provider TEXT NOT NULL, directory TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS nodes(
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, config TEXT NOT NULL UNIQUE);
                CREATE TABLE IF NOT EXISTS account_nodes(
                    account_id TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
                    node_id TEXT NOT NULL REFERENCES nodes(id));
                CREATE TABLE IF NOT EXISTS account_settings(
                    account_id TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
                    label TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '[]',
                    priority INTEGER NOT NULL DEFAULT 0, weight INTEGER NOT NULL DEFAULT 1,
                    egress_mode TEXT NOT NULL DEFAULT 'sticky');
                CREATE TABLE IF NOT EXISTS account_state(
                    account_id TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
                    auth TEXT, auth_checked REAL, quota TEXT,
                    cooldown_until REAL NOT NULL DEFAULT 0, last_error_code TEXT,
                    last_error_at REAL, last_success_at REAL);
                CREATE TABLE IF NOT EXISTS routes(
                    alias TEXT NOT NULL, account_id TEXT NOT NULL REFERENCES accounts(id),
                    model TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                    uses INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(alias, account_id));
                CREATE TABLE IF NOT EXISTS route_bindings(
                    alias TEXT NOT NULL, session_hash BLOB NOT NULL, account_id TEXT NOT NULL,
                    model TEXT NOT NULL, expires REAL NOT NULL, PRIMARY KEY(alias,session_hash),
                    FOREIGN KEY(alias,account_id) REFERENCES routes(alias,account_id) ON DELETE CASCADE);
                CREATE INDEX IF NOT EXISTS binding_load ON route_bindings(alias,account_id,model);
                CREATE INDEX IF NOT EXISTS binding_expiry ON route_bindings(expires);
                CREATE TABLE IF NOT EXISTS plugins(
                    id TEXT PRIMARY KEY, source TEXT NOT NULL, manifest TEXT NOT NULL,
                    hook TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS plugin_accounts(
                    plugin_id TEXT NOT NULL REFERENCES plugins(id) ON DELETE CASCADE,
                    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                    feature TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                    updated REAL NOT NULL, PRIMARY KEY(plugin_id, account_id, feature));
                CREATE TABLE IF NOT EXISTS policy_reports(
                    plugin_id TEXT PRIMARY KEY REFERENCES plugins(id) ON DELETE CASCADE, report TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS policy_resets(
                    account_id TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
                    window_key TEXT NOT NULL, outcome TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS usage(
                    account_id TEXT NOT NULL, alias TEXT NOT NULL, outcome TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0, updated REAL NOT NULL,
                    known_usage_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(account_id, alias, outcome));
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(usage)")}
            for column in ("known_usage_count", "cache_known_count", "cache_measured_input_tokens", "cache_read_input_tokens"):
                if column not in columns:
                    db.execute(f"ALTER TABLE usage ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
            settings_columns = {row[1] for row in db.execute("PRAGMA table_info(account_settings)")}
            if "egress_mode" not in settings_columns:
                db.execute("ALTER TABLE account_settings ADD COLUMN egress_mode TEXT NOT NULL DEFAULT 'sticky'")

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
            raise ValueError("Unknown key type")
        path = self.home / (kind + ".key")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            if path.is_symlink() or path.stat().st_mode & 0o077:
                raise ValueError("Gateway key must be a private regular file, not a symlink")
        else:
            with os.fdopen(fd, "w") as stream:
                stream.write(secrets.token_urlsafe(32) + "\n")
        value = path.read_text().strip()
        if len(value) < 32:
            raise ValueError("Gateway key is too short")
        return value

    @staticmethod
    def _network_enabled(db):
        return db.execute("SELECT 1 FROM plugins WHERE enabled=1 AND hook='network' LIMIT 1").fetchone() is not None

    def nodes(self):
        with self.db() as db:
            if not self._network_enabled(db):
                raise ValueError("Account egress nodes require an enabled network plugin")
            return [dict(row) for row in db.execute("SELECT id,name FROM nodes ORDER BY rowid")]

    @staticmethod
    def _node_pool(db):
        return tuple(row[0] for row in db.execute("SELECT config FROM nodes ORDER BY rowid"))

    @staticmethod
    def _check_egress_mode(mode):
        if mode not in {"sticky", "random"}:
            raise ValueError("egress_mode must be sticky or random")
        return mode

    def import_nodes(self, nodes):
        with self.db() as db:
            if not self._network_enabled(db):
                raise ValueError("Account egress nodes require an enabled network plugin")
            result = []
            for node in nodes:
                config = json.dumps(node, sort_keys=True, ensure_ascii=False, allow_nan=False)
                db.execute("INSERT INTO nodes VALUES(?,?,?) ON CONFLICT(config) DO NOTHING",
                           (secrets.token_hex(12), node["name"], config))
                result.append(dict(db.execute("SELECT id,name FROM nodes WHERE config=?", (config,)).fetchone()))
            return result

    def remove_node(self, node_id):
        with self.db() as db:
            if not self._network_enabled(db):
                raise ValueError("Account egress nodes require an enabled network plugin")
            try:
                if not db.execute("DELETE FROM nodes WHERE id=?", (node_id,)).rowcount:
                    raise ValueError("Node does not exist")
            except sqlite3.IntegrityError as exc:
                raise ValueError("Unassign this node from all accounts before deleting it") from exc

    @staticmethod
    def _bind_node(db, account_id, node_id):
        if node_id is None:
            db.execute("DELETE FROM account_nodes WHERE account_id=?", (account_id,))
            return
        if not Store._network_enabled(db):
            raise ValueError("Account egress nodes require an enabled network plugin")
        identifier(node_id)
        if not db.execute("SELECT 1 FROM nodes WHERE id=?", (node_id,)).fetchone():
            raise ValueError("Node does not exist; refresh the node list")
        db.execute("INSERT OR REPLACE INTO account_nodes VALUES(?,?)", (account_id, node_id))

    def add_account(self, account_id, provider, directory=None, node_id=None, egress_mode=None):
        identifier(account_id)
        if provider not in PROVIDERS:
            raise ValueError("provider must be claude, codex, or agy")
        if egress_mode is not None:
            self._check_egress_mode(egress_mode)
        if directory is not None:
            if not isinstance(directory, str) or not Path(directory).expanduser().is_absolute():
                raise ValueError("Native account directory must be an absolute path")
            path = Path(directory).expanduser().resolve()
            if not path.is_dir():
                raise ValueError("Native directory does not exist; run account add --isolated or specify an existing directory")
            directory = str(path)
        try:
            with self.db() as db:
                # Do not present one directory as two independently isolated accounts.
                if db.execute("SELECT 1 FROM accounts WHERE provider=? AND directory IS ?", (provider, directory)).fetchone():
                    raise ValueError("This native directory is already registered; accounts are not duplicated")
                db.execute("INSERT INTO accounts VALUES(?,?,?,?,?)", (account_id, provider, directory, 1, time.time()))
                if egress_mode == "random" and not self._network_enabled(db):
                    raise ValueError("Random egress requires an enabled network plugin")
                if egress_mode is not None:
                    db.execute("INSERT INTO account_settings(account_id,egress_mode) VALUES(?,?) "
                               "ON CONFLICT(account_id) DO UPDATE SET egress_mode=excluded.egress_mode",
                               (account_id, egress_mode))
                if node_id is not None:
                    self._bind_node(db, account_id, node_id)
        except sqlite3.IntegrityError as exc:
            raise ValueError("Account ID already exists") from exc
        return self.account(account_id)

    def account(self, account_id):
        with self.db() as db:
            row = db.execute("""SELECT a.*,n.config,COALESCE(s.egress_mode,'sticky') AS egress_mode FROM accounts a
                LEFT JOIN account_nodes b ON b.account_id=a.id LEFT JOIN nodes n ON n.id=b.node_id
                LEFT JOIN account_settings s ON s.account_id=a.id WHERE a.id=?""", (account_id,)).fetchone()
            if row is None:
                raise ValueError("Account does not exist")
            mode = self._check_egress_mode(row["egress_mode"] or "sticky")
            pool = self._node_pool(db) if mode == "random" else ()
        return Account(row["id"], row["provider"], row["directory"], bool(row["enabled"]),
                       row["config"], pool, mode)

    def accounts(self):
        with self.db() as db:
            rows = db.execute("""SELECT a.*,s.label,s.tags,s.priority,s.weight,COALESCE(s.egress_mode,'sticky') AS egress_mode,
                t.auth,t.auth_checked,t.quota,
                t.cooldown_until,t.last_error_code,t.last_error_at,t.last_success_at,n.id AS node_id,n.name AS node_name FROM accounts a
                LEFT JOIN account_nodes b ON b.account_id=a.id LEFT JOIN nodes n ON n.id=b.node_id
                LEFT JOIN account_settings s ON s.account_id=a.id LEFT JOIN account_state t ON t.account_id=a.id
                ORDER BY a.created,a.id""").fetchall()
        result = []
        for row in rows:
            value = dict(row)
            value.update(enabled=bool(value["enabled"]), label=value["label"] or value["id"],
                         tags=json.loads(value["tags"] or "[]"), priority=value["priority"] or 0, weight=value["weight"] or 1)
            auth = json.loads(value.pop("auth") or "{}")
            value["authentication"] = auth.get("status", "unknown") if time.time() - (value["auth_checked"] or 0) <= 300 else "unknown"
            value["quota"] = json.loads(value["quota"] or "null")
            if value["quota"]:
                value["quota"]["stale"] = time.time() - value["quota"].get("checked_at", 0) > 300
            value["cooldown_until"] = value["cooldown_until"] or 0
            value["generation_verified"] = value["last_success_at"] is not None
            result.append(value)
        return result

    def enable(self, account_id, enabled):
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        self.account(account_id)
        with self.db() as db:
            db.execute("UPDATE accounts SET enabled=? WHERE id=?", (int(enabled), account_id))

    def remove(self, account_id):
        self.account(account_id)
        with self.db() as db:
            db.execute("DELETE FROM routes WHERE account_id=?", (account_id,))
            db.execute("DELETE FROM accounts WHERE id=?", (account_id,))
        # Intentionally preserve native directories, sign-in sessions, and historical usage.

    def route(self, alias, account_id, model, enabled=True):
        if not isinstance(alias, str) or not MODEL.fullmatch(alias):
            raise ValueError("Invalid model alias")
        if not isinstance(model, str) or not MODEL.fullmatch(model):
            raise ValueError("Invalid native model ID")
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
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

    def select(self, alias, *, session_id=None, required: Target | None = None, request_meta=None, provider_error=None,
               live_load=None):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if request_meta is not None:
                from .market import blocked_by
                if plugin_id := blocked_by(db, {'alias': alias, **request_meta}):
                    raise PluginDenied(plugin_id)
            # Reserve the route atomically without holding the account lock during inference.
            sid = hashlib.sha256(session_id.encode()).digest() if session_id else None
            now = time.time()
            if sid:
                db.execute("DELETE FROM route_bindings WHERE expires<=?", (now,))
            # Active processes are owned by the serving app, not the persistent affinity table.
            db.create_function("live_sessions", 1, (live_load or {}).get, deterministic=True)
            candidates = db.execute("""SELECT r.*,a.provider,a.directory,a.created,t.quota,t.cooldown_until,n.config,
                COALESCE(s.egress_mode,'sticky') AS egress_mode,
                CASE WHEN :sid IS NOT NULL THEN (SELECT count(*) FROM route_bindings b
                    WHERE b.alias=r.alias AND b.account_id=a.id AND b.model=r.model) END AS binding_count
                FROM routes r LEFT JOIN route_bindings pinned ON pinned.alias=r.alias
                    AND pinned.session_hash=:sid AND pinned.account_id=r.account_id AND pinned.model=r.model
                JOIN accounts a ON a.id=r.account_id LEFT JOIN account_settings s ON s.account_id=a.id
                LEFT JOIN account_nodes b ON b.account_id=a.id LEFT JOIN nodes n ON n.id=b.node_id
                LEFT JOIN account_state t ON t.account_id=a.id WHERE r.alias=:alias AND r.enabled=1 AND a.enabled=1
                ORDER BY pinned.session_hash IS NOT NULL DESC,COALESCE(s.priority,0) DESC,
                    COALESCE(live_sessions(a.id),0),binding_count,
                    CAST(r.uses AS REAL)/COALESCE(s.weight,1),a.id""", {"alias": alias, "sid": sid})
            incompatible = {}
            node_pool = None
            for row in candidates:
                mode = self._check_egress_mode(row["egress_mode"] or "sticky")
                if mode == "random":
                    if node_pool is None:
                        node_pool = self._node_pool(db)
                    pool = node_pool
                else:
                    pool = ()
                account = Account(row["account_id"], row["provider"], row["directory"],
                                  node_config=row["config"], node_pool=pool, egress_mode=mode)
                target = Target(row["model"], account, alias, row["created"])
                # Rebuilding under the same name is not the original registration; verify within the same transaction before accounting.
                if required is not None and target != required:
                    continue
                if not self._eligible(row):
                    continue
                if provider_error and (reason := provider_error(account.provider)):
                    incompatible[account.provider] = reason
                    continue
                if sid:
                    db.execute("""INSERT INTO route_bindings VALUES(?,?,?,?,?)
                        ON CONFLICT(alias,session_hash) DO UPDATE SET account_id=excluded.account_id,
                            model=excluded.model,expires=excluded.expires""",
                        (alias, sid, account.id, target.model, now + AFFINITY_TTL))
                db.execute("UPDATE routes SET uses=uses+1 WHERE alias=? AND account_id=?", (alias, account.id))
                return target
            if incompatible:
                raise UnsupportedRouteOption("; ".join(incompatible.values()))
            raise ValueError("Model alias does not exist, or its account is disabled, cooling down locally, or restricted by native quota")

    def frontend_targets(self, alias):
        # 前端只需已启用的模型身份，不应提前选账号、加载节点或增加路由计数。
        with self.db() as db:
            return {(r[0], r[1]) for r in db.execute("""SELECT DISTINCT a.provider,r.model FROM routes r
                JOIN accounts a ON a.id=r.account_id WHERE r.alias=? AND r.enabled=1 AND a.enabled=1""", (alias,))}

    def models(self):
        with self.db() as db:
            return [r[0] for r in db.execute("""SELECT DISTINCT r.alias FROM routes r JOIN accounts a
                ON a.id=r.account_id WHERE r.enabled=1 AND a.enabled=1 ORDER BY r.alias""")]

    def record(self, target, outcome, usage=None):
        usage = usage if isinstance(usage, dict) else {}
        tokens = [usage.get(k) if type(usage.get(k)) is int and usage[k] >= 0 else 0 for k in ("input_tokens", "output_tokens")]
        tokens[0] += sum(usage[k] for k in ("cache_read_input_tokens", "cache_creation_input_tokens") if type(usage.get(k)) is int and usage[k] >= 0)
        with self.db() as db:
            known = int(all(type(usage.get(k)) is int and usage[k] >= 0 for k in ("input_tokens", "output_tokens")))
            measured = all(type(usage.get(k)) is int and usage[k] >= 0 for k in ("input_tokens", "cache_read_input_tokens"))
            created = usage.get("cache_creation_input_tokens", 0)
            measured = measured and type(created) is int and created >= 0
            db.execute("""INSERT INTO usage(account_id,alias,outcome,count,input_tokens,output_tokens,updated,known_usage_count,
                cache_known_count,cache_measured_input_tokens,cache_read_input_tokens)
                VALUES(?,?,?,1,?,?,?,?,?,?,?) ON CONFLICT(account_id,alias,outcome)
                DO UPDATE SET count=count+1,input_tokens=input_tokens+excluded.input_tokens,
                output_tokens=output_tokens+excluded.output_tokens,updated=excluded.updated,
                known_usage_count=known_usage_count+excluded.known_usage_count,
                cache_known_count=cache_known_count+excluded.cache_known_count,
                cache_measured_input_tokens=cache_measured_input_tokens+excluded.cache_measured_input_tokens,
                cache_read_input_tokens=cache_read_input_tokens+excluded.cache_read_input_tokens""",
                (target.account.id, target.alias, outcome, *tokens, time.time(), known, int(measured),
                 tokens[0] if measured else 0, usage["cache_read_input_tokens"] if measured else 0))

    def statistics(self):
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM usage ORDER BY account_id,alias,outcome")]

    @staticmethod
    def _eligible(row):
        if (row["cooldown_until"] or 0) > time.time():
            return False
        quota = json.loads(row["quota"] or "null")
        if not quota:
            return True
        if quota.get("ordinary_usage_allowed") is False:
            return False
        return not any(w.get("scope") == "account" and w.get("remaining_percent") == 0
                       and (w.get("resets_at") or 0) > time.time() for w in quota.get("windows", []))

    def configure_account(self, account_id, changes):
        self.account(account_id)
        if not isinstance(changes, dict) or set(changes) - {"label", "tags", "priority", "weight", "enabled", "node_id", "egress_mode"}:
            raise ValueError("Account fields are limited to label, tags, priority, weight, enabled, node_id, and egress_mode")
        if "egress_mode" in changes:
            self._check_egress_mode(changes["egress_mode"])
        if "label" in changes and (not isinstance(changes["label"], str) or not 0 <= len(changes["label"]) <= 120):
            raise ValueError("label must be text of at most 120 characters; leave blank to use the account ID")
        if "tags" in changes and (not isinstance(changes["tags"], list) or len(changes["tags"]) > 16
                or any(not isinstance(t, str) or not 1 <= len(t) <= 32 for t in changes["tags"])):
            raise ValueError("tags must contain at most 16 short text labels")
        for key, low, high in (("priority", -100, 100), ("weight", 1, 100)):
            if key in changes and (type(changes[key]) is not int or not low <= changes[key] <= high):
                raise ValueError(f"{key} must be an integer from {low} to {high}")
        if "enabled" in changes and type(changes["enabled"]) is not bool:
            raise ValueError("enabled must be a boolean")
        with self.db() as db:
            if changes.get("egress_mode") == "random" and not self._network_enabled(db):
                raise ValueError("Random egress requires an enabled network plugin")
            db.execute("INSERT OR IGNORE INTO account_settings(account_id) VALUES(?)", (account_id,))
            for key, value in changes.items():
                if key == "node_id":
                    self._bind_node(db, account_id, value)
                elif key == "enabled":
                    db.execute("UPDATE accounts SET enabled=? WHERE id=?", (int(value), account_id))
                else:
                    db.execute(f"UPDATE account_settings SET {key}=? WHERE account_id=?",
                               (json.dumps(value, ensure_ascii=False) if key == "tags" else value, account_id))

    def save_auth(self, account_id, value):
        self.account(account_id)
        safe = {"status": value.get("status", "unknown"), "authentication_status": value.get("authentication_status")}
        with self.db() as db:
            db.execute("""INSERT INTO account_state(account_id,auth,auth_checked) VALUES(?,?,?) ON CONFLICT(account_id)
                DO UPDATE SET auth=excluded.auth,auth_checked=excluded.auth_checked""", (account_id, json.dumps(safe), time.time()))

    def save_quota(self, account_id, value):
        self.account(account_id)
        with self.db() as db:
            old = db.execute("SELECT quota FROM account_state WHERE account_id=?", (account_id,)).fetchone()
            previous = json.loads(old[0] or "null") if old else None
            if previous and previous.get("ordinary_usage_allowed") is False and value.get("ordinary_usage_allowed") is None:
                value = {**value, "ordinary_usage_allowed": False}
            if value.get("status") != "known" and previous and previous.get("windows"):
                value = {**previous, "refresh_error": value.get("error", value.get("status")), "refresh_attempt_at": time.time()}
            db.execute("""INSERT INTO account_state(account_id,quota) VALUES(?,?) ON CONFLICT(account_id)
                DO UPDATE SET quota=excluded.quota""", (account_id, json.dumps(value, ensure_ascii=False)))
        return value

    def codex_rate_limits(self):
        if not self._codex_limits:
            return {}
        with self.db() as db:
            active = db.execute("SELECT id,created FROM accounts WHERE provider='codex'")
            return {name: self._codex_limits[name, created] for name, created in active
                    if (name, created) in self._codex_limits}

    def observe_session(self, session):
        # Passive reports can omit windows and admission flags. Never replace routing quota with them.
        if report := getattr(session, 'codex_limits', None):
            key = session.target.account.id, session.target.registered_at
            previous = self._codex_limits.get(key)
            if not previous or report['checked_at'] > previous['checked_at']:
                self._codex_limits[key] = report
                self._codex_limits.move_to_end(key)
                if len(self._codex_limits) > 256:
                    self._codex_limits.popitem(last=False)
        if getattr(session, "rate_limits", None) and session.target.account.provider == "claude":
            from .quotas import claude_observation
            with self.db() as db:
                exists = db.execute("SELECT 1 FROM accounts WHERE id=?", (session.target.account.id,)).fetchone()
            if exists:
                self.save_quota(session.target.account.id, claude_observation(session.rate_limits))

    def note_result(self, target, *, error=None, success=False):
        code = error.get("error", {}).get("code") if isinstance(error, dict) else None
        code = code[:96] if isinstance(code, str) else None
        reset = error.get("resets_at") if isinstance(error, dict) else None
        quota_error = code in {"rate_limit", "rate_limit_error", "native_quota_rejected"}
        until = (reset if type(reset) in {int, float} and reset > time.time() else time.time() + 60) if quota_error else 0
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO account_state(account_id) SELECT id FROM accounts WHERE id=?", (target.account.id,))
            if success:
                db.execute("UPDATE account_state SET last_success_at=? WHERE account_id=?", (time.time(), target.account.id))
            elif code:
                db.execute("UPDATE account_state SET last_error_code=?,last_error_at=?,cooldown_until=MAX(cooldown_until,?) WHERE account_id=?",
                           (code, time.time(), until, target.account.id))

    def bulk(self, account_ids, action):
        if (not isinstance(account_ids, list) or not 1 <= len(account_ids) <= 100
                or any(not isinstance(v, str) for v in account_ids) or len(set(account_ids)) != len(account_ids)):
            raise ValueError("Select 1–100 distinct accounts")
        if action not in {"enable", "disable", "reset_state", "reset_usage", "remove"}:
            raise ValueError("Unknown bulk action")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if any(not db.execute("SELECT 1 FROM accounts WHERE id=?", (value,)).fetchone() for value in account_ids):
                raise ValueError("Selection contains a removed account; no actions were applied")
            for account_id in account_ids:
                if action in {"enable", "disable"}:
                    db.execute("UPDATE accounts SET enabled=? WHERE id=?", (int(action == "enable"), account_id))
                elif action == "reset_state":
                    # Clear only local errors, cooldowns, and routing counters; preserve provider quota and disabled status.
                    db.execute("UPDATE account_state SET cooldown_until=0,last_error_code=NULL,last_error_at=NULL WHERE account_id=?", (account_id,))
                    db.execute("UPDATE routes SET uses=0 WHERE account_id=?", (account_id,))
                elif action == "reset_usage":
                    db.execute("DELETE FROM usage WHERE account_id=?", (account_id,))
                else:
                    db.execute("DELETE FROM routes WHERE account_id=?", (account_id,))
                    db.execute("DELETE FROM accounts WHERE id=?", (account_id,))
        return {"action": action, "affected": len(account_ids), "provider_limits_reset": False, "native_credentials_deleted": False}

    def export(self):
        return json.dumps({"accounts": self.accounts(), "routes": self.routes()}, ensure_ascii=False)
