#!/usr/bin/env python3
"""Immediate (<60s) idempotent push-on-settlement notifier for AgentLedger.

Replaces the hourly :25 polling loop (`watch-first-payment.sh`) that caused
the 66m 11s alert delay proven in APP-02.

Design guarantees:
  - Decoupled from on-chain scanner history (event-log-first).
  - Strictly deduplicated per `tx_hash` in DATA_DIR/settlement_alerts_outbox.jsonl.
  - Dispatches asynchronously in a daemon thread so HTTP 200 settlement
    responses are never delayed or broken by webhook failures.
  - Fast bounded retries (3 attempts, 0.5s / 2.0s backoff, 10s HTTP timeout):
    normal delivery <2s, worst-case retry <35s (strictly <60s SLA).
  - Uses ZoneInfo("America/New_York") for ET timestamps (no hardcoded EDT).
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import ledger_engine

NY_TZ = ZoneInfo("America/New_York")
_LOCK = threading.Lock()

RESOURCE_LABELS = {
    "aw_probe": "Agent Watch probe",
    "aw_census": "Agent Watch census",
    "trustscan_npm": "TrustScan npm",
    "workspace_mint": "AgentLedger pass",
    "jyotish_certify": "JyotisaLean certify",
    "jyotish_ask": "JyotisaLean ask",
}


def _outbox_path() -> Path:
    return ledger_engine.DATA_DIR / "settlement_alerts_outbox.jsonl"


def _webhook_url() -> str:
    return (
        os.environ.get("AL_PAYMENT_ALERT_WEBHOOK_URL")
        or os.environ.get("DISCORD_PAYMENT_WEBHOOK_URL")
        or ""
    ).strip()


def _format_usdc(amount_cents: int | None) -> str:
    if amount_cents is None:
        return "0.00"
    return f"{(Decimal(int(amount_cents)) / Decimal(100)):.2f}"


def _format_et(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(NY_TZ).strftime(
        "%Y-%m-%d %H:%M:%S %Z"
    )


def _load_seen_tx_hashes(path: Path) -> set[str]:
    seen: set[str] = set()
    if not path.exists():
        return seen
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            if rec.get("tx_hash") and rec.get("status") in ("enqueued", "sent"):
                seen.add(str(rec["tx_hash"]).lower())
        except Exception:
            continue
    return seen


def _append_outbox(path: Path, rec: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, sort_keys=True) + "\n")


def _default_post_webhook(url: str, message: str, timeout: float = 10.0) -> bool:
    payload = json.dumps({"content": message}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": "AgentLedger-SettlementNotifier/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return 200 <= resp.status < 300


def _deliver_record(
    rec: dict[str, Any],
    *,
    webhook_url: str,
    post_fn: Callable[[str, str], bool],
    outbox_path: Path,
    retry_delays: tuple[float, ...] = (0.5, 2.0),
) -> dict[str, Any]:
    first_sent_at: float | None = None
    last_err: str | None = None
    attempts = 0
    max_attempts = len(retry_delays) + 1

    for idx in range(max_attempts):
        attempts += 1
        if first_sent_at is None:
            first_sent_at = time.time()
        try:
            ok = bool(post_fn(webhook_url, rec["message"]))
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)[:200]
            ok = False
        if ok:
            acked_at = time.time()
            done = {
                **rec,
                "status": "sent",
                "attempts": attempts,
                "first_sent_at": first_sent_at,
                "provider_acked_at": acked_at,
                "latency_s": round(acked_at - rec["settled_at"], 3),
            }
            with _LOCK:
                _append_outbox(outbox_path, done)
            return done
        if idx < len(retry_delays):
            time.sleep(retry_delays[idx])

    failed = {
        **rec,
        "status": "failed",
        "attempts": attempts,
        "first_sent_at": first_sent_at,
        "last_error": last_err or "webhook returned non-2xx",
    }
    with _LOCK:
        _append_outbox(outbox_path, failed)
    logging.warning("settlement alert failed for tx %s: %s", rec["tx_hash"], failed["last_error"])
    return failed


def notify_settlement(
    *,
    tx_hash: str,
    resource: str,
    amount_cents: int | None,
    wallet_short: str = "",
    settled_at: float | None = None,
    async_send: bool = True,
    post_fn: Callable[[str, str], bool] | None = None,
    retry_delays: tuple[float, ...] = (0.5, 2.0),
) -> dict[str, Any]:
    """Idempotently enqueue and immediately push a settlement alert (<60s SLA).

    Never raises: payment fulfillment must never fail because of alerting.
    """
    try:
        tx_norm = str(tx_hash or "").strip().lower()
        if not tx_norm:
            return {"status": "skipped", "reason": "missing_tx_hash"}

        now = time.time()
        settled_ts = now if settled_at is None else float(settled_at)
        outbox_path = _outbox_path()

        label = RESOURCE_LABELS.get(resource or "workspace_mint", resource or "workspace_mint")
        usdc = _format_usdc(amount_cents)
        et_str = _format_et(settled_ts)
        # Never expose full raw wallet addresses in alert prose
        payer_tag = f" · payer {wallet_short[:10]}…" if wallet_short and wallet_short != "x402" else ""
        message = (
            f"x402 settled: ${usdc} USDC · {label}{payer_tag} · "
            f"{et_str} · tx {tx_norm[:12]}…"
        )

        with _LOCK:
            seen = _load_seen_tx_hashes(outbox_path)
            if tx_norm in seen:
                return {"status": "duplicate", "tx_hash": tx_norm}
            rec = {
                "tx_hash": tx_norm,
                "resource": resource or "workspace_mint",
                "amount_cents": amount_cents,
                "settled_at": settled_ts,
                "ingested_at": now,
                "enqueued_at": now,
                "message": message,
                "status": "enqueued",
            }
            _append_outbox(outbox_path, rec)

        url = _webhook_url()
        sender = post_fn or _default_post_webhook
        if not url and post_fn is None:
            return {**rec, "status": "enqueued_no_webhook"}

        if async_send:
            t = threading.Thread(
                target=_deliver_record,
                kwargs={
                    "rec": rec,
                    "webhook_url": url,
                    "post_fn": sender,
                    "outbox_path": outbox_path,
                    "retry_delays": retry_delays,
                },
                daemon=True,
            )
            t.start()
            return {**rec, "status": "dispatched_async"}

        return _deliver_record(
            rec,
            webhook_url=url,
            post_fn=sender,
            outbox_path=outbox_path,
            retry_delays=retry_delays,
        )
    except Exception as exc:  # noqa: BLE001
        logging.warning("notify_settlement error (suppressed): %s", exc)
        return {"status": "error_suppressed", "error": str(exc)[:120]}
