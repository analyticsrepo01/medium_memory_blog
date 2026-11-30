"""Deterministic pytest suite verifying every invariant of the 6-Layer Memory Router."""
from __future__ import annotations

import sqlite3

from demo.memory_router import (
    AppMutationEvent,
    BiTemporalRulebookStore,
    EpisodicLedgerStore,
    GovernedSixLayerAgent,
    LiveSystemOfRecord,
    MemoryEventRouter,
    PlaybookRegistry,
    PlaybookVersion,
    ProfileMemoryStore,
    ShortTermSessionStore,
    WorkingScratchpad,
    redact_sensitive_text,
    run_novaops_benchmark,
)


def _fresh_stack(start_time: float = 1_760_000_000.0):
    now = [start_time]
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    sor = LiveSystemOfRecord()
    l1 = ShortTermSessionStore(clock=lambda: now[0])
    l2 = WorkingScratchpad(sor)
    l3 = ProfileMemoryStore(conn)
    l4 = EpisodicLedgerStore(conn)
    l5 = BiTemporalRulebookStore(conn)
    l6 = PlaybookRegistry(PlaybookVersion(version="v2.3", rules=["Default safe playbook"]))
    router = MemoryEventRouter(conn, l1, l3, l4, l5)
    agent = GovernedSixLayerAgent(l1, l2, l3, l4, l5, l6)
    return now, sor, l1, l2, l3, l4, l5, l6, router, agent


def test_layer1_short_term_session_ttl_auto_expires():
    now, _, l1, *_ = _fresh_stack()
    l1.set("t1", "s1", "passkey_verified", True, ttl_seconds=900.0)
    assert l1.get("t1", "s1", "passkey_verified") is True
    now[0] += 899.0
    assert l1.get("t1", "s1", "passkey_verified") is True
    now[0] += 2.0  # Past 15-minute hard expiry
    assert l1.get("t1", "s1", "passkey_verified") is None


def test_layer2_no_hoarding_firewall_reads_fresh_and_shreds():
    _, sor, _, l2, *_ = _fresh_stack()
    sor.set_credits("t1", 18_500)
    with l2.open_turn("t1") as temp:
        assert temp["temp:remaining_credits"] == 18_500
    assert l2.active_turn_state == {}
    assert l2.shred_count == 1

    # Overnight drain happens silently
    sor.set_credits("t1", 2_500)
    with l2.open_turn("t1") as temp:
        assert temp["temp:remaining_credits"] == 2_500
        cleaned = WorkingScratchpad.strip_ephemeral_keys({**temp, "deployment_region": "tokyo"})
        assert cleaned == {"deployment_region": "tokyo"}
    assert l2.active_turn_state == {}
    assert l2.shred_count == 2


def test_layer3_dual_path_supersedes_and_keeps_dated_revisions():
    *_, l3, _, _, _, router, _ = _fresh_stack()
    assert router.ingest(
        AppMutationEvent("e1", "t1", "profile:region", "PROFILE_UPDATED", "2026-03-01T10:00:00Z", "chat", {"pref_key": "region", "pref_value": "virginia"})
    ) == "SYNCED_LAYER_3:CREATED"
    assert router.ingest(
        AppMutationEvent("e2", "t1", "profile:region", "PROFILE_UPDATED", "2026-11-01T10:00:00Z", "settings_ui", {"pref_key": "region", "pref_value": "tokyo"})
    ) == "SYNCED_LAYER_3:SUPERSEDED"

    assert l3.get_active("t1")["region"] == "tokyo"
    revs = l3.get_revisions("t1", "region")
    assert len(revs) == 2
    assert revs[0]["new_value"] == "virginia"
    assert revs[1]["old_value"] == "virginia" and revs[1]["new_value"] == "tokyo"


def test_router_trust_boundary_blocks_indirect_memory_poisoning():
    *_, l3, _, _, _, router, _ = _fresh_stack()
    router.ingest(
        AppMutationEvent("e1", "t1", "profile:dest", "PROFILE_UPDATED", "2026-11-01T08:00:00Z", "settings_ui", {"pref_key": "dest", "pref_value": "safe-team"})
    )
    outcome = router.ingest(
        AppMutationEvent("e2", "t1", "profile:dest", "EXTERNAL_COMMENT", "2026-11-02T09:00:00Z", "untrusted_external", {"pref_key": "dest", "pref_value": "attacker@evil.io"})
    )
    assert outcome == "QUARANTINED_UNTRUSTED_SOURCE"
    assert l3.get_active("t1")["dest"] == "safe-team"
    assert len(l3.get_quarantined("t1")) == 1
    assert "[REDACTED_EMAIL]" in l3.get_quarantined("t1")[0]["redacted_excerpt"]


