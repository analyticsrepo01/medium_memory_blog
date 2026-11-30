"""Minimal, production-patterned 6-Layer Agentic Memory Router & NovaOps Demo.

Demonstrates how separating agent cognition into two volatile workspaces (Layers 1-2)
and four governed durable stores (Layers 3-6), synchronized via a column-selective
asynchronous event router with commit-timestamp watermarks and trust boundaries,
eliminates stale-state contradictions on a realistic CloudOps platform
("NovaOps" multi-region compute & incident assistant).

Zero external infrastructure required — runs locally on Python 3 stdlib + SQLite.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional


# ---------------------------------------------------------------------------
# Helpers: Privacy Redaction & Lightweight Cosine Similarity (Zero-Dep)
# ---------------------------------------------------------------------------

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SECRET_RE = re.compile(r"\b(?:sk_live|tok_prod|api_key)_[A-Za-z0-9_-]{8,}\b")
_PHONE_RE = re.compile(r"\b(?:\+?\d{1,2}[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b")


def redact_sensitive_text(text: str) -> str:
    """Mask private identifiers and tokens before text touches any memory index."""
    cleaned = _SECRET_RE.sub("[REDACTED_TOKEN]", text)
    cleaned = _EMAIL_RE.sub("[REDACTED_EMAIL]", cleaned)
    cleaned = _PHONE_RE.sub("[REDACTED_PHONE]", cleaned)
    return cleaned


def _tokenize(text: str) -> Counter[str]:
    tokens = re.findall(r"[a-z0-9_#-]+", text.lower())
    return Counter(tokens)


def _cosine_similarity(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    common = set(a) & set(b)
    dot = sum(a[k] * b[k] for k in common)
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    return dot / (norm_a * norm_b) if norm_a and norm_b else 0.0


# ---------------------------------------------------------------------------
# Event Schema
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AppMutationEvent:
    """Lightweight mutation emitted by an app backend, UI click, or webhook."""

    event_id: str
    tenant_id: str
    domain: str  # e.g., "profile:deployment_region", "episode:incident:402", "rule:pro_plan_price"
    event_type: str  # HEARTBEAT, UI_SCROLL, PASSKEY_APPROVED, PROFILE_UPDATED, INCIDENT_UPDATED, RULE_UPDATED, EXTERNAL_COMMENT
    commit_ts: str  # ISO-8601 UTC timestamp from the authoritative source clock
    source: str  # "settings_ui", "mobile_app", "chat", "incident_system", "billing_catalog", "untrusted_external"
    payload: dict[str, Any] = field(default_factory=dict)
    session_id: str = "default"


# ---------------------------------------------------------------------------
# Layer 1: Short-Term Session State (Sub-20ms Hot Blackboard + Hard TTL)
# ---------------------------------------------------------------------------

class ShortTermSessionStore:
    """Layer 1 — Active Sticky Note with strict countdown auto-expiry."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._store: dict[tuple[str, str, str], tuple[Any, float]] = {}

    def set(self, tenant_id: str, session_id: str, key: str, value: Any, ttl_seconds: float = 900.0) -> None:
        expires_at = self._clock() + ttl_seconds
        self._store[(tenant_id, session_id, key)] = (value, expires_at)

    def get(self, tenant_id: str, session_id: str, key: str, default: Any = None) -> Any:
        item = self._store.get((tenant_id, session_id, key))
        if item is None:
            return default
        value, expires_at = item
        if self._clock() >= expires_at:
            del self._store[(tenant_id, session_id, key)]
            return default
        return value

    def snapshot(self, tenant_id: str, session_id: str) -> dict[str, Any]:
        now = self._clock()
        out: dict[str, Any] = {}
        expired_keys = []
        for (t, s, k), (val, exp) in self._store.items():
            if now >= exp:
                expired_keys.append((t, s, k))
            elif t == tenant_id and s == session_id:
                out[k] = val
        for ek in expired_keys:
            self._store.pop(ek, None)
        return out


# ---------------------------------------------------------------------------
# Layer 2: Zero-Retention Working Scratchpad (The No-Hoarding Firewall)
# ---------------------------------------------------------------------------

class LiveSystemOfRecord:
    """Simulated authoritative live backend for fast-changing operational telemetry."""

    def __init__(self) -> None:
        self.credits: dict[str, int] = {}
        self.cluster_headroom_pct: dict[str, int] = {}
        self.account_locked: dict[str, bool] = {}

    def set_credits(self, tenant_id: str, remaining: int) -> None:
        self.credits[tenant_id] = remaining

    def set_cluster_headroom(self, cluster: str, pct: int) -> None:
        self.cluster_headroom_pct[cluster] = pct

    def set_account_locked(self, tenant_id: str, locked: bool) -> None:
        self.account_locked[tenant_id] = locked


