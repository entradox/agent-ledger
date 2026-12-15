"""Tests for immediate (<60s) idempotent push-on-settlement notifications."""
import json
import time
from pathlib import Path

import ledger_engine
import settlement_notifier as sn


def test_immediate_push_under_60s_and_deduplicates_tx_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger_engine, "DATA_DIR", tmp_path)
    sent = []

    def fake_post(url: str, msg: str) -> bool:
        sent.append((url, msg))
        return True

    monkeypatch.setenv("AL_PAYMENT_ALERT_WEBHOOK_URL", "https://example.invalid/webhook")
    t0 = time.time()
    r1 = sn.notify_settlement(
        tx_hash="0xabc123def456",
        resource="aw_probe",
        amount_cents=10,
        wallet_short="0xa1d1c0cf7174",
        settled_at=t0,
        async_send=False,
        post_fn=fake_post,
        retry_delays=(0.01, 0.01),
    )
    assert r1["status"] == "sent"
    assert r1["latency_s"] < 60.0
    assert len(sent) == 1
    assert "$0.10 USDC" in sent[0][1]
    assert "Agent Watch probe" in sent[0][1]
    assert "0xa1d1c0cf" in sent[0][1]

    # Exact duplicate tx_hash must not send a second alert
    r2 = sn.notify_settlement(
        tx_hash="0xABC123DEF456",
        resource="aw_probe",
        amount_cents=10,
        wallet_short="0xa1d1c0cf7174",
        settled_at=t0,
        async_send=False,
        post_fn=fake_post,
        retry_delays=(0.01, 0.01),
    )
    assert r2["status"] == "duplicate"
    assert len(sent) == 1


def test_retries_transient_failure_and_succeeds(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger_engine, "DATA_DIR", tmp_path)
    monkeypatch.setenv("AL_PAYMENT_ALERT_WEBHOOK_URL", "https://example.invalid/webhook")
    attempts = {"n": 0}

    def flaky_post(url: str, msg: str) -> bool:
        attempts["n"] += 1
        if attempts["n"] < 2:
            raise RuntimeError("transient 502")
        return True

    r = sn.notify_settlement(
        tx_hash="0xretry999",
        resource="trustscan_npm",
        amount_cents=10,
        wallet_short="0x111122223333",
        async_send=False,
        post_fn=flaky_post,
        retry_delays=(0.01, 0.01),
    )
    assert r["status"] == "sent"
    assert r["attempts"] == 2
    assert r["latency_s"] < 60.0


def test_permanent_webhook_failure_never_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger_engine, "DATA_DIR", tmp_path)
    monkeypatch.setenv("AL_PAYMENT_ALERT_WEBHOOK_URL", "https://example.invalid/webhook")

    def broken_post(url: str, msg: str) -> bool:
        raise RuntimeError("connection refused")

    r = sn.notify_settlement(
        tx_hash="0xfail000",
        resource="workspace_mint",
        amount_cents=10,
        wallet_short="0x999988887777",
        async_send=False,
        post_fn=broken_post,
        retry_delays=(0.01, 0.01),
    )
    assert r["status"] == "failed"
    assert r["attempts"] == 3
    outbox = tmp_path / "settlement_alerts_outbox.jsonl"
    assert outbox.exists()
    rows = [json.loads(l) for l in outbox.read_text().splitlines() if l.strip()]
    assert rows[-1]["status"] == "failed"