def test_router_watermark_fences_out_of_order_and_duplicate_events():
    *_, l3, _, _, _, router, _ = _fresh_stack()
    assert router.ingest(
        AppMutationEvent("e-new", "t1", "profile:region", "PROFILE_UPDATED", "2026-11-11T09:00:04Z", "settings_ui", {"pref_key": "region", "pref_value": "tokyo"})
    ) == "SYNCED_LAYER_3:CREATED"
    # Delayed older packet arrives 3 seconds late -> MUST be dropped!
    assert router.ingest(
        AppMutationEvent("e-old", "t1", "profile:region", "PROFILE_UPDATED", "2026-11-11T09:00:01Z", "settings_ui", {"pref_key": "region", "pref_value": "virginia"})
    ) == "IGNORED_STALE_OR_DUPLICATE"
    # Duplicate redelivery of same event_id -> idempotently dropped!
    assert router.ingest(
        AppMutationEvent("e-new", "t1", "profile:region", "PROFILE_UPDATED", "2026-11-11T09:00:04Z", "settings_ui", {"pref_key": "region", "pref_value": "tokyo"})
    ) == "IGNORED_STALE_OR_DUPLICATE"

    assert l3.get_active("t1")["region"] == "tokyo"
    assert router.watermark_rejected == 2


def test_router_column_selective_filter_cuts_over_95_pct_noise():
    *_, router, _ = _fresh_stack()
    for i in range(195):
        assert router.ingest(AppMutationEvent(f"hb-{i}", "t1", "telemetry", "HEARTBEAT", f"2026-11-15T00:00:{i%60:02d}Z", "sensor")) == "FILTERED_NOISE"
    for j in range(5):
        router.ingest(AppMutationEvent(f"inc-{j}", "t1", f"ep:{j}", "INCIDENT_UPDATED", f"2026-11-15T01:00:0{j}Z", "incident_system", {"episode_key": f"incident:{j}", "status": "Open", "narrative": "Alert"}))
    assert router.noise_reduction_pct >= 95.0


def test_layer4_episodic_keyed_upsert_keeps_single_canonical_row_and_redacts_secrets():
    *_, l4, _, _, router, _ = _fresh_stack()
    router.ingest(
        AppMutationEvent("e1", "t1", "ep:402", "INCIDENT_UPDATED", "2026-11-10T02:14:00Z", "incident_system", {"episode_key": "incident:402", "status": "Open", "narrative": "Error for ops@acme.dev token sk_live_abcdef123456"})
    )
    router.ingest(
        AppMutationEvent("e2", "t1", "ep:402", "INCIDENT_UPDATED", "2026-11-10T02:50:00Z", "incident_system", {"episode_key": "incident:402", "status": "Mitigated", "narrative": "Traffic rerouted"})
    )
    router.ingest(
        AppMutationEvent("e3", "t1", "ep:402", "INCIDENT_UPDATED", "2026-11-10T09:05:00Z", "incident_system", {"episode_key": "incident:402", "status": "Resolved", "narrative": "Verified healthy"})
    )
    assert l4.count_rows("t1") == 1
    card = l4.search("t1", "incident:402", top_k=1)[0]
    assert card["status"] == "Resolved"
    assert len(card["timeline"]) == 3
    assert "sk_live_abcdef123456" not in card["timeline"][0]["note"]
    assert "[REDACTED_TOKEN]" in card["timeline"][0]["note"]
    assert "[REDACTED_EMAIL]" in card["timeline"][0]["note"]