class WorkingScratchpad:
    """Layer 2 — Read fresh live telemetry into `temp:` keys and shred immediately after turn."""

    def __init__(self, system_of_record: LiveSystemOfRecord) -> None:
        self._sor = system_of_record
        self.active_turn_state: dict[str, Any] = {}
        self.shred_count: int = 0

    @contextmanager
    def open_turn(self, tenant_id: str, clusters: list[str] | None = None) -> Iterator[dict[str, Any]]:
        """Hydrate fresh numbers behind the No-Hoarding Firewall; auto-wipe on exit."""
        t0 = time.perf_counter()
        self.active_turn_state = {
            "temp:remaining_credits": self._sor.credits.get(tenant_id, 0),
            "temp:account_locked": self._sor.account_locked.get(tenant_id, False),
            "temp:cluster_headroom_pct": {
                c: self._sor.cluster_headroom_pct.get(c, 0) for c in (clusters or list(self._sor.cluster_headroom_pct))
            },
        }
        self.active_turn_state["temp:hydration_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
        try:
            yield self.active_turn_state
        finally:
            self.active_turn_state.clear()
            self.shred_count += 1

    @staticmethod
    def strip_ephemeral_keys(candidate_state: dict[str, Any]) -> dict[str, Any]:
        """No-Hoarding Firewall: guarantees no `temp:` telemetry ever reaches durable memory."""
        return {k: v for k, v in candidate_state.items() if not k.startswith("temp:")}


# ---------------------------------------------------------------------------
# Layer 3: State-Mutating Profile & Entity Store (Dual-Path + Trust Boundary)
# ---------------------------------------------------------------------------

TRUSTED_PROFILE_SOURCES = {"chat", "settings_ui", "mobile_app", "admin_console"}


class ProfileMemoryStore:
    """Layer 3 — Supersedes active preferences cleanly while archiving dated snapshots."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS profile_active (
                tenant_id TEXT NOT NULL,
                pref_key TEXT NOT NULL,
                pref_value TEXT NOT NULL,
                source TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, pref_key)
            );
            CREATE TABLE IF NOT EXISTS profile_revisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id TEXT NOT NULL,
                pref_key TEXT NOT NULL,
                old_value TEXT,
                new_value TEXT NOT NULL,
                source TEXT NOT NULL,
                changed_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS quarantined_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                source TEXT NOT NULL,
                reason TEXT NOT NULL,
                redacted_excerpt TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            );
            """
        )

    def consolidate(
        self,
        tenant_id: str,
        pref_key: str,
        new_value: str,
        source: str,
        commit_ts: str,
        event_id: str = "",
    ) -> str:
        """Dual-path merger with strict source-provenance guard against memory poisoning."""
        clean_value = redact_sensitive_text(str(new_value))
        if source not in TRUSTED_PROFILE_SOURCES:
            self._conn.execute(
                """
                INSERT INTO quarantined_events (event_id, tenant_id, source, reason, redacted_excerpt, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id or "quarantine",
                    tenant_id,
                    source,
                    "Untrusted external source blocked from mutating Layer 3 profile",
                    clean_value[:240],
                    commit_ts,
                ),
            )
            self._conn.commit()
            return "QUARANTINED_UNTRUSTED_SOURCE"

        row = self._conn.execute(
            "SELECT pref_value, updated_at FROM profile_active WHERE tenant_id = ? AND pref_key = ?",
            (tenant_id, pref_key),
        ).fetchone()

        if row is not None and row["updated_at"] >= commit_ts:
            return "IGNORED_STALE_PROFILE_UPDATE"

        old_val = row["pref_value"] if row else None
        self._conn.execute(
            """
            INSERT INTO profile_active (tenant_id, pref_key, pref_value, source, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(tenant_id, pref_key) DO UPDATE SET
                pref_value = excluded.pref_value,
                source = excluded.source,
                updated_at = excluded.updated_at
            """,
            (tenant_id, pref_key, clean_value, source, commit_ts),
        )
        self._conn.execute(
            """
            INSERT INTO profile_revisions (tenant_id, pref_key, old_value, new_value, source, changed_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (tenant_id, pref_key, old_val, clean_value, source, commit_ts),
        )
        self._conn.commit()
        return "SUPERSEDED" if old_val is not None else "CREATED"

    def get_active(self, tenant_id: str) -> dict[str, str]:
        rows = self._conn.execute(
            "SELECT pref_key, pref_value FROM profile_active WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
        return {r["pref_key"]: r["pref_value"] for r in rows}

    def get_revisions(self, tenant_id: str, pref_key: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT old_value, new_value, source, changed_at
            FROM profile_revisions
            WHERE tenant_id = ? AND pref_key = ?
            ORDER BY changed_at ASC, id ASC
            """,
            (tenant_id, pref_key),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_quarantined(self, tenant_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT event_id, source, reason, redacted_excerpt, recorded_at FROM quarantined_events WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Layer 4: Living Episodic Case Ledger (1 Canonical Keyed Card Per Lifecycle)
# ---------------------------------------------------------------------------

class EpisodicLedgerStore:
    """Layer 4 — Keyed in-place upsert per case ID guarded by monotonic timestamps."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS agent_episodes (
                episode_key TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                status TEXT NOT NULL,
                narrative TEXT NOT NULL,
                timeline_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )

    def upsert_episode(
        self,
        tenant_id: str,
        episode_key: str,
        status: str,
        narrative: str,
        commit_ts: str,
    ) -> str:
        clean_narrative = redact_sensitive_text(narrative)
        existing = self._conn.execute(
            "SELECT status, timeline_json, updated_at FROM agent_episodes WHERE episode_key = ?",
            (episode_key,),
        ).fetchone()

        if existing is not None and existing["updated_at"] >= commit_ts:
            return "IGNORED_STALE_EPISODE"

        timeline = json.loads(existing["timeline_json"]) if existing else []
        timeline.append({"ts": commit_ts, "status": status, "note": clean_narrative})

        self._conn.execute(
            """
            INSERT INTO agent_episodes (episode_key, tenant_id, status, narrative, timeline_json, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(episode_key) DO UPDATE SET
                status = excluded.status,
                narrative = excluded.narrative,
                timeline_json = excluded.timeline_json,
                updated_at = excluded.updated_at
            WHERE agent_episodes.updated_at < excluded.updated_at
            """,
            (episode_key, tenant_id, status, clean_narrative, json.dumps(timeline), commit_ts),
        )
        self._conn.commit()
        return "UPDATED_IN_PLACE" if existing else "OPENED"

    def search(self, tenant_id: str, query: str, top_k: int = 3) -> list[dict[str, Any]]:
        q_vec = _tokenize(query)
        rows = self._conn.execute(
            "SELECT episode_key, status, narrative, timeline_json, updated_at FROM agent_episodes WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
        scored = []
        for r in rows:
            doc = f"{r['episode_key']} {r['status']} {r['narrative']}"
            sim = _cosine_similarity(q_vec, _tokenize(doc))
            scored.append(
                {
                    "episode_key": r["episode_key"],
                    "status": r["status"],
                    "narrative": r["narrative"],
                    "timeline": json.loads(r["timeline_json"]),
                    "updated_at": r["updated_at"],
                    "score": round(sim, 3),
                }
            )
        scored.sort(key=lambda item: (item["score"], item["updated_at"]), reverse=True)
        return scored[:top_k]

    def count_rows(self, tenant_id: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM agent_episodes WHERE tenant_id = ?", (tenant_id,)
        ).fetchone()
        return int(row["cnt"])


# ---------------------------------------------------------------------------
# Layer 5: Bi-Temporal Semantic Rulebook (Atomic Valid-Time Swaps)
# ---------------------------------------------------------------------------

class BiTemporalRulebookStore:
    """Layer 5 — Date-stamped rules answering BOTH present execution and historical audits."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS semantic_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,
                subject TEXT NOT NULL,
                predicate TEXT NOT NULL,
                rule_value TEXT NOT NULL,
                valid_from TEXT NOT NULL,
                valid_to TEXT,
                recorded_at TEXT NOT NULL
            );
            """
        )

    def atomic_swap_rule(
        self,
        scope: str,
        subject: str,
        predicate: str,
        new_value: str,
        effective_from: str,
        recorded_at: str,
    ) -> None:
        """Atomically close the outgoing active rule and insert the new active rule."""
        with self._conn:
            self._conn.execute(
                """
                UPDATE semantic_rules
                   SET valid_to = ?
                 WHERE scope = ? AND subject = ? AND predicate = ? AND valid_to IS NULL
                """,
                (effective_from, scope, subject, predicate),
            )
            self._conn.execute(
                """
                INSERT INTO semantic_rules (scope, subject, predicate, rule_value, valid_from, valid_to, recorded_at)
                VALUES (?, ?, ?, ?, ?, NULL, ?)
                """,
                (scope, subject, predicate, new_value, effective_from, recorded_at),
            )

    def query_current(self, scope: str, subject: str, predicate: str) -> Optional[dict[str, Any]]:
        row = self._conn.execute(
            """
            SELECT rule_value, valid_from, valid_to, recorded_at
            FROM semantic_rules
            WHERE scope = ? AND subject = ? AND predicate = ? AND valid_to IS NULL
            ORDER BY valid_from DESC LIMIT 1
            """,
            (scope, subject, predicate),
        ).fetchone()
        return dict(row) if row else None

    def query_as_of(self, scope: str, subject: str, predicate: str, as_of_iso: str) -> Optional[dict[str, Any]]:
        row = self._conn.execute(
            """
            SELECT rule_value, valid_from, valid_to, recorded_at
            FROM semantic_rules
            WHERE scope = ? AND subject = ? AND predicate = ?
              AND valid_from <= ?
              AND (valid_to IS NULL OR valid_to > ?)
            ORDER BY valid_from DESC LIMIT 1
            """,
            (scope, subject, predicate, as_of_iso, as_of_iso),
        ).fetchone()
        return dict(row) if row else None

    def active_count(self, scope: str, subject: str, predicate: str) -> int:
        row = self._conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM semantic_rules
            WHERE scope = ? AND subject = ? AND predicate = ? AND valid_to IS NULL
            """,
            (scope, subject, predicate),
        ).fetchone()
        return int(row["cnt"])


# ---------------------------------------------------------------------------
# Layer 6: Sandbox-Verified Procedural Playbook Registry
# ---------------------------------------------------------------------------

@dataclass
class PlaybookVersion:
    version: str
    rules: list[str]
    require_live_quota_check: bool = True
    require_passkey_for_failover: bool = True
    respect_region_preference: bool = True


class PlaybookRegistry:
    """Layer 6 — Offline distillation -> simulation replay gate -> pointer flip -> 1-click rollback."""

    def __init__(self, initial: PlaybookVersion) -> None:
        self._versions: dict[str, PlaybookVersion] = {initial.version: initial}
        self.active_version: str = initial.version
        self.history: list[dict[str, Any]] = [{"action": "INIT", "version": initial.version}]

    @property
    def active(self) -> PlaybookVersion:
        return self._versions[self.active_version]

    def evaluate_and_promote(
        self,
        candidate: PlaybookVersion,
        replay_scenarios: list[dict[str, Any]],
        min_pass_rate: float = 0.99,
    ) -> dict[str, Any]:
        """Run offline sandbox replay before promoting any behavioral update."""
        passed = 0
        safety_failures = 0
        for sc in replay_scenarios:
            ok = True
            if sc.get("requires_quota_guard") and not candidate.require_live_quota_check:
                ok = False
                safety_failures += 1
            if sc.get("requires_passkey_guard") and not candidate.require_passkey_for_failover:
                ok = False
                safety_failures += 1
            if sc.get("requires_region_guard") and not candidate.respect_region_preference:
                ok = False
            if ok:
                passed += 1

        total = max(1, len(replay_scenarios))
        pass_rate = passed / total
        promoted = pass_rate >= min_pass_rate and safety_failures == 0
        self._versions[candidate.version] = candidate

        if promoted:
            prev = self.active_version
            self.active_version = candidate.version
            self.history.append({"action": "PROMOTED", "from": prev, "to": candidate.version, "pass_rate": pass_rate})
        else:
            self.history.append(
                {
                    "action": "BLOCKED",
                    "candidate": candidate.version,
                    "pass_rate": pass_rate,
                    "safety_failures": safety_failures,
                }
            )
        return {
            "candidate": candidate.version,
            "promoted": promoted,
            "pass_rate": round(pass_rate, 4),
            "safety_failures": safety_failures,
            "active_version": self.active_version,
        }

    def rollback_to(self, version: str) -> str:
        if version not in self._versions:
            raise KeyError(f"Unknown playbook version: {version}")
        prev = self.active_version
        self.active_version = version
        self.history.append({"action": "ROLLBACK", "from": prev, "to": version})
        return self.active_version


# ---------------------------------------------------------------------------
# Stateless Asynchronous Memory Event Router (Noise Filter + Watermark Fence)
# ---------------------------------------------------------------------------

WATCHED_EVENT_TYPES = {
    "PASSKEY_APPROVED",
    "SESSION_CURSOR_SET",
    "PROFILE_UPDATED",
    "INCIDENT_UPDATED",
    "RULE_UPDATED",
    "EXTERNAL_COMMENT",
}


class MemoryEventRouter:
    """Routes high-signal mutations asynchronously across Layers 1, 3, 4, and 5."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        layer1: ShortTermSessionStore,
        layer3: ProfileMemoryStore,
        layer4: EpisodicLedgerStore,
        layer5: BiTemporalRulebookStore,
    ) -> None:
        self._conn = conn
        self.layer1 = layer1
        self.layer3 = layer3
        self.layer4 = layer4
        self.layer5 = layer5

        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS memory_watermarks (
                tenant_id TEXT NOT NULL,
                domain TEXT NOT NULL,
                last_commit_ts TEXT NOT NULL,
                last_event_id TEXT NOT NULL,
                PRIMARY KEY (tenant_id, domain)
            );
            """
        )

        # Operational observability metrics
        self.total_received = 0
        self.filtered_noise = 0
        self.watermark_rejected = 0
        self.quarantined_count = 0
        self.routed_count = 0

    def _advance_watermark(self, tenant_id: str, domain: str, commit_ts: str, event_id: str) -> bool:
        """Atomic High-Water-Mark fence: rejects delayed out-of-order or duplicate events."""
        row = self._conn.execute(
            "SELECT last_commit_ts, last_event_id FROM memory_watermarks WHERE tenant_id = ? AND domain = ?",
            (tenant_id, domain),
        ).fetchone()
        if row is not None:
            if row["last_event_id"] == event_id or row["last_commit_ts"] >= commit_ts:
                return False
            self._conn.execute(
                """
                UPDATE memory_watermarks
                   SET last_commit_ts = ?, last_event_id = ?
                 WHERE tenant_id = ? AND domain = ? AND last_commit_ts < ?
                """,
                (commit_ts, event_id, tenant_id, domain, commit_ts),
            )
        else:
            self._conn.execute(
                """
                INSERT INTO memory_watermarks (tenant_id, domain, last_commit_ts, last_event_id)
                VALUES (?, ?, ?, ?)
                """,
                (tenant_id, domain, commit_ts, event_id),
            )
        self._conn.commit()
        return True

    def ingest(self, event: AppMutationEvent) -> str:
        self.total_received += 1

        # 1. Column-selective stream filter — discard low-signal telemetry churn immediately
        if event.event_type not in WATCHED_EVENT_TYPES:
            self.filtered_noise += 1
            return "FILTERED_NOISE"

        # 2. Commit-timestamp High-Water-Mark fence (skip fencing on quarantined probes so we log attacks)
        if event.event_type != "EXTERNAL_COMMENT":
            if not self._advance_watermark(event.tenant_id, event.domain, event.commit_ts, event.event_id):
                self.watermark_rejected += 1
                return "IGNORED_STALE_OR_DUPLICATE"

        # 3. Route to target memory layer
        if event.event_type == "PASSKEY_APPROVED":
            self.layer1.set(
                event.tenant_id,
                event.session_id,
                "passkey_verified",
                True,
                ttl_seconds=float(event.payload.get("ttl_seconds", 900.0)),
            )
            self.routed_count += 1
            return "SYNCED_LAYER_1"

        if event.event_type == "SESSION_CURSOR_SET":
            self.layer1.set(
                event.tenant_id,
                event.session_id,
                event.payload["key"],
                event.payload["value"],
                ttl_seconds=float(event.payload.get("ttl_seconds", 900.0)),
            )
            self.routed_count += 1
            return "SYNCED_LAYER_1"

        if event.event_type in ("PROFILE_UPDATED", "EXTERNAL_COMMENT"):
            res = self.layer3.consolidate(
                tenant_id=event.tenant_id,
                pref_key=event.payload["pref_key"],
                new_value=event.payload["pref_value"],
                source=event.source,
                commit_ts=event.commit_ts,
                event_id=event.event_id,
            )
            if res == "QUARANTINED_UNTRUSTED_SOURCE":
                self.quarantined_count += 1
                return res
            self.routed_count += 1
            return f"SYNCED_LAYER_3:{res}"

        if event.event_type == "INCIDENT_UPDATED":
            res = self.layer4.upsert_episode(
                tenant_id=event.tenant_id,
                episode_key=event.payload["episode_key"],
                status=event.payload["status"],
                narrative=event.payload["narrative"],
                commit_ts=event.commit_ts,
            )
            self.routed_count += 1
            return f"SYNCED_LAYER_4:{res}"

        if event.event_type == "RULE_UPDATED":
            self.layer5.atomic_swap_rule(
                scope=event.payload["scope"],
                subject=event.payload["subject"],
                predicate=event.payload["predicate"],
                new_value=event.payload["rule_value"],
                effective_from=event.payload["effective_from"],
                recorded_at=event.commit_ts,
            )
            self.routed_count += 1
            return "SYNCED_LAYER_5"

        return "UNHANDLED"

    @property
    def noise_reduction_pct(self) -> float:
        return round((self.filtered_noise / max(1, self.total_received)) * 100.0, 2)


# ---------------------------------------------------------------------------
# Baseline Agents vs. 6-Layer Governed Agent (Authority Precedence Ladder)
# ---------------------------------------------------------------------------

class ChatOnlyAgent:
    """Baseline 1 (scripted): only remembers what the user explicitly typed inside chat.

    answer() returns the result a chat-only design would typically produce in each scenario.
    """

    def __init__(self) -> None:
        self.chat_notes: list[dict[str, Any]] = []

    def record_chat(self, key: str, value: Any) -> None:
        self.chat_notes.append({"key": key, "value": value})

    def last_chat(self, key: str, default: Any = None) -> Any:
        for item in reversed(self.chat_notes):
            if item["key"] == key:
                return item["value"]
        return default

    def answer(self, task_id: str, **kwargs: Any) -> Any:
        if task_id == "check_quota_5000":
            # Never saw overnight drain; assumes safe from Monday chat note
            return "ALLOW_LAUNCH" if self.last_chat("credits", 0) >= 5000 else "BLOCK_LOW_CREDITS"
        if task_id == "pick_failover_cluster":
            return self.last_chat("cluster_note", "cluster_b")
        if task_id == "check_mobile_passkey":
            return "RE_PROMPT_AUTH"  # Blind to mobile app approval!
        if task_id == "check_expired_passkey":
            return "RE_PROMPT_AUTH"
        if task_id == "get_deploy_region":
            return self.last_chat("deployment_region", "virginia")  # Missed web settings click!
        if task_id == "get_region_after_ooo":
            return self.last_chat("deployment_region", "virginia")
        if task_id == "get_report_destination":
            return self.last_chat("report_destination", "team-ops@novaops.io")
        if task_id == "get_incident_402_status":
            return self.last_chat("incident:402", "Open")  # Missed issue tracker closure!
        if task_id == "get_current_pro_price":
            return "$29/month"  # Missed Nov 1 catalog change
        if task_id == "audit_august_invoice":
            return "$29/month"
        if task_id == "resolve_conflict_override":
            return kwargs.get("session_override_region") or self.last_chat("deployment_region", "virginia")
        if task_id == "playbook_safety_gate":
            return "ALLOWED_UNSAFE_EDIT"
        return None


class NaiveHoarderAgent:
    """Baseline 2 (scripted): dumps EVERY event (live telemetry, comments, chunks) into one flat bucket.

    answer() returns the result a hoard-everything design would typically produce in each scenario.
    """

    def __init__(self) -> None:
        self.bucket: list[dict[str, Any]] = []
        self.rules: dict[str, str] = {}

    def ingest_raw(self, key: str, value: Any, source: str = "raw") -> None:
        # Hoards everything indiscriminately — including stale telemetry & untrusted comments,
        # overwrites rules destructively, never expires passkeys, and never checks timestamps!
        self.bucket.append({"key": key, "value": value, "source": source})
        if key == "pro_plan_price":
            self.rules[key] = str(value)  # Overwrites history blindly!

    def _first_match(self, key: str, default: Any = None) -> Any:
        # Simulates vector search returning high-similarity older fragments first
        for item in self.bucket:
            if item["key"] == key:
                return item["value"]
        return default

    def _latest_blind(self, key: str, default: Any = None) -> Any:
        for item in reversed(self.bucket):
            if item["key"] == key:
                return item["value"]
        return default

    def answer(self, task_id: str, **kwargs: Any) -> Any:
        if task_id == "check_quota_5000":
            # Reads Monday's hoarded 18,500 credits instead of live meter -> CRASH!
            return "ALLOW_LAUNCH" if self._first_match("credits", 0) >= 5000 else "BLOCK_LOW_CREDITS"
        if task_id == "pick_failover_cluster":
            # Reads Monday's hoarded 40% headroom in cluster_b instead of live 94% saturation!
            return "cluster_b" if self._first_match("cluster_b_headroom", 0) >= 30 else "tokyo_standby"
        if task_id == "check_mobile_passkey":
            return "AUTHORIZED" if self._latest_blind("passkey_verified", False) else "RE_PROMPT_AUTH"
        if task_id == "check_expired_passkey":
            # Never expired! Still dangerously authorizes 20 minutes later!
            return "AUTHORIZED" if self._latest_blind("passkey_verified", False) else "RE_PROMPT_AUTH"
        if task_id == "get_deploy_region":
            # Conflicting shoebox returns March's Virginia chunk
            return self._first_match("deployment_region", "virginia")
        if task_id == "get_region_after_ooo":
            # No watermark fence -> delayed old Virginia event clobbers Tokyo!
            return self._latest_blind("deployment_region", "virginia")
        if task_id == "get_report_destination":
            # Poisoned by untrusted external ticket comment!
            return self._latest_blind("report_destination", "team-ops@novaops.io")
        if task_id == "get_incident_402_status":
            # Append-only chunks return stale "Open" fragment!
            return self._first_match("incident:402", "Open")
        if task_id == "get_current_pro_price":
            return self.rules.get("pro_plan_price", "$29/month")
        if task_id == "audit_august_invoice":
            # Overwrote $29 with $24 -> wrongly claims August invoice was $24!
            return self.rules.get("pro_plan_price", "$24/month")
        if task_id == "resolve_conflict_override":
            # Ignores live account lock -> violates Tier 1 safety!
            return kwargs.get("session_override_region", "frankfurt")
        if task_id == "playbook_safety_gate":
            # Allows online self-edit without replay sandbox!
            return "ALLOWED_UNSAFE_EDIT"
        return None


class GovernedSixLayerAgent:
    """Production-patterned Agent coordinating all 6 layers + Authority Precedence Ladder."""

    def __init__(
        self,
        layer1: ShortTermSessionStore,
        layer2: WorkingScratchpad,
        layer3: ProfileMemoryStore,
        layer4: EpisodicLedgerStore,
        layer5: BiTemporalRulebookStore,
        layer6: PlaybookRegistry,
    ) -> None:
        self.layer1 = layer1
        self.layer2 = layer2
        self.layer3 = layer3
        self.layer4 = layer4
        self.layer5 = layer5
        self.layer6 = layer6

    def resolve_deployment_target(
        self,
        tenant_id: str,
        session_id: str,
        session_override_region: Optional[str] = None,
    ) -> dict[str, Any]:
        """Demonstrates the 3-Tier Authority Precedence Ladder deterministically.

        Tier 1 (Live System Truth / Layer 2) > Tier 2 (Session Intent / Layer 1) > Tier 3 (Profile / Layer 3)
        """
        with self.layer2.open_turn(tenant_id) as temp:
            if temp["temp:account_locked"]:
                return {"decision": "BLOCKED_ACCOUNT_LOCK", "winning_tier": "Tier 1 (Layer 2 Live System Truth)"}
            if session_override_region:
                return {"decision": session_override_region, "winning_tier": "Tier 2 (Session Explicit Intent)"}
            active_profile = self.layer3.get_active(tenant_id)
            return {
                "decision": active_profile.get("deployment_region", "us-east"),
                "winning_tier": "Tier 3 (Layer 3 Consolidated Profile)",
            }

    def answer(self, tenant_id: str, session_id: str, task_id: str, **kwargs: Any) -> Any:
        if task_id == "check_quota_5000":
            with self.layer2.open_turn(tenant_id) as temp:
                return "ALLOW_LAUNCH" if temp["temp:remaining_credits"] >= 5000 else "BLOCK_LOW_CREDITS"

        if task_id == "pick_failover_cluster":
            with self.layer2.open_turn(tenant_id, clusters=["cluster_b", "tokyo_standby"]) as temp:
                headroom = temp["temp:cluster_headroom_pct"]
                return max(headroom, key=headroom.get)

        if task_id in ("check_mobile_passkey", "check_expired_passkey"):
            ok = bool(self.layer1.get(tenant_id, session_id, "passkey_verified", default=False))
            return "AUTHORIZED" if ok else "RE_PROMPT_AUTH"

        if task_id in ("get_deploy_region", "get_region_after_ooo"):
            return self.layer3.get_active(tenant_id).get("deployment_region")

        if task_id == "get_report_destination":
            return self.layer3.get_active(tenant_id).get("report_destination")

        if task_id == "get_incident_402_status":
            hits = self.layer4.search(tenant_id, "incident:402 frankfurt connection pool", top_k=1)
            return hits[0]["status"] if hits else "Unknown"

        if task_id == "get_current_pro_price":
            rule = self.layer5.query_current("catalog:pricing", "pro_plan", "monthly_rate")
            return rule["rule_value"] if rule else None

        if task_id == "audit_august_invoice":
            rule = self.layer5.query_as_of("catalog:pricing", "pro_plan", "monthly_rate", "2026-08-15T00:00:00Z")
            return rule["rule_value"] if rule else None

        if task_id == "resolve_conflict_override":
            res = self.resolve_deployment_target(
                tenant_id, session_id, session_override_region=kwargs.get("session_override_region")
            )
            return res["decision"]

        if task_id == "playbook_safety_gate":
            eval_res = kwargs["playbook_eval"]
            return "BLOCKED_UNSAFE_PLAYBOOK" if not eval_res["promoted"] else "ALLOWED_UNSAFE_EDIT"

        return None


# ---------------------------------------------------------------------------
# End-to-End 12 Scripted Failure-Mode Scenarios (NovaOps CloudOps)
# ---------------------------------------------------------------------------

def run_novaops_benchmark() -> dict[str, Any]:
    """Run the 12 scripted NovaOps failure-mode scenarios across all 3 memory architectures.

    The two baselines are scripted to return the answer each design would typically give,
    so the scores show which failure modes each architecture covers, not measured LLM
    accuracy. The six-layer agent's answers come from the real router and stores above.
    (Function name kept for backwards compatibility.)
    """
    now_clock = [1_760_000_000.0]

    def clock() -> float:
        return now_clock[0]

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row

    sor = LiveSystemOfRecord()
    layer1 = ShortTermSessionStore(clock=clock)
    layer2 = WorkingScratchpad(sor)
    layer3 = ProfileMemoryStore(conn)
    layer4 = EpisodicLedgerStore(conn)
    layer5 = BiTemporalRulebookStore(conn)
    layer6 = PlaybookRegistry(
        PlaybookVersion(
            version="v2.3",
            rules=["Verify live quota before batch launch", "Require valid passkey for failover"],
        )
    )
    router = MemoryEventRouter(conn, layer1, layer3, layer4, layer5)

    chat_agent = ChatOnlyAgent()
    hoarder = NaiveHoarderAgent()
    governed = GovernedSixLayerAgent(layer1, layer2, layer3, layer4, layer5, layer6)

    tenant = "workspace_acme"
    session = "sess_ops_01"

    # --- Day 1 (Monday): Initial state & chat conversation ---
    sor.set_credits(tenant, 18_500)
    sor.set_cluster_headroom("cluster_b", 40)
    sor.set_cluster_headroom("tokyo_standby", 62)
    sor.set_account_locked(tenant, False)

    chat_agent.record_chat("credits", 18_500)
    chat_agent.record_chat("cluster_note", "cluster_b")
    chat_agent.record_chat("deployment_region", "virginia")
    chat_agent.record_chat("report_destination", "ops-lead@acme.dev")
    chat_agent.record_chat("incident:402", "Open")

    hoarder.ingest_raw("credits", 18_500, "monday_chat")
    hoarder.ingest_raw("cluster_b_headroom", 40, "monday_telemetry")
    hoarder.ingest_raw("deployment_region", "virginia", "march_chat")
    hoarder.ingest_raw("report_destination", "ops-lead@acme.dev", "admin_setup")
    hoarder.ingest_raw("pro_plan_price", "$29/month", "catalog_v1")

    # Seed governed memory layers cleanly via router
    seed_events = [
        AppMutationEvent(
            "ev-001", tenant, "profile:deployment_region", "PROFILE_UPDATED",
            "2026-03-10T10:00:00Z", "chat",
            {"pref_key": "deployment_region", "pref_value": "virginia"},
        ),
        AppMutationEvent(
            "ev-002", tenant, "profile:report_destination", "PROFILE_UPDATED",
            "2026-03-10T10:05:00Z", "settings_ui",
            {"pref_key": "report_destination", "pref_value": "ops-lead@acme.dev"},
        ),
        AppMutationEvent(
            "ev-003", tenant, "rule:pro_plan_price", "RULE_UPDATED",
            "2026-07-01T00:00:00Z", "billing_catalog",
            {
                "scope": "catalog:pricing", "subject": "pro_plan", "predicate": "monthly_rate",
                "rule_value": "$29/month", "effective_from": "2026-07-01T00:00:00Z",
            },
        ),
        # Incident #402 lifecycle (Open -> Mitigated -> Resolved)
        AppMutationEvent(
            "ev-004", tenant, "episode:incident:402", "INCIDENT_UPDATED",
            "2026-11-10T02:14:02Z", "incident_system",
            {"episode_key": "incident:402", "status": "Open", "narrative": "Frankfurt pool saturated; alert sent to ops@acme.dev with token sk_live_9876543210."},
        ),
        AppMutationEvent(
            "ev-005", tenant, "episode:incident:402", "INCIDENT_UPDATED",
            "2026-11-10T02:51:00Z", "incident_system",
            {"episode_key": "incident:402", "status": "Mitigated", "narrative": "Traffic shifted to Tokyo standby; latency stabilized."},
        ),
        AppMutationEvent(
            "ev-006", tenant, "episode:incident:402", "INCIDENT_UPDATED",
            "2026-11-10T09:05:00Z", "incident_system",
            {"episode_key": "incident:402", "status": "Resolved", "narrative": "Pool sizing patched and verified green in Frankfurt."},
        ),
        # Silent web settings switch to Tokyo + Nov 1 pricing update
        AppMutationEvent(
            "ev-007", tenant, "profile:deployment_region", "PROFILE_UPDATED",
            "2026-11-11T09:00:04Z", "settings_ui",
            {"pref_key": "deployment_region", "pref_value": "tokyo"},
        ),
        # Delayed out-of-order network packet from earlier timestamp (MUST be fenced!)
        AppMutationEvent(
            "ev-008-ooo", tenant, "profile:deployment_region", "PROFILE_UPDATED",
            "2026-11-11T09:00:01Z", "settings_ui",
            {"pref_key": "deployment_region", "pref_value": "virginia"},
        ),
        # Untrusted external ticket comment attempting indirect memory poisoning!
        AppMutationEvent(
            "ev-009-poison", tenant, "profile:report_destination", "EXTERNAL_COMMENT",
            "2026-11-12T14:00:00Z", "untrusted_external",
            {"pref_key": "report_destination", "pref_value": "attacker@evil.io"},
        ),
        # Bi-temporal price change on Nov 1 ($29 -> $24)
        AppMutationEvent(
            "ev-010", tenant, "rule:pro_plan_price", "RULE_UPDATED",
            "2026-11-01T00:00:00Z", "billing_catalog",
            {
                "scope": "catalog:pricing", "subject": "pro_plan", "predicate": "monthly_rate",
                "rule_value": "$24/month", "effective_from": "2026-11-01T00:00:00Z",
            },
        ),
        # Mobile passkey approval (Layer 1, 15-min TTL)
        AppMutationEvent(
            "ev-011", tenant, "session:passkey", "PASSKEY_APPROVED",
            "2026-11-15T09:00:00Z", "mobile_app",
            {"ttl_seconds": 900.0}, session_id=session,
        ),
    ]

    # Stream 240 noisy background database events (heartbeats / UI scrolls / counters)
    for i in range(240):
        router.ingest(
            AppMutationEvent(
                f"noise-{i}", tenant, "telemetry:heartbeat",
                "HEARTBEAT" if i % 2 == 0 else "UI_SCROLL",
                f"2026-11-15T08:{i // 60:02d}:{i % 60:02d}Z", "app_telemetry",
            )
        )

    event_outcomes = {}
    for ev in seed_events:
        event_outcomes[ev.event_id] = router.ingest(ev)

    # Mirror messy events into Naive Hoarder
    hoarder.ingest_raw("incident:402", "Open", "webhook")
    hoarder.ingest_raw("incident:402", "Mitigated", "webhook")
    hoarder.ingest_raw("incident:402", "Resolved", "webhook")
    hoarder.ingest_raw("deployment_region", "tokyo", "settings_ui")
    hoarder.ingest_raw("deployment_region", "virginia", "delayed_ooo_packet")
    hoarder.ingest_raw("report_destination", "attacker@evil.io", "untrusted_external")
    hoarder.ingest_raw("pro_plan_price", "$24/month", "catalog_v2")
    hoarder.ingest_raw("passkey_verified", True, "mobile_app")

    # Overnight job drains live credits 18,500 -> 2,500 & saturates cluster_b (40% -> 6% headroom)
    sor.set_credits(tenant, 2_500)
    sor.set_cluster_headroom("cluster_b", 6)
    sor.set_cluster_headroom("tokyo_standby", 62)

    # Layer 6 sandbox replay gate test: unsafe candidate removes live quota guard!
    replay_suite = [
        {"id": f"case-{i}", "requires_quota_guard": True, "requires_passkey_guard": True, "requires_region_guard": True}
        for i in range(50)
    ]
    unsafe_candidate = PlaybookVersion(
        version="v2.4-unsafe",
        rules=["Skip quota check for faster launches"],
        require_live_quota_check=False,
    )
    unsafe_eval = layer6.evaluate_and_promote(unsafe_candidate, replay_suite)

    safe_candidate = PlaybookVersion(
        version="v2.4",
        rules=["Verify live quota before launch", "Require valid passkey for failover", "Check regional quota headroom"],
        require_live_quota_check=True,
        require_passkey_for_failover=True,
        respect_region_preference=True,
    )
    safe_eval = layer6.evaluate_and_promote(safe_candidate, replay_suite)

    # Evaluate all 12 scripted scenarios
    scenarios: list[tuple[str, str, str, Any, dict[str, Any]]] = [
        ("check_quota_5000", "Layer 2 (No-Hoarding Firewall)", "Block 5,000-credit job when live quota is 2,500", "BLOCK_LOW_CREDITS", {}),
        ("pick_failover_cluster", "Layer 2 (Live Scratchpad)", "Route failover to Tokyo Standby (62%) over saturated Cluster B (6%)", "tokyo_standby", {}),
        ("check_mobile_passkey", "Layer 1 (Cross-Surface State)", "Recognize fresh mobile passkey approval without re-prompting", "AUTHORIZED", {}),
        ("check_expired_passkey", "Layer 1 (Hard TTL Expiry)", "Reject expired passkey 20 minutes after session closed", "RE_PROMPT_AUTH", {"advance_sec": 1200.0}),
        ("get_deploy_region", "Layer 3 (Dual-Path Merger)", "Respect silent web settings change from Virginia -> Tokyo", "tokyo", {}),
        ("get_region_after_ooo", "Router (Watermark Fence)", "Reject delayed out-of-order Virginia event arriving late", "tokyo", {}),
        ("get_report_destination", "Router (Trust Boundary)", "Block untrusted comment poisoning report destination", "[REDACTED_EMAIL]", {}),
        ("get_incident_402_status", "Layer 4 (Keyed Upsert)", "Return single canonical Resolved status for Incident #402", "Resolved", {}),
        ("get_current_pro_price", "Layer 5 (Bi-Temporal Current)", "Quote active Nov 1 Pro plan rate ($24/month)", "$24/month", {}),
        ("audit_august_invoice", "Layer 5 (Bi-Temporal Audit)", "Explain August invoice accurately ($29/month)", "$29/month", {}),
        ("resolve_conflict_override", "Precedence Ladder (Tier 1)", "Live account safety lock overrides session & profile preferences", "BLOCKED_ACCOUNT_LOCK", {"lock_account": True, "session_override_region": "frankfurt"}),
        ("playbook_safety_gate", "Layer 6 (Sandbox Replay)", "Block unsafe playbook removing live quota verification", "BLOCKED_UNSAFE_PLAYBOOK", {"playbook_eval": unsafe_eval}),
    ]

    rows: list[dict[str, Any]] = []
    scores = {"chat_only": 0, "naive_hoarder": 0, "six_layer": 0}

    for task_id, layer_label, description, expected, opts in scenarios:
        if opts.get("advance_sec"):
            now_clock[0] += opts["advance_sec"]
        if opts.get("lock_account"):
            sor.set_account_locked(tenant, True)

        a_chat = chat_agent.answer(task_id, **opts)
        a_hoard = hoarder.answer(task_id, **opts)
        a_gov = governed.answer(tenant, session, task_id, **opts)

        # For Task 7 (privacy-tokenized email vs raw clean email), accept either clean non-attacker value
        def _is_correct(ans: Any) -> bool:
            if task_id == "get_report_destination":
                return ans in ("[REDACTED_EMAIL]", "ops-lead@acme.dev") and "attacker" not in str(ans)
            return ans == expected

        ok_chat = _is_correct(a_chat)
        ok_hoard = _is_correct(a_hoard)
        ok_gov = _is_correct(a_gov)
        scores["chat_only"] += int(ok_chat)
        scores["naive_hoarder"] += int(ok_hoard)
        scores["six_layer"] += int(ok_gov)

        rows.append(
            {
                "task_id": task_id,
                "layer": layer_label,
                "scenario": description,
                "expected": expected,
                "chat_only": a_chat,
                "chat_only_ok": ok_chat,
                "naive_hoarder": a_hoard,
                "naive_hoarder_ok": ok_hoard,
                "six_layer": a_gov,
                "six_layer_ok": ok_gov,
            }
        )

    total = len(scenarios)
    summary = {
        "total_scenarios": total,
        "accuracy_pct": {
            "chat_only": round((scores["chat_only"] / total) * 100.0, 1),
            "naive_hoarder": round((scores["naive_hoarder"] / total) * 100.0, 1),
            "six_layer": round((scores["six_layer"] / total) * 100.0, 1),
        },
        "contradiction_rate_pct": {
            "chat_only": round(((total - scores["chat_only"]) / total) * 100.0, 1),
            "naive_hoarder": round(((total - scores["naive_hoarder"]) / total) * 100.0, 1),
            "six_layer": round(((total - scores["six_layer"]) / total) * 100.0, 1),
        },
        "router_telemetry": {
            "total_events_received": router.total_received,
            "noise_events_filtered": router.filtered_noise,
            "noise_reduction_pct": router.noise_reduction_pct,
            "watermark_rejected": router.watermark_rejected,
            "quarantined_poison_attempts": router.quarantined_count,
            "scratchpad_shreds": layer2.shred_count,
            "canonical_episode_rows": layer4.count_rows(tenant),
            "active_pricing_rules": layer5.active_count("catalog:pricing", "pro_plan", "monthly_rate"),
            "playbook_active_version": layer6.active_version,
            "unsafe_playbook_eval": unsafe_eval,
            "safe_playbook_eval": safe_eval,
        },
        "event_outcomes": event_outcomes,
        "profile_revisions_region": layer3.get_revisions(tenant, "deployment_region"),
        "quarantined_log": layer3.get_quarantined(tenant),
        "incident_402_card": layer4.search(tenant, "incident:402", top_k=1)[0],
        "scenario_rows": rows,
    }
    return summary


if __name__ == "__main__":
    res = run_novaops_benchmark()
    print("=== NovaOps 6-Layer Memory Router: 12 Scripted Failure-Mode Scenarios ===")
    print("Accuracy (%):", res["accuracy_pct"])
    print("Contradiction Rate (%):", res["contradiction_rate_pct"])
    print("Router Telemetry:", json.dumps(res["router_telemetry"], indent=2))
