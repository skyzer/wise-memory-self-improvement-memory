"""Multi-tenant SQLite & PostgreSQL persistence layer with composite tenant foreign keys.

All SQL uses strictly parameterized queries with zero string interpolation of
user values.  SQLite runs in WAL mode with ``PRAGMA foreign_keys = ON``;
PostgreSQL uses ``psycopg`` (optional ``[postgres]`` extra) with clean ``?`` ->
``%s`` placeholder translation.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from wisemem.core import (
    ConflictError,
    SimError,
    TIME_FORMAT,
    _prediction_identity,
    attempt_sha256,
    validate_attempt,
)


class PreconditionFailedError(ConflictError):
    """Conditional HTTP If-Match / If-None-Match check failed (HTTP 412)."""


class AttemptConflictError(ConflictError):
    """Attempt modification conflicted with existing record (HTTP 409)."""


class QuotaExceededError(SimError):
    """Repository attempt quota exceeded."""


TIME_FORMAT_MICROS = "%Y-%m-%dT%H:%M:%S.%fZ"

_VALID_PG_ISOLATIONS = frozenset({
    "READ COMMITTED",
    "REPEATABLE READ",
    "SERIALIZABLE",
})

_TERMINAL_SUB_STATUSES = frozenset({"canceled", "incomplete_expired"})
_LIVE_SUB_STATUSES = frozenset({"active", "trialing", "past_due"})
_SUB_STATUS_RANK: dict[str, int] = {
    "pending_payment": 1,
    "incomplete": 1,
    "unpaid": 2,
    "trialing": 3,
    "active": 4,
    "paused": 5,
    "past_due": 6,
    "payment_failed": 8,
    "incomplete_expired": 10,
    "canceled": 10,
}


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime(TIME_FORMAT)


def utc_now_micros() -> str:
    return datetime.now(timezone.utc).strftime(TIME_FORMAT_MICROS)


def extract_recorded_model(attempt: Mapping[str, Any]) -> str | None:
    measured = attempt.get("measured")
    if not isinstance(measured, Mapping):
        return None
    setting = measured.get("setting")
    if not isinstance(setting, Mapping):
        return None
    for ns in ("instrument", "labels"):
        section = setting.get(ns)
        if isinstance(section, Mapping):
            val = section.get("model")
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def compute_kept_state(attempt: Mapping[str, Any]) -> str:
    decided = attempt.get("decided")
    if decided is None:
        return "unmeasured"
    return "kept" if decided["kept"] else "dropped"


_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS orgs (
        id TEXT PRIMARY KEY,
        slug TEXT NOT NULL UNIQUE,
        plan TEXT NOT NULL DEFAULT 'free',
        stripe_customer_id TEXT UNIQUE,
        stripe_subscription_id TEXT UNIQUE,
        subscription_status TEXT NOT NULL DEFAULT 'active',
        stripe_last_event_created BIGINT NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS api_keys (
        id TEXT PRIMARY KEY,
        org_id TEXT NOT NULL,
        key_hash TEXT NOT NULL UNIQUE,
        role TEXT NOT NULL CHECK(role IN ('read','write','admin')),
        name TEXT NOT NULL,
        expires_at TEXT,
        revoked_at TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY (org_id) REFERENCES orgs(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS repos (
        org_id TEXT NOT NULL,
        repo_id TEXT NOT NULL,
        full_name TEXT NOT NULL,
        github_repo_id BIGINT,
        installation_id BIGINT,
        public_pr_comments_enabled INTEGER NOT NULL DEFAULT 0,
        comment_detail_level TEXT NOT NULL DEFAULT 'aggregate' CHECK(comment_detail_level IN ('aggregate','detailed')),
        PRIMARY KEY (org_id, repo_id),
        UNIQUE (org_id, full_name),
        FOREIGN KEY (org_id) REFERENCES orgs(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS attempts (
        org_id TEXT NOT NULL,
        repo_id TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        problem TEXT NOT NULL,
        kept_state TEXT NOT NULL CHECK(kept_state IN ('kept','dropped','unmeasured')),
        recorded_model TEXT,
        etag TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (org_id, repo_id, attempt_id),
        FOREIGN KEY (org_id, repo_id) REFERENCES repos(org_id, repo_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_attempts_org_repo_problem
    ON attempts (org_id, repo_id, problem)
    """,
    """
    CREATE TABLE IF NOT EXISTS webhook_deliveries (
        provider TEXT NOT NULL,
        delivery_id TEXT NOT NULL,
        payload_sha256 TEXT NOT NULL,
        status TEXT NOT NULL,
        received_at TEXT NOT NULL,
        lease_token TEXT,
        lease_expires_at TEXT,
        PRIMARY KEY (provider, delivery_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS github_pr_comments (
        org_id TEXT NOT NULL,
        github_repo_id BIGINT NOT NULL,
        pr_number INTEGER NOT NULL,
        comment_id BIGINT NOT NULL,
        head_sha TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        lease_token TEXT,
        lease_expires_at TEXT,
        PRIMARY KEY (org_id, github_repo_id, pr_number),
        FOREIGN KEY (org_id) REFERENCES orgs(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stripe_subscriptions (
        org_id TEXT NOT NULL,
        subscription_id TEXT NOT NULL,
        plan TEXT,
        status TEXT NOT NULL,
        payment_confirmed INTEGER NOT NULL DEFAULT 0,
        checkout_payment_state TEXT NOT NULL DEFAULT 'none',
        checkout_event_created BIGINT NOT NULL DEFAULT 0,
        last_event_created BIGINT NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (org_id, subscription_id),
        FOREIGN KEY (org_id) REFERENCES orgs(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS workbench_reviews (
        org_id TEXT NOT NULL,
        repo_id TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        target_model TEXT NOT NULL,
        review_status TEXT NOT NULL CHECK(review_status IN ('pending_review','acknowledged','archived')),
        note TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (org_id, repo_id, attempt_id, target_model),
        FOREIGN KEY (org_id, repo_id, attempt_id) REFERENCES attempts(org_id, repo_id, attempt_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS scan_cache (
        github_repo_id BIGINT NOT NULL,
        head_sha TEXT NOT NULL,
        scanner_version TEXT NOT NULL,
        full_name TEXT NOT NULL,
        grade TEXT NOT NULL,
        report_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (github_repo_id, head_sha, scanner_version)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_scan_cache_full_name
    ON scan_cache (full_name, scanner_version, created_at)
    """,
)


_POSTGRES_COLUMN_MIGRATIONS: tuple[str, ...] = (
    "ALTER TABLE orgs ADD COLUMN IF NOT EXISTS stripe_last_event_created BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE webhook_deliveries ADD COLUMN IF NOT EXISTS lease_token TEXT",
    "ALTER TABLE webhook_deliveries ADD COLUMN IF NOT EXISTS lease_expires_at TEXT",
    "ALTER TABLE github_pr_comments ADD COLUMN IF NOT EXISTS lease_token TEXT",
    "ALTER TABLE github_pr_comments ADD COLUMN IF NOT EXISTS lease_expires_at TEXT",
    "ALTER TABLE stripe_subscriptions ADD COLUMN IF NOT EXISTS payment_confirmed INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE stripe_subscriptions ADD COLUMN IF NOT EXISTS checkout_payment_state TEXT NOT NULL DEFAULT 'none'",
    "ALTER TABLE stripe_subscriptions ADD COLUMN IF NOT EXISTS checkout_event_created BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE stripe_subscriptions ADD COLUMN IF NOT EXISTS last_event_created BIGINT NOT NULL DEFAULT 0",
)

_POSTGRES_BIGINT_MIGRATIONS: tuple[str, ...] = (
    "ALTER TABLE repos ALTER COLUMN github_repo_id TYPE BIGINT",
    "ALTER TABLE repos ALTER COLUMN installation_id TYPE BIGINT",
    "ALTER TABLE github_pr_comments ALTER COLUMN github_repo_id TYPE BIGINT",
    "ALTER TABLE github_pr_comments ALTER COLUMN comment_id TYPE BIGINT",
    "ALTER TABLE scan_cache ALTER COLUMN github_repo_id TYPE BIGINT",
    "ALTER TABLE orgs ALTER COLUMN stripe_last_event_created TYPE BIGINT",
    "ALTER TABLE stripe_subscriptions ALTER COLUMN checkout_event_created TYPE BIGINT",
    "ALTER TABLE stripe_subscriptions ALTER COLUMN last_event_created TYPE BIGINT",
)