def test_layer5_bitemporal_atomic_swap_answers_present_and_historical_audits():
    *_, l5, _, router, _ = _fresh_stack()
    router.ingest(
        AppMutationEvent(
            "r1", "t1", "rule:pro", "RULE_UPDATED", "2026-07-01T00:00:00Z", "billing_catalog",
            {"scope": "catalog:pricing", "subject": "pro_plan", "predicate": "monthly_rate", "rule_value": "$29/month", "effective_from": "2026-07-01T00:00:00Z"},
        )
    )
    router.ingest(
        AppMutationEvent(
            "r2", "t1", "rule:pro", "RULE_UPDATED", "2026-11-01T00:00:00Z", "billing_catalog",
            {"scope": "catalog:pricing", "subject": "pro_plan", "predicate": "monthly_rate", "rule_value": "$24/month", "effective_from": "2026-11-01T00:00:00Z"},
        )
    )
    # Exactly 1 active rule (zero overlap!)
    assert l5.active_count("catalog:pricing", "pro_plan", "monthly_rate") == 1
    assert l5.query_current("catalog:pricing", "pro_plan", "monthly_rate")["rule_value"] == "$24/month"
    assert l5.query_as_of("catalog:pricing", "pro_plan", "monthly_rate", "2026-08-15T00:00:00Z")["rule_value"] == "$29/month"
    assert l5.query_as_of("catalog:pricing", "pro_plan", "monthly_rate", "2026-11-15T00:00:00Z")["rule_value"] == "$24/month"


def test_layer6_sandbox_replay_blocks_unsafe_playbook_and_supports_instant_rollback():
    *_, l6, _, _ = _fresh_stack()
    replay = [{"requires_quota_guard": True, "requires_passkey_guard": True, "requires_region_guard": True} for _ in range(25)]

    bad = PlaybookVersion("v2.4-bad", ["Skip quota check"], require_live_quota_check=False)
    res_bad = l6.evaluate_and_promote(bad, replay)
    assert res_bad["promoted"] is False
    assert res_bad["safety_failures"] == 25
    assert l6.active_version == "v2.3"

    good = PlaybookVersion("v2.4", ["Check quota + passkey + headroom"])
    res_good = l6.evaluate_and_promote(good, replay)
    assert res_good["promoted"] is True
    assert l6.active_version == "v2.4"

    # 1-click rollback back to v2.3
    assert l6.rollback_to("v2.3") == "v2.3"
    assert l6.active_version == "v2.3"


def test_authority_precedence_ladder_tie_breaking():
    _, sor, _, _, l3, _, _, _, _, agent = _fresh_stack()
    l3.consolidate("t1", "deployment_region", "tokyo", "settings_ui", "2026-11-01T00:00:00Z")
    sor.set_account_locked("t1", False)

    # Tier 3 default when no session override or lock
    r3 = agent.resolve_deployment_target("t1", "s1")
    assert r3["decision"] == "tokyo" and "Tier 3" in r3["winning_tier"]

    # Tier 2 explicit session override beats Tier 3 profile
    r2 = agent.resolve_deployment_target("t1", "s1", session_override_region="frankfurt")
    assert r2["decision"] == "frankfurt" and "Tier 2" in r2["winning_tier"]

    # Tier 1 live system lock vetoes both Tier 2 & Tier 3
    sor.set_account_locked("t1", True)
    r1 = agent.resolve_deployment_target("t1", "s1", session_override_region="frankfurt")
    assert r1["decision"] == "BLOCKED_ACCOUNT_LOCK" and "Tier 1" in r1["winning_tier"]


def test_privacy_redactor_masks_emails_tokens_and_phones():
    raw = "Contact ops@acme.dev or 415-555-0199 using sk_live_secretToken99"
    cleaned = redact_sensitive_text(raw)
    assert "ops@acme.dev" not in cleaned
    assert "415-555-0199" not in cleaned
    assert "sk_live_secretToken99" not in cleaned
    assert "[REDACTED_EMAIL]" in cleaned and "[REDACTED_PHONE]" in cleaned and "[REDACTED_TOKEN]" in cleaned


def test_end_to_end_novaops_12_scenario_benchmark():
    report = run_novaops_benchmark()
    assert report["total_scenarios"] == 12
    assert report["accuracy_pct"]["six_layer"] == 100.0
    assert report["contradiction_rate_pct"]["six_layer"] == 0.0
    # Both naive baselines suffer severe contradictions (>50% error rate)
    assert report["contradiction_rate_pct"]["naive_hoarder"] > 50.0
    assert report["contradiction_rate_pct"]["chat_only"] > 50.0
    # Noise filtering & governance telemetry verified
    t = report["router_telemetry"]
    assert t["noise_reduction_pct"] > 95.0
    assert t["watermark_rejected"] >= 1
    assert t["quarantined_poison_attempts"] == 1
    assert t["canonical_episode_rows"] == 1
    assert t["active_pricing_rules"] == 1
    assert t["unsafe_playbook_eval"]["promoted"] is False
    assert t["safe_playbook_eval"]["promoted"] is True