class _CursorAdapter:
    """Normalizes cursor execution and dict row fetching across SQLite and PostgreSQL."""

    def __init__(self, conn: Any, dialect: str) -> None:
        self._conn = conn
        self._dialect = dialect

    def _adapt(self, sql: str) -> str:
        if self._dialect == "postgres":
            return sql.replace("?", "%s")
        return sql

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        adapted = self._adapt(sql)
        cur = self._conn.cursor()
        cur.execute(adapted, tuple(params))
        return cur

    def fetchone(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        cur = self.execute(sql, params)
        try:
            row = cur.fetchone()
            if row is None:
                return None
            cols = [desc[0] for desc in cur.description]
            return dict(zip(cols, row))
        finally:
            cur.close()

    def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        cur = self.execute(sql, params)
        try:
            rows = cur.fetchall()
            cols = [desc[0] for desc in cur.description]
            return [dict(zip(cols, row)) for row in rows]
        finally:
            cur.close()

    def iter_rows(self, sql: str, params: Sequence[Any] = ()) -> Iterator[dict[str, Any]]:
        """Stream rows lazily one by one without materializing the full result set in memory."""

        adapted = self._adapt(sql)
        if self._dialect == "postgres":
            try:
                cur = self._conn.cursor(name=f"wm_stream_{uuid.uuid4().hex[:12]}")
                if hasattr(cur, "itersize"):
                    cur.itersize = 1
            except TypeError:
                cur = self._conn.cursor()
        else:
            cur = self._conn.cursor()
        try:
            cur.execute(adapted, tuple(params))
            cols = [desc[0] for desc in cur.description] if cur.description else []
            while True:
                row = cur.fetchone()
                if row is None:
                    break
                if not cols and cur.description:
                    cols = [desc[0] for desc in cur.description]
                yield dict(zip(cols, row))
        finally:
            cur.close()


class Database:
    """Thread-safe multi-tenant repository supporting SQLite and PostgreSQL."""

    def __init__(self, database_url: str = "sqlite:///:memory:") -> None:
        self.database_url = database_url
        self._lock = threading.RLock()
        self._last_scan_ts: str = ""
        if database_url.startswith(("postgresql://", "postgres://")):
            self.dialect = "postgres"
            self._sqlite_path: str | None = None
            self._sqlite_conn: sqlite3.Connection | None = None
        else:
            self.dialect = "sqlite"
            if database_url.startswith("sqlite:///"):
                raw_path = database_url[len("sqlite:///"):]
            elif database_url.startswith("sqlite://"):
                raw_path = database_url[len("sqlite://"):]
            else:
                raw_path = database_url
            self._sqlite_path = raw_path or ":memory:"
            if self._sqlite_path != ":memory:":
                Path(self._sqlite_path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self._sqlite_path, check_same_thread=False, isolation_level=None)
            conn.execute("PRAGMA foreign_keys = ON")
            if self._sqlite_path != ":memory:":
                conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA busy_timeout = 5000")
            self._sqlite_conn = conn
        self.init_schema()

    def close(self) -> None:
        with self._lock:
            if self._sqlite_conn is not None:
                self._sqlite_conn.close()
                self._sqlite_conn = None

    def _next_scan_timestamp(self) -> str:
        with self._lock:
            cand = utc_now_micros()
            last_ts = getattr(self, "_last_scan_ts", "")
            if last_ts and cand <= last_ts:
                prev_dt = datetime.strptime(last_ts, TIME_FORMAT_MICROS).replace(tzinfo=timezone.utc)
                cand = (prev_dt + timedelta(microseconds=1)).strftime(TIME_FORMAT_MICROS)
            self._last_scan_ts = cand
            return cand

    @contextmanager
    def transaction(self, *, write: bool = False, isolation: str | None = None) -> Iterator[_CursorAdapter]:
        pg_iso: str | None = None
        if isolation is not None:
            pg_iso = isolation.strip().upper()
            if pg_iso not in _VALID_PG_ISOLATIONS:
                raise ValueError(f"unsupported transaction isolation level: {isolation!r}")
        if self.dialect == "sqlite":
            with self._lock:
                assert self._sqlite_conn is not None
                adapter = _CursorAdapter(self._sqlite_conn, "sqlite")
                begin_stmt = "BEGIN IMMEDIATE" if write else "BEGIN"
                self._sqlite_conn.execute(begin_stmt)
                try:
                    yield adapter
                except BaseException:
                    self._sqlite_conn.execute("ROLLBACK")
                    raise
                else:
                    self._sqlite_conn.execute("COMMIT")
        else:
            try:
                import psycopg  # type: ignore[import-not-found]
            except ImportError as exc:  # pragma: no cover - optional extra
                raise RuntimeError(
                    "PostgreSQL DATABASE_URL requires installing the postgres extra: pip install 'wisemem-saas[postgres]'"
                ) from exc
            with psycopg.connect(self.database_url, autocommit=False) as conn:
                adapter = _CursorAdapter(conn, "postgres")
                try:
                    if pg_iso is not None:
                        adapter.execute(f"SET TRANSACTION ISOLATION LEVEL {pg_iso}").close()
                    yield adapter
                except BaseException:
                    conn.rollback()
                    raise
                else:
                    conn.commit()

    def init_schema(self) -> None:
        with self.transaction(write=True) as cur:
            for stmt in _DDL_STATEMENTS:
                c = cur.execute(stmt)
                c.close()

            if self.dialect == "sqlite":
                org_cols = {row["name"] for row in cur.fetchall("PRAGMA table_info(orgs)")}
                if "stripe_last_event_created" not in org_cols:
                    cur.execute(
                        "ALTER TABLE orgs ADD COLUMN stripe_last_event_created INTEGER NOT NULL DEFAULT 0"
                    ).close()
                wd_cols = {row["name"] for row in cur.fetchall("PRAGMA table_info(webhook_deliveries)")}
                if "lease_token" not in wd_cols:
                    cur.execute("ALTER TABLE webhook_deliveries ADD COLUMN lease_token TEXT").close()
                if "lease_expires_at" not in wd_cols:
                    cur.execute("ALTER TABLE webhook_deliveries ADD COLUMN lease_expires_at TEXT").close()
                pr_cols = {row["name"] for row in cur.fetchall("PRAGMA table_info(github_pr_comments)")}
                if "lease_token" not in pr_cols:
                    cur.execute("ALTER TABLE github_pr_comments ADD COLUMN lease_token TEXT").close()
                if "lease_expires_at" not in pr_cols:
                    cur.execute("ALTER TABLE github_pr_comments ADD COLUMN lease_expires_at TEXT").close()
                ss_cols = {row["name"] for row in cur.fetchall("PRAGMA table_info(stripe_subscriptions)")}
                if "payment_confirmed" not in ss_cols:
                    cur.execute(
                        "ALTER TABLE stripe_subscriptions ADD COLUMN payment_confirmed INTEGER NOT NULL DEFAULT 0"
                    ).close()
                if "checkout_payment_state" not in ss_cols:
                    cur.execute(
                        "ALTER TABLE stripe_subscriptions ADD COLUMN checkout_payment_state TEXT NOT NULL DEFAULT 'none'"
                    ).close()
                if "checkout_event_created" not in ss_cols:
                    cur.execute(
                        "ALTER TABLE stripe_subscriptions ADD COLUMN checkout_event_created INTEGER NOT NULL DEFAULT 0"
                    ).close()
            else:
                for stmt in _POSTGRES_COLUMN_MIGRATIONS:
                    cur.execute(stmt).close()
                for stmt in _POSTGRES_BIGINT_MIGRATIONS:
                    cur.execute(stmt).close()

            dup_binding = cur.fetchone(
                """
                SELECT github_repo_id, installation_id, COUNT(*) AS cnt
                FROM repos
                WHERE github_repo_id IS NOT NULL AND installation_id IS NOT NULL
                GROUP BY github_repo_id, installation_id
                HAVING COUNT(*) > 1
                LIMIT 1
                """
            )
            if dup_binding is not None:
                raise SimError(
                    "ambiguous existing GitHub repository binding for "
                    f"github_repo_id={dup_binding['github_repo_id']}, "
                    f"installation_id={dup_binding['installation_id']} "
                    f"({dup_binding['cnt']} rows)"
                )
            cur.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS uq_repos_github_binding
                ON repos (github_repo_id, installation_id)
                WHERE github_repo_id IS NOT NULL AND installation_id IS NOT NULL
                """
            ).close()

    # -- orgs -----------------------------------------------------------------

    def create_org(
        self,
        *,
        slug: str,
        org_id: str | None = None,
        plan: str = "free",
        stripe_customer_id: str | None = None,
        stripe_subscription_id: str | None = None,
        subscription_status: str = "active",
    ) -> dict[str, Any]:
        oid = org_id or f"org_{uuid.uuid4().hex[:12]}"
        now = utc_now()
        with self.transaction(write=True) as cur:
            cur.execute(
                """
                INSERT INTO orgs (id, slug, plan, stripe_customer_id, stripe_subscription_id, subscription_status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (oid, slug, plan, stripe_customer_id, stripe_subscription_id, subscription_status, now),
            ).close()
            row = cur.fetchone("SELECT * FROM orgs WHERE id = ?", (oid,))
            assert row is not None
            return row

    def get_org(self, org_id: str) -> dict[str, Any] | None:
        with self.transaction(write=False) as cur:
            return cur.fetchone("SELECT * FROM orgs WHERE id = ?", (org_id,))

    def get_org_by_slug(self, slug: str) -> dict[str, Any] | None:
        with self.transaction(write=False) as cur:
            return cur.fetchone("SELECT * FROM orgs WHERE slug = ?", (slug,))

    def get_org_by_stripe_customer(self, customer_id: str) -> dict[str, Any] | None:
        with self.transaction(write=False) as cur:
            return cur.fetchone("SELECT * FROM orgs WHERE stripe_customer_id = ?", (customer_id,))

    def update_org_billing(
        self,
        org_id: str,
        *,
        plan: str | None = None,
        stripe_customer_id: str | None = None,
        stripe_subscription_id: str | None = None,
        subscription_status: str | None = None,
    ) -> dict[str, Any] | None:
        with self.transaction(write=True) as cur:
            select_sql = "SELECT * FROM orgs WHERE id = ?"
            if self.dialect == "postgres":
                select_sql += " FOR UPDATE"
            existing = cur.fetchone(select_sql, (org_id,))
            if existing is None:
                return None
            new_plan = existing["plan"] if plan is None else plan
            new_cust = existing["stripe_customer_id"] if stripe_customer_id is None else stripe_customer_id
            new_sub = existing["stripe_subscription_id"] if stripe_subscription_id is None else stripe_subscription_id
            new_status = existing["subscription_status"] if subscription_status is None else subscription_status
            cur.execute(
                """
                UPDATE orgs
                SET plan = ?, stripe_customer_id = ?, stripe_subscription_id = ?, subscription_status = ?
                WHERE id = ?
                """,
                (new_plan, new_cust, new_sub, new_status, org_id),
            ).close()
            return cur.fetchone("SELECT * FROM orgs WHERE id = ?", (org_id,))

    def get_stripe_subscription(self, org_id: str, subscription_id: str) -> dict[str, Any] | None:
        with self.transaction(write=False) as cur:
            return cur.fetchone(
                "SELECT * FROM stripe_subscriptions WHERE org_id = ? AND subscription_id = ?",
                (org_id, subscription_id),
            )

    def apply_stripe_billing_event(
        self,
        org_id: str,
        *,
        event_type: str,
        event_created: int,
        plan: str | None = None,
        stripe_customer_id: str | None = None,
        stripe_subscription_id: str | None = None,
        subscription_status: str | None = None,
        replace_subscription: bool = False,
        payment_confirmed: bool | None = None,
        checkout_payment_state: str | None = None,
    ) -> dict[str, Any]:
        """Atomically apply a serialized Stripe billing update with per-subscription ordering & monotonicity."""

        now_ts = utc_now_micros()
        with self.transaction(write=True) as cur:
            select_sql = "SELECT * FROM orgs WHERE id = ?"
            if self.dialect == "postgres":
                select_sql += " FOR UPDATE"
            existing = cur.fetchone(select_sql, (org_id,))
            if existing is None:
                return {"status": "org_not_found", "org": None}

            existing_cust = existing.get("stripe_customer_id")
            if stripe_customer_id and existing_cust and existing_cust != stripe_customer_id:
                return {"status": "customer_binding_mismatch", "org": existing}

            # Backfill legacy org-level subscription row into stripe_subscriptions if absent.
            existing_org_sub = existing.get("stripe_subscription_id")
            if existing_org_sub:
                legacy_row = cur.fetchone(
                    "SELECT subscription_id FROM stripe_subscriptions WHERE org_id = ? AND subscription_id = ?",
                    (org_id, existing_org_sub),
                )
                if legacy_row is None:
                    legacy_status = str(existing.get("subscription_status") or "active")
                    legacy_plan = existing.get("plan")
                    legacy_confirmed = 1 if (legacy_status in _LIVE_SUB_STATUSES and legacy_plan and legacy_plan != "free") else 0
                    cur.execute(
                        """
                        INSERT INTO stripe_subscriptions (
                            org_id, subscription_id, plan, status, payment_confirmed,
                            checkout_payment_state, last_event_created, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            org_id,
                            existing_org_sub,
                            None if legacy_plan == "free" else legacy_plan,
                            legacy_status,
                            legacy_confirmed,
                            "paid" if legacy_confirmed else "none",
                            int(existing.get("stripe_last_event_created") or 0),
                            now_ts,
                        ),
                    ).close()

            def _select_live_confirmed(
                all_subs: list[dict[str, Any]],
                *,
                preferred_sub_id: str | None = None,
                prefer_incoming: bool = False,
            ) -> dict[str, Any] | None:
                live = [
                    s
                    for s in all_subs
                    if bool(s.get("payment_confirmed"))
                    and str(s.get("status") or "") in _LIVE_SUB_STATUSES
                    and bool(s.get("plan"))
                ]
                if not live:
                    return None
                by_id = {str(s["subscription_id"]): s for s in live}
                if prefer_incoming and preferred_sub_id and preferred_sub_id in by_id:
                    incoming_row = by_id[preferred_sub_id]
                    existing_row = by_id.get(existing_org_sub) if existing_org_sub else None
                    if existing_row is None or int(incoming_row.get("last_event_created") or 0) >= int(
                        existing_row.get("last_event_created") or 0
                    ):
                        return incoming_row
                    return existing_row
                if existing_org_sub and existing_org_sub in by_id:
                    if not prefer_incoming:
                        return by_id[existing_org_sub]
                live.sort(
                    key=lambda s: (
                        1 if str(s.get("status") or "") in ("active", "trialing") else 0,
                        int(s.get("last_event_created") or 0),
                        str(s.get("updated_at") or ""),
                    ),
                    reverse=True,
                )
                return live[0]

            # Case 1: Event without a subscription ID (e.g., customer-level invoice/async failure).
            if not stripe_subscription_id:
                last_created = int(existing.get("stripe_last_event_created") or 0)
                all_subs = cur.fetchall(
                    "SELECT * FROM stripe_subscriptions WHERE org_id = ?",
                    (org_id,),
                )
                if event_type == "checkout.session.async_payment_failed":
                    # Revoke any unconfirmed / non-paid-checkout subscriptions for this org.
                    for s in all_subs:
                        if str(s.get("checkout_payment_state") or "none") != "paid":
                            cur.execute(
                                """
                                UPDATE stripe_subscriptions
                                SET status = 'payment_failed',
                                    payment_confirmed = 0,
                                    checkout_payment_state = 'failed',
                                    last_event_created = ?,
                                    updated_at = ?
                                WHERE org_id = ? AND subscription_id = ?
                                """,
                                (
                                    max(int(s.get("last_event_created") or 0), event_created),
                                    now_ts,
                                    org_id,
                                    s["subscription_id"],
                                ),
                            ).close()
                    refreshed_subs = cur.fetchall(
                        "SELECT * FROM stripe_subscriptions WHERE org_id = ?",
                        (org_id,),
                    )
                    chosen = _select_live_confirmed(refreshed_subs)
                    if chosen is not None:
                        new_plan = str(chosen["plan"])
                        new_sub = str(chosen["subscription_id"])
                        new_status = str(chosen["status"])
                    else:
                        new_plan = "free"
                        new_sub = existing_org_sub
                        new_status = "payment_failed"
                    new_cust = existing_cust if stripe_customer_id is None else stripe_customer_id
                    new_last_created = max(last_created, event_created)
                    cur.execute(
                        """
                        UPDATE orgs
                        SET plan = ?, stripe_customer_id = ?, stripe_subscription_id = ?,
                            subscription_status = ?, stripe_last_event_created = ?
                        WHERE id = ?
                        """,
                        (new_plan, new_cust, new_sub, new_status, new_last_created, org_id),
                    ).close()
                    updated = cur.fetchone("SELECT * FROM orgs WHERE id = ?", (org_id,))
                    return {"status": "processed", "org": updated}

                if event_created < last_created:
                    return {"status": "ignored_stale", "org": existing}

                chosen = _select_live_confirmed(all_subs)
                if chosen is not None and not replace_subscription and subscription_status in _TERMINAL_SUB_STATUSES:
                    return {"status": "ignored_superseded_subscription", "org": existing}

                # Never grant an unpaid plan when subscription is absent.
                if payment_confirmed is False or checkout_payment_state == "unpaid":
                    if chosen is not None:
                        new_plan = str(chosen["plan"])
                        new_status = str(chosen["status"])
                    else:
                        new_plan = existing["plan"] if existing["subscription_status"] in _LIVE_SUB_STATUSES else "free"
                        new_status = subscription_status or existing["subscription_status"]
                else:
                    new_plan = existing["plan"] if plan is None else plan
                    new_status = existing["subscription_status"] if subscription_status is None else subscription_status
                new_cust = existing_cust if stripe_customer_id is None else stripe_customer_id
                new_last_created = max(last_created, event_created)
                cur.execute(
                    """
                    UPDATE orgs
                    SET plan = ?, stripe_customer_id = ?, subscription_status = ?, stripe_last_event_created = ?
                    WHERE id = ?
                    """,
                    (new_plan, new_cust, new_status, new_last_created, org_id),
                ).close()
                updated = cur.fetchone("SELECT * FROM orgs WHERE id = ?", (org_id,))
                return {"status": "processed", "org": updated}

            # Case 2: Subscription-scoped event — enforce independent checkout-payment and status ordering.
            sub_id = stripe_subscription_id
            sub_row = cur.fetchone(
                "SELECT * FROM stripe_subscriptions WHERE org_id = ? AND subscription_id = ?",
                (org_id, sub_id),
            )
            all_subs_before = cur.fetchall(
                "SELECT * FROM stripe_subscriptions WHERE org_id = ?",
                (org_id,),
            )
            other_live_exists = any(
                str(s["subscription_id"]) != sub_id
                and bool(s.get("payment_confirmed"))
                and str(s.get("status") or "") in _LIVE_SUB_STATUSES
                and bool(s.get("plan"))
                for s in all_subs_before
            )

            incoming_status = subscription_status or (str(sub_row["status"]) if sub_row is not None else "active")

            def _stale_status() -> str:
                if other_live_exists and existing_org_sub and existing_org_sub != sub_id:
                    return "ignored_superseded_subscription"
                return "ignored_stale"

            if sub_row is not None:
                prev_created = int(sub_row.get("last_event_created") or 0)
                prev_checkout_created = int(sub_row.get("checkout_event_created") or 0)
                prev_status = str(sub_row.get("status") or "")
                prev_confirmed = bool(sub_row.get("payment_confirmed"))
                prev_checkout_state = str(sub_row.get("checkout_payment_state") or "none")
                prev_plan = sub_row.get("plan")

                # Terminal subscriptions (canceled / incomplete_expired) can NEVER be resurrected.
                if prev_status in _TERMINAL_SUB_STATUSES and incoming_status not in _TERMINAL_SUB_STATUSES:
                    return {"status": _stale_status(), "org": existing}

                if event_type == "checkout.session.async_payment_failed":
                    # Independent checkout timeline: fail unless a strictly newer explicit paid checkout confirmed it.
                    if prev_checkout_state == "paid" and event_created < prev_checkout_created:
                        return {"status": _stale_status(), "org": existing}
                    new_sub_status = "payment_failed"
                    new_confirmed = False
                    new_checkout_state = "failed"
                    new_sub_plan = prev_plan
                    new_checkout_created = max(prev_checkout_created, event_created)
                    new_sub_last_created = max(prev_created, event_created)
                elif checkout_payment_state == "unpaid":
                    # Unpaid checkout never overrides paid or a same/newer failed checkout.
                    if prev_checkout_state == "paid":
                        return {"status": _stale_status(), "org": existing}
                    if prev_checkout_state == "failed" and event_created <= prev_checkout_created:
                        return {"status": _stale_status(), "org": existing}
                    if prev_status == "payment_failed" and event_created <= prev_created:
                        return {"status": _stale_status(), "org": existing}
                    new_sub_status = "pending_payment"
                    new_confirmed = False
                    new_checkout_state = "unpaid"
                    new_sub_plan = plan if plan is not None else prev_plan
                    new_checkout_created = max(prev_checkout_created, event_created)
                    new_sub_last_created = max(prev_created, event_created)
                elif checkout_payment_state == "paid" or payment_confirmed is True:
                    # Independent payment-confirmation timeline: even if a newer status event (e.g.
                    # invoice.payment_failed -> past_due) arrived earlier, paid checkout still confirms
                    # payment & plan while preserving newer non-terminal subscription status and plan!
                    if prev_checkout_state == "failed" and event_created <= prev_checkout_created:
                        return {"status": _stale_status(), "org": existing}
                    new_checkout_state = "paid"
                    new_checkout_created = max(prev_checkout_created, event_created)
                    if event_created > prev_created:
                        new_sub_status = "active"
                        new_sub_plan = plan if plan is not None else prev_plan
                        new_sub_last_created = event_created
                        new_confirmed = True
                    elif event_created == prev_created:
                        prev_rank = _SUB_STATUS_RANK.get(prev_status, 0)
                        act_rank = _SUB_STATUS_RANK["active"]
                        new_sub_status = prev_status if prev_rank > act_rank else "active"
                        new_sub_plan = prev_plan if (prev_rank > act_rank and prev_plan is not None) else (plan if plan is not None else prev_plan)
                        new_sub_last_created = prev_created
                        new_confirmed = True
                    else:
                        # Older paid checkout arriving after a newer status event:
                        # NEVER overwrite a newer subscription plan or a newer Stripe `unpaid`/`paused`/`past_due` status.
                        new_sub_status = "active" if prev_status in ("pending_payment", "incomplete") else prev_status
                        new_sub_plan = prev_plan if prev_plan is not None else plan
                        new_sub_last_created = prev_created
                        new_confirmed = new_sub_status in _LIVE_SUB_STATUSES
                else:
                    if event_created < prev_created:
                        return {"status": _stale_status(), "org": existing}
                    if event_created == prev_created:
                        prev_rank = _SUB_STATUS_RANK.get(prev_status, 0)
                        inc_rank = _SUB_STATUS_RANK.get(incoming_status, 0)
                        if inc_rank < prev_rank:
                            return {"status": _stale_status(), "org": existing}

                    new_sub_last_created = max(prev_created, event_created)
                    new_checkout_created = prev_checkout_created
                    if incoming_status in _TERMINAL_SUB_STATUSES:
                        new_sub_status = incoming_status
                        new_confirmed = False
                        new_checkout_state = prev_checkout_state
                        new_sub_plan = prev_plan
                    elif event_type == "customer.subscription.updated":
                        # P1-3a: subscription.updated(active) on an unpaid/failed async checkout
                        # MUST NOT grant a paid plan until payment is explicitly confirmed.
                        if not prev_confirmed and prev_checkout_state in ("unpaid", "failed"):
                            new_sub_status = prev_status if incoming_status in _LIVE_SUB_STATUSES else incoming_status
                            new_confirmed = False
                            new_checkout_state = prev_checkout_state
                            new_sub_plan = plan if plan is not None else prev_plan
                        elif not prev_confirmed and prev_status in ("pending_payment", "payment_failed"):
                            new_sub_status = prev_status if incoming_status in _LIVE_SUB_STATUSES else incoming_status
                            new_confirmed = False
                            new_checkout_state = prev_checkout_state
                            new_sub_plan = plan if plan is not None else prev_plan
                        else:
                            new_sub_status = incoming_status
                            new_confirmed = (incoming_status in _LIVE_SUB_STATUSES) or (
                                prev_checkout_state == "paid" and incoming_status == "paused"
                            )
                            new_checkout_state = prev_checkout_state
                            new_sub_plan = plan if plan is not None else prev_plan
                    else:
                        # invoice.payment_failed -> past_due
                        if not prev_confirmed and prev_status in ("pending_payment", "payment_failed"):
                            new_sub_status = prev_status
                            new_confirmed = False
                        else:
                            new_sub_status = "past_due"
                            new_confirmed = prev_confirmed or (prev_checkout_state == "paid")
                        new_checkout_state = prev_checkout_state
                        new_sub_plan = prev_plan
            else:
                new_sub_last_created = event_created
                new_checkout_created = event_created if checkout_payment_state in ("paid", "unpaid", "failed") else 0
                new_sub_plan = plan
                if checkout_payment_state == "paid" or payment_confirmed is True:
                    new_sub_status = "active"
                    new_confirmed = True
                    new_checkout_state = "paid"
                elif checkout_payment_state == "unpaid":
                    new_sub_status = "pending_payment"
                    new_confirmed = False
                    new_checkout_state = "unpaid"
                elif event_type == "checkout.session.async_payment_failed":
                    new_sub_status = "payment_failed"
                    new_confirmed = False
                    new_checkout_state = "failed"
                elif incoming_status in _TERMINAL_SUB_STATUSES:
                    new_sub_status = incoming_status
                    new_confirmed = False
                    new_checkout_state = "none"
                elif event_type == "customer.subscription.updated":
                    new_sub_status = incoming_status
                    new_confirmed = incoming_status in _LIVE_SUB_STATUSES
                    new_checkout_state = "none"
                else:
                    new_sub_status = incoming_status
                    new_confirmed = False
                    new_checkout_state = "none"

            cur.execute(
                """
                INSERT INTO stripe_subscriptions (
                    org_id, subscription_id, plan, status, payment_confirmed,
                    checkout_payment_state, checkout_event_created, last_event_created, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (org_id, subscription_id) DO UPDATE
                SET plan = excluded.plan,
                    status = excluded.status,
                    payment_confirmed = excluded.payment_confirmed,
                    checkout_payment_state = excluded.checkout_payment_state,
                    checkout_event_created = excluded.checkout_event_created,
                    last_event_created = excluded.last_event_created,
                    updated_at = excluded.updated_at
                """,
                (
                    org_id,
                    sub_id,
                    new_sub_plan,
                    new_sub_status,
                    1 if new_confirmed else 0,
                    new_checkout_state,
                    new_checkout_created,
                    new_sub_last_created,
                    now_ts,
                ),
            ).close()

            all_subs_after = cur.fetchall(
                "SELECT * FROM stripe_subscriptions WHERE org_id = ?",
                (org_id,),
            )
            chosen = _select_live_confirmed(
                all_subs_after,
                preferred_sub_id=sub_id,
                prefer_incoming=replace_subscription,
            )

            if chosen is not None:
                new_plan = str(chosen["plan"])
                new_sub = str(chosen["subscription_id"])
                new_status = str(chosen["status"])
                outcome = "ignored_superseded_subscription" if new_sub != sub_id else "processed"
            else:
                new_plan = "free"
                new_sub = sub_id
                new_status = new_sub_status
                outcome = "processed"

            new_cust = existing_cust if stripe_customer_id is None else stripe_customer_id
            new_last_created = max(int(existing.get("stripe_last_event_created") or 0), event_created)

            cur.execute(
                """
                UPDATE orgs
                SET plan = ?,
                    stripe_customer_id = ?,
                    stripe_subscription_id = ?,
                    subscription_status = ?,
                    stripe_last_event_created = ?
                WHERE id = ?
                """,
                (new_plan, new_cust, new_sub, new_status, new_last_created, org_id),
            ).close()
            updated = cur.fetchone("SELECT * FROM orgs WHERE id = ?", (org_id,))
            return {"status": outcome, "org": updated}

    # -- api keys -------------------------------------------------------------

    def create_api_key(
        self,
        *,
        org_id: str,
        raw_key: str,
        role: str,
        name: str,
        key_id: str | None = None,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        kid = key_id or f"key_{uuid.uuid4().hex[:12]}"
        key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
        now = utc_now()
        with self.transaction(write=True) as cur:
            cur.execute(
                """
                INSERT INTO api_keys (id, org_id, key_hash, role, name, expires_at, revoked_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (kid, org_id, key_hash, role, name, expires_at, now),
            ).close()
            row = cur.fetchone("SELECT * FROM api_keys WHERE id = ?", (kid,))
            assert row is not None
            return row

    def revoke_api_key(self, org_id: str, key_id: str) -> bool:
        now = utc_now()
        with self.transaction(write=True) as cur:
            c = cur.execute(
                "UPDATE api_keys SET revoked_at = ? WHERE org_id = ? AND id = ? AND revoked_at IS NULL",
                (now, org_id, key_id),
            )
            changed = c.rowcount > 0
            c.close()
            return changed

    def lookup_api_key_by_hash(self, key_hash: str) -> dict[str, Any] | None:
        with self.transaction(write=False) as cur:
            return cur.fetchone(
                """
                SELECT k.id, k.org_id, k.key_hash, k.role, k.name, k.expires_at, k.revoked_at,
                       o.slug AS org_slug, o.plan AS org_plan
                FROM api_keys k
                INNER JOIN orgs o ON o.id = k.org_id
                WHERE k.key_hash = ?
                """,
                (key_hash,),
            )

    # -- repos ----------------------------------------------------------------

    def create_repo(
        self,
        *,
        org_id: str,
        repo_id: str,
        full_name: str,
        github_repo_id: int | None = None,
        installation_id: int | None = None,
        public_pr_comments_enabled: bool = False,
        comment_detail_level: str = "aggregate",
    ) -> dict[str, Any]:
        with self.transaction(write=True) as cur:
            cur.execute(
                """
                INSERT INTO repos (
                    org_id, repo_id, full_name, github_repo_id, installation_id,
                    public_pr_comments_enabled, comment_detail_level
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    org_id,
                    repo_id,
                    full_name,
                    github_repo_id,
                    installation_id,
                    1 if public_pr_comments_enabled else 0,
                    comment_detail_level,
                ),
            ).close()
            row = cur.fetchone("SELECT * FROM repos WHERE org_id = ? AND repo_id = ?", (org_id, repo_id))
            assert row is not None
            return row

    def get_repo(self, org_id: str, repo_id: str) -> dict[str, Any] | None:
        with self.transaction(write=False) as cur:
            return cur.fetchone("SELECT * FROM repos WHERE org_id = ? AND repo_id = ?", (org_id, repo_id))

    def list_repos(self, org_id: str) -> list[dict[str, Any]]:
        with self.transaction(write=False) as cur:
            return cur.fetchall("SELECT * FROM repos WHERE org_id = ? ORDER BY repo_id ASC", (org_id,))

    def get_default_repo(self, org_id: str) -> dict[str, Any] | None:
        with self.transaction(write=False) as cur:
            default_row = cur.fetchone("SELECT * FROM repos WHERE org_id = ? AND repo_id = ?", (org_id, "default"))
            if default_row is not None:
                return default_row
            rows = cur.fetchall("SELECT * FROM repos WHERE org_id = ? ORDER BY repo_id ASC LIMIT 2", (org_id,))
            return rows[0] if len(rows) == 1 else None

    def find_repo_by_github(self, *, github_repo_id: int, installation_id: int) -> dict[str, Any] | None:
        with self.transaction(write=False) as cur:
            rows = cur.fetchall(
                """
                SELECT r.*, o.slug AS org_slug
                FROM repos r
                INNER JOIN orgs o ON o.id = r.org_id
                WHERE r.github_repo_id = ? AND r.installation_id = ?
                LIMIT 2
                """,
                (github_repo_id, installation_id),
            )
            if len(rows) > 1:
                raise SimError(
                    "ambiguous GitHub repository binding for "
                    f"github_repo_id={github_repo_id}, installation_id={installation_id}"
                )
            return rows[0] if rows else None

    # -- attempts -------------------------------------------------------------

    def list_attempts(self, org_id: str, repo_id: str) -> list[dict[str, Any]]:
        with self.transaction(write=False) as cur:
            rows = cur.fetchall(
                """
                SELECT attempt_id, etag, payload_json
                FROM attempts
                WHERE org_id = ? AND repo_id = ?
                ORDER BY attempt_id ASC
                """,
                (org_id, repo_id),
            )
            return [
                {"attempt": json.loads(row["payload_json"]), "etag": row["etag"]}
                for row in rows
            ]

    def list_attempts_page(
        self,
        org_id: str,
        repo_id: str,
        *,
        limit: int,
        offset: int = 0,
        after: str | None = None,
        snapshot: str | None = None,
        problem: str | None = None,
        decision: str | None = None,
        max_page_bytes: int = 4 * 1024 * 1024,
    ) -> dict[str, Any]:
        """Compute snapshot ETag from (attempt_id, etag) only and deserialize only the requested page slice."""

        with self.transaction(write=False, isolation="REPEATABLE READ") as cur:
            meta_rows = cur.fetchall(
                """
                SELECT attempt_id, etag
                FROM attempts
                WHERE org_id = ? AND repo_id = ?
                ORDER BY attempt_id ASC
                """,
                (org_id, repo_id),
            )
            pairs = sorted(([row["attempt_id"], row["etag"]] for row in meta_rows), key=lambda item: item[0])
            canonical = json.dumps(pairs, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            store_etag = hashlib.sha256(canonical).hexdigest()

            if snapshot is not None and snapshot != store_etag:
                return {"snapshot_mismatch": True, "store_etag": store_etag}

            where_parts = ["org_id = ?", "repo_id = ?"]
            filter_params: list[Any] = [org_id, repo_id]
            if problem is not None:
                where_parts.append("problem = ?")
                filter_params.append(problem)
            if decision is not None:
                where_parts.append("kept_state = ?")
                filter_params.append(decision)
            where_sql = " AND ".join(where_parts)

            total_row = cur.fetchone(f"SELECT COUNT(*) AS cnt FROM attempts WHERE {where_sql}", filter_params)
            total = int(total_row["cnt"]) if total_row is not None else 0

            if after is not None:
                page_sql = (
                    f"SELECT attempt_id, etag, payload_json FROM attempts "
                    f"WHERE {where_sql} AND attempt_id > ? ORDER BY attempt_id ASC LIMIT ?"
                )
                page_params: list[Any] = [*filter_params, after, limit + 1]
            else:
                page_sql = (
                    f"SELECT attempt_id, etag, payload_json FROM attempts "
                    f"WHERE {where_sql} ORDER BY attempt_id ASC LIMIT ? OFFSET ?"
                )
                page_params = [*filter_params, limit + 1, offset]

            page_rows: list[dict[str, Any]] = []
            used_bytes = 0
            has_more = False
            with closing(cur.iter_rows(page_sql, page_params)) as row_iter:
                for row in row_iter:
                    if len(page_rows) >= limit:
                        has_more = True
                        break
                    payload_text = row["payload_json"]
                    entry_size = len(payload_text.encode("utf-8")) + len(row["etag"]) + 32
                    if page_rows and (used_bytes + entry_size) > max_page_bytes:
                        has_more = True
                        break
                    attempt_obj = json.loads(payload_text)
                    page_rows.append({"attempt": attempt_obj, "etag": row["etag"]})
                    used_bytes += entry_size

            next_cursor = page_rows[-1]["attempt"]["id"] if (has_more and page_rows) else None
            next_offset = (offset + len(page_rows)) if (has_more and after is None) else None

            return {
                "snapshot_mismatch": False,
                "attempts": page_rows,
                "total": total,
                "limit": limit,
                "offset": offset if after is None else None,
                "has_more": has_more,
                "next_offset": next_offset,
                "next_cursor": next_cursor,
                "store_etag": store_etag,
            }

    def list_org_attempts(
        self,
        org_id: str,
        *,
        repo_id: str | None = None,
    ) -> list[dict[str, Any]]:
        with self.transaction(write=False) as cur:
            if repo_id is not None:
                rows = cur.fetchall(
                    """
                    SELECT a.repo_id, r.full_name AS repo_full_name, a.attempt_id, a.etag, a.payload_json
                    FROM attempts a
                    INNER JOIN repos r ON r.org_id = a.org_id AND r.repo_id = a.repo_id
                    WHERE a.org_id = ? AND a.repo_id = ?
                    ORDER BY a.attempt_id ASC
                    """,
                    (org_id, repo_id),
                )
            else:
                rows = cur.fetchall(
                    """
                    SELECT a.repo_id, r.full_name AS repo_full_name, a.attempt_id, a.etag, a.payload_json
                    FROM attempts a
                    INNER JOIN repos r ON r.org_id = a.org_id AND r.repo_id = a.repo_id
                    WHERE a.org_id = ?
                    ORDER BY a.repo_id ASC, a.attempt_id ASC
                    """,
                    (org_id,),
                )
            return [
                {
                    "repo_id": row["repo_id"],
                    "repo_full_name": row["repo_full_name"],
                    "attempt": json.loads(row["payload_json"]),
                    "etag": row["etag"],
                }
                for row in rows
            ]

    def get_attempt(self, org_id: str, repo_id: str, attempt_id: str) -> dict[str, Any] | None:
        with self.transaction(write=False) as cur:
            row = cur.fetchone(
                """
                SELECT etag, payload_json
                FROM attempts
                WHERE org_id = ? AND repo_id = ? AND attempt_id = ?
                """,
                (org_id, repo_id, attempt_id),
            )
            if row is None:
                return None
            return {"attempt": json.loads(row["payload_json"]), "etag": row["etag"]}

    def upsert_attempt_cas(
        self,
        *,
        org_id: str,
        repo_id: str,
        attempt: Mapping[str, Any],
        expected_sha256: str | None = None,
        allow_create: bool = True,
        max_attempts: int = 10000,
    ) -> dict[str, Any]:
        """Transactionally validate and upsert an attempt with exact ``wisemem.core.import_attempt`` CAS semantics."""

        candidate = validate_attempt(attempt)
        aid = candidate["id"]
        new_etag = attempt_sha256(candidate)
        canonical_json = json.dumps(candidate, sort_keys=True, ensure_ascii=False, allow_nan=False)
        kept_state = compute_kept_state(candidate)
        rec_model = extract_recorded_model(candidate)
        now = utc_now()

        with self.transaction(write=True) as cur:
            repo_sql = "SELECT repo_id FROM repos WHERE org_id = ? AND repo_id = ?"
            if self.dialect == "postgres":
                repo_sql += " FOR UPDATE"
            repo_row = cur.fetchone(repo_sql, (org_id, repo_id))
            if repo_row is None:
                raise SimError(f"unknown repository {repo_id!r} for organization")

            select_sql = "SELECT etag, payload_json FROM attempts WHERE org_id = ? AND repo_id = ? AND attempt_id = ?"
            if self.dialect == "postgres":
                select_sql += " FOR UPDATE"
            existing = cur.fetchone(select_sql, (org_id, repo_id, aid))
            cur_etag = existing["etag"] if existing is not None else ""

            if expected_sha256 is not None and expected_sha256 != cur_etag:
                raise PreconditionFailedError(
                    f"precondition failed for {aid}: expected etag {expected_sha256 or '(absent)'}, found {cur_etag or '(absent)'}"
                )

            if existing is None:
                if not allow_create:
                    raise PreconditionFailedError(f"precondition failed: attempt {aid} does not exist")
                count_row = cur.fetchone(
                    "SELECT COUNT(*) AS cnt FROM attempts WHERE org_id = ? AND repo_id = ?",
                    (org_id, repo_id),
                )
                count = int(count_row["cnt"]) if count_row is not None else 0
                if count >= max_attempts:
                    raise QuotaExceededError(f"repository quota exceeded: {count} >= max {max_attempts} attempts")
                ins = cur.execute(
                    """
                    INSERT INTO attempts (
                        org_id, repo_id, attempt_id, problem, kept_state, recorded_model,
                        etag, payload_json, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (org_id, repo_id, attempt_id) DO NOTHING
                    """,
                    (org_id, repo_id, aid, candidate["problem"], kept_state, rec_model, new_etag, canonical_json, now, now),
                )
                inserted = ins.rowcount == 1
                ins.close()
                if not inserted:
                    if expected_sha256 is not None:
                        raise PreconditionFailedError(f"precondition failed for {aid}: concurrent creation detected")
                    raise AttemptConflictError(f"conflict for {aid}: concurrent creation detected")
                return {"status": "created", "id": aid, "etag": new_etag}

            if cur_etag == new_etag:
                return {"status": "unchanged", "id": aid, "etag": cur_etag}

            existing_payload = json.loads(existing["payload_json"])
            if (
                existing_payload["measured"] is None
                and candidate["measured"] is not None
                and _prediction_identity(existing_payload) == _prediction_identity(candidate)
            ):
                upd = cur.execute(
                    """
                    UPDATE attempts
                    SET kept_state = ?, recorded_model = ?, etag = ?, payload_json = ?, updated_at = ?
                    WHERE org_id = ? AND repo_id = ? AND attempt_id = ? AND etag = ?
                    """,
                    (kept_state, rec_model, new_etag, canonical_json, now, org_id, repo_id, aid, cur_etag),
                )
                updated_rows = upd.rowcount == 1
                upd.close()
                if not updated_rows:
                    if expected_sha256 is not None:
                        raise PreconditionFailedError(f"precondition failed for {aid}: concurrent update changed etag")
                    raise AttemptConflictError(f"conflict for {aid}: concurrent update changed etag")
                return {"status": "upgraded", "id": aid, "etag": new_etag}

            raise AttemptConflictError(
                f"conflict for {aid}: existing record ({'measured' if existing_payload['measured'] else 'unmeasured'}, {cur_etag[:12]}) "
                f"cannot be replaced by incoming record ({'measured' if candidate['measured'] else 'unmeasured'}, {new_etag[:12]})"
            )

    # -- webhook deliveries (durable replay/dedup inbox with expiring leases) --

    def claim_webhook_delivery(
        self,
        *,
        provider: str,
        delivery_id: str,
        payload_sha256: str,
        status: str = "processing",
        lease_seconds: float = 300.0,
        now_dt: datetime | None = None,
    ) -> tuple[str, str | None]:
        """Atomically claim a webhook delivery ID (new, failed, or expired lease).

        Returns ``(outcome, lease_token)`` where ``outcome`` is:
        - ``"claimed"``: caller owns processing (``lease_token`` is a non-empty string).
        - ``"in_progress"``: active unexpired lease owned by another worker (HTTP 503).
        - ``"completed"``: delivery already finished (HTTP 200 duplicate).
        """

        current_dt = now_dt if now_dt is not None else datetime.now(timezone.utc)
        now_iso = current_dt.strftime(TIME_FORMAT_MICROS)
        expires_iso = (current_dt + timedelta(seconds=lease_seconds)).strftime(TIME_FORMAT_MICROS)
        lease_token = uuid.uuid4().hex
        with self.transaction(write=True) as cur:
            cur.execute(
                """
                INSERT INTO webhook_deliveries (
                    provider, delivery_id, payload_sha256, status, received_at, lease_token, lease_expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (provider, delivery_id) DO UPDATE
                SET payload_sha256 = excluded.payload_sha256,
                    status = excluded.status,
                    received_at = excluded.received_at,
                    lease_token = excluded.lease_token,
                    lease_expires_at = excluded.lease_expires_at
                WHERE webhook_deliveries.status = 'failed'
                   OR (
                       webhook_deliveries.status IN ('processing', 'received')
                       AND (
                           webhook_deliveries.lease_expires_at IS NULL
                           OR (
                               CASE
                                   WHEN length(webhook_deliveries.lease_expires_at) = 20
                                   THEN substr(webhook_deliveries.lease_expires_at, 1, 19) || '.000000Z'
                                   ELSE webhook_deliveries.lease_expires_at
                               END
                           ) <= ?
                       )
                   )
                """,
                (provider, delivery_id, payload_sha256, status, now_iso, lease_token, expires_iso, now_iso),
            ).close()
            row = cur.fetchone(
                "SELECT status, lease_token FROM webhook_deliveries WHERE provider = ? AND delivery_id = ?",
                (provider, delivery_id),
            )
            if row is not None and row["lease_token"] == lease_token:
                return ("claimed", lease_token)
            if row is not None and row["status"] in ("processing", "received"):
                return ("in_progress", None)
            return ("completed", None)

    def complete_webhook_delivery(
        self,
        *,
        provider: str,
        delivery_id: str,
        lease_token: str,
        status: str,
    ) -> bool:
        """Ownership-checked webhook delivery completion; ignores stale workers."""

        with self.transaction(write=True) as cur:
            c = cur.execute(
                """
                UPDATE webhook_deliveries
                SET status = ?, lease_expires_at = NULL, lease_token = NULL
                WHERE provider = ? AND delivery_id = ? AND lease_token = ?
                """,
                (status, provider, delivery_id, lease_token),
            )
            updated = c.rowcount > 0
            c.close()
            return updated

    def update_webhook_delivery_status(self, *, provider: str, delivery_id: str, status: str) -> None:
        with self.transaction(write=True) as cur:
            cur.execute(
                "UPDATE webhook_deliveries SET status = ?, lease_expires_at = NULL, lease_token = NULL WHERE provider = ? AND delivery_id = ?",
                (status, provider, delivery_id),
            ).close()

    def get_webhook_delivery(self, *, provider: str, delivery_id: str) -> dict[str, Any] | None:
        with self.transaction(write=False) as cur:
            return cur.fetchone(
                "SELECT * FROM webhook_deliveries WHERE provider = ? AND delivery_id = ?",
                (provider, delivery_id),
            )

    # -- github PR comment tracking (with cross-worker DB lease) --------------

    def get_pr_comment(self, *, org_id: str, github_repo_id: int, pr_number: int) -> dict[str, Any] | None:
        with self.transaction(write=False) as cur:
            row = cur.fetchone(
                """
                SELECT * FROM github_pr_comments
                WHERE org_id = ? AND github_repo_id = ? AND pr_number = ?
                """,
                (org_id, github_repo_id, pr_number),
            )
            if row is None or int(row.get("comment_id") or 0) <= 0:
                return None
            return row

    def acquire_pr_comment_lease(
        self,
        *,
        org_id: str,
        github_repo_id: int,
        pr_number: int,
        head_sha: str,
        lease_seconds: float = 60.0,
        now_dt: datetime | None = None,
    ) -> tuple[str, str | None, dict[str, Any] | None]:
        """Acquire a durable cross-worker DB lease on ``(org_id, github_repo_id, pr_number)``."""

        current_dt = now_dt if now_dt is not None else datetime.now(timezone.utc)
        now_iso = current_dt.strftime(TIME_FORMAT_MICROS)
        expires_iso = (current_dt + timedelta(seconds=lease_seconds)).strftime(TIME_FORMAT_MICROS)
        lease_token = uuid.uuid4().hex
        with self.transaction(write=True) as cur:
            cur.execute(
                """
                INSERT INTO github_pr_comments (
                    org_id, github_repo_id, pr_number, comment_id, head_sha, updated_at, lease_token, lease_expires_at
                )
                VALUES (?, ?, ?, 0, ?, ?, ?, ?)
                ON CONFLICT (org_id, github_repo_id, pr_number) DO UPDATE
                SET lease_token = excluded.lease_token,
                    lease_expires_at = excluded.lease_expires_at,
                    updated_at = excluded.updated_at
                WHERE github_pr_comments.lease_token IS NULL
                   OR github_pr_comments.lease_expires_at IS NULL
                   OR github_pr_comments.lease_expires_at <= ?
                """,
                (org_id, github_repo_id, pr_number, head_sha, now_iso, lease_token, expires_iso, now_iso),
            ).close()
            row = cur.fetchone(
                """
                SELECT * FROM github_pr_comments
                WHERE org_id = ? AND github_repo_id = ? AND pr_number = ?
                """,
                (org_id, github_repo_id, pr_number),
            )
            if row is not None and row["lease_token"] == lease_token:
                return ("acquired", lease_token, row)
            return ("busy", None, row)

    def release_pr_comment_lease(
        self,
        *,
        org_id: str,
        github_repo_id: int,
        pr_number: int,
        lease_token: str,
    ) -> bool:
        with self.transaction(write=True) as cur:
            c = cur.execute(
                """
                UPDATE github_pr_comments
                SET lease_token = NULL, lease_expires_at = NULL
                WHERE org_id = ? AND github_repo_id = ? AND pr_number = ? AND lease_token = ?
                """,
                (org_id, github_repo_id, pr_number, lease_token),
            )
            released = c.rowcount > 0
            c.close()
            return released

    def has_pr_comment_lease(
        self,
        *,
        org_id: str,
        github_repo_id: int,
        pr_number: int,
        lease_token: str,
        now_dt: datetime | None = None,
    ) -> bool:
        """Return True only if ``lease_token`` still owns an unexpired PR comment lease."""

        current_dt = now_dt if now_dt is not None else datetime.now(timezone.utc)
        now_iso = current_dt.strftime(TIME_FORMAT_MICROS)
        with self.transaction(write=False) as cur:
            row = cur.fetchone(
                """
                SELECT lease_token, lease_expires_at FROM github_pr_comments
                WHERE org_id = ? AND github_repo_id = ? AND pr_number = ?
                """,
                (org_id, github_repo_id, pr_number),
            )
            if row is None or row.get("lease_token") != lease_token:
                return False
            exp = row.get("lease_expires_at")
            if isinstance(exp, str) and exp:
                norm_exp = exp[:19] + ".000000Z" if len(exp) == 20 else exp
                if norm_exp <= now_iso:
                    return False
            return True

    def save_pr_comment(
        self,
        *,
        org_id: str,
        github_repo_id: int,
        pr_number: int,
        comment_id: int,
        head_sha: str,
        lease_token: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_micros()
        with self.transaction(write=True) as cur:
            if lease_token is not None:
                c = cur.execute(
                    """
                    UPDATE github_pr_comments
                    SET comment_id = ?,
                        head_sha = ?,
                        updated_at = ?,
                        lease_token = NULL,
                        lease_expires_at = NULL
                    WHERE org_id = ? AND github_repo_id = ? AND pr_number = ? AND lease_token = ?
                    """,
                    (comment_id, head_sha, now, org_id, github_repo_id, pr_number, lease_token),
                )
                updated_rows = c.rowcount
                c.close()
                if updated_rows == 0:
                    raise ConflictError("PR comment lease expired or was acquired by another worker")
            else:
                c = cur.execute(
                    """
                    INSERT INTO github_pr_comments (
                        org_id, github_repo_id, pr_number, comment_id, head_sha, updated_at, lease_token, lease_expires_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)
                    ON CONFLICT (org_id, github_repo_id, pr_number) DO UPDATE
                    SET comment_id = excluded.comment_id,
                        head_sha = excluded.head_sha,
                        updated_at = excluded.updated_at,
                        lease_token = NULL,
                        lease_expires_at = NULL
                    WHERE github_pr_comments.lease_token IS NULL
                    """,
                    (org_id, github_repo_id, pr_number, comment_id, head_sha, now),
                )
                updated_rows = c.rowcount
                c.close()
                if updated_rows == 0:
                    raise ConflictError("PR comment row is currently leased by another worker")
            row = cur.fetchone(
                "SELECT * FROM github_pr_comments WHERE org_id = ? AND github_repo_id = ? AND pr_number = ?",
                (org_id, github_repo_id, pr_number),
            )
            assert row is not None
            return row

    # -- workbench manual reviews ---------------------------------------------

    def list_workbench_reviews(
        self,
        *,
        org_id: str,
        target_model: str,
        repo_id: str | None = None,
    ) -> dict[tuple[str, str], dict[str, Any]]:
        with self.transaction(write=False) as cur:
            if repo_id is not None:
                rows = cur.fetchall(
                    """
                    SELECT * FROM workbench_reviews
                    WHERE org_id = ? AND repo_id = ? AND target_model = ?
                    """,
                    (org_id, repo_id, target_model),
                )
            else:
                rows = cur.fetchall(
                    """
                    SELECT * FROM workbench_reviews
                    WHERE org_id = ? AND target_model = ?
                    """,
                    (org_id, target_model),
                )
            return {(row["repo_id"], row["attempt_id"]): row for row in rows}

    def upsert_workbench_review(
        self,
        *,
        org_id: str,
        repo_id: str,
        attempt_id: str,
        target_model: str,
        review_status: str,
        note: str = "",
    ) -> dict[str, Any]:
        if review_status not in ("pending_review", "acknowledged", "archived"):
            raise SimError("review_status must be pending_review, acknowledged, or archived")
        now = utc_now()
        with self.transaction(write=True) as cur:
            exists = cur.fetchone(
                "SELECT attempt_id FROM attempts WHERE org_id = ? AND repo_id = ? AND attempt_id = ?",
                (org_id, repo_id, attempt_id),
            )
            if exists is None:
                raise SimError(f"no attempt {attempt_id} in repository {repo_id}")
            cur.execute(
                """
                INSERT INTO workbench_reviews (org_id, repo_id, attempt_id, target_model, review_status, note, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (org_id, repo_id, attempt_id, target_model)
                DO UPDATE SET review_status = excluded.review_status, note = excluded.note, updated_at = excluded.updated_at
                """,
                (org_id, repo_id, attempt_id, target_model, review_status, note, now),
            ).close()
            row = cur.fetchone(
                """
                SELECT * FROM workbench_reviews
                WHERE org_id = ? AND repo_id = ? AND attempt_id = ? AND target_model = ?
                """,
                (org_id, repo_id, attempt_id, target_model),
            )
            assert row is not None
            return row

    # -- scan cache -----------------------------------------------------------

    def get_scan_cache(
        self,
        *,
        github_repo_id: int,
        head_sha: str,
        scanner_version: str,
    ) -> dict[str, Any] | None:
        with self.transaction(write=False) as cur:
            row = cur.fetchone(
                """
                SELECT * FROM scan_cache
                WHERE github_repo_id = ? AND head_sha = ? AND scanner_version = ?
                """,
                (github_repo_id, head_sha, scanner_version),
            )
            if row is None:
                return None
            return {
                "github_repo_id": row["github_repo_id"],
                "head_sha": row["head_sha"],
                "scanner_version": row["scanner_version"],
                "full_name": row["full_name"],
                "grade": row["grade"],
                "report": json.loads(row["report_json"]),
                "created_at": row["created_at"],
            }

    def get_latest_scan_by_full_name(self, *, full_name: str, scanner_version: str) -> dict[str, Any] | None:
        order_expr = "CASE WHEN LENGTH(created_at) = 20 THEN SUBSTR(created_at, 1, 19) || '.000000Z' ELSE created_at END DESC"
        if self.dialect == "sqlite":
            order_expr += ", rowid DESC"
        with self.transaction(write=False) as cur:
            row = cur.fetchone(
                f"""
                SELECT * FROM scan_cache
                WHERE LOWER(full_name) = LOWER(?) AND scanner_version = ?
                ORDER BY {order_expr}
                LIMIT 1
                """,
                (full_name, scanner_version),
            )
            if row is None:
                return None
            return {
                "github_repo_id": row["github_repo_id"],
                "head_sha": row["head_sha"],
                "scanner_version": row["scanner_version"],
                "full_name": row["full_name"],
                "grade": row["grade"],
                "report": json.loads(row["report_json"]),
                "created_at": row["created_at"],
            }

    def put_scan_cache(
        self,
        *,
        github_repo_id: int,
        head_sha: str,
        scanner_version: str,
        full_name: str,
        grade: str,
        report: Mapping[str, Any],
    ) -> dict[str, Any]:
        now = self._next_scan_timestamp()
        payload_json = json.dumps(report, sort_keys=True, ensure_ascii=False, allow_nan=False)
        with self.transaction(write=True) as cur:
            cur.execute(
                """
                INSERT INTO scan_cache (github_repo_id, head_sha, scanner_version, full_name, grade, report_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (github_repo_id, head_sha, scanner_version)
                DO UPDATE SET full_name = excluded.full_name, grade = excluded.grade, report_json = excluded.report_json, created_at = excluded.created_at
                """,
                (github_repo_id, head_sha, scanner_version, full_name, grade, payload_json, now),
            ).close()
            return {
                "github_repo_id": github_repo_id,
                "head_sha": head_sha,
                "scanner_version": scanner_version,
                "full_name": full_name,
                "grade": grade,
                "report": dict(report),
                "created_at": now,
            }

    def touch_scan_cache(
        self,
        *,
        github_repo_id: int,
        head_sha: str,
        scanner_version: str,
    ) -> None:
        """Refresh ``created_at`` after confirming a cached scan still matches repository HEAD."""

        now = self._next_scan_timestamp()
        with self.transaction(write=True) as cur:
            cur.execute(
                """
                UPDATE scan_cache
                SET created_at = ?
                WHERE github_repo_id = ? AND head_sha = ? AND scanner_version = ?
                """,
                (now, github_repo_id, head_sha, scanner_version),
            ).close()
