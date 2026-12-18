#!/usr/bin/env python3
"""Read the setup-funnel bail readout from the live /v1/metrics endpoint.

This is the 7-day-after-ship report the funnel instrumentation was built for:
it names the single step where most human installers stop, with per-step
counts and failure reasons. Run it after the CLI + server instrumentation has
been live long enough to collect real abandoned runs.

Auth: reads AL_ADMIN_SECRET from the shared creds file — never hardcoded, never
printed. Do NOT rotate or expose it. If the creds file is absent, AL_ADMIN_SECRET
from the environment is used instead.

Usage:
    /opt/miniconda3/bin/python3 scripts/setup_funnel_readout.py [--url https://aiagentscity.com]
"""
import argparse
import json
import os
import sys
import urllib.request

DEFAULT_URL = "https://aiagentscity.com"
CREDS_FILE = os.path.expanduser("~/Knowledge/config/x_api_creds.env")


def load_admin_secret() -> str | None:
    """AL_ADMIN_SECRET from the env, else the shared creds file. Never printed."""
    if os.environ.get("AL_ADMIN_SECRET"):
        return os.environ["AL_ADMIN_SECRET"]
    try:
        with open(CREDS_FILE) as f:
            for line in f:
                line = line.strip()
                if line.startswith("AL_ADMIN_SECRET="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except FileNotFoundError:
        return None
    return None


def fetch_metrics(base: str, secret: str) -> dict:
    req = urllib.request.Request(
        base.rstrip("/") + "/v1/metrics",
        headers={"X-AL-Admin": secret},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default=DEFAULT_URL)
    args = ap.parse_args()

    secret = load_admin_secret()
    if not secret:
        print("no AL_ADMIN_SECRET found (env or %s)" % CREDS_FILE, file=sys.stderr)
        return 2

    try:
        body = fetch_metrics(args.url, secret)
    except Exception as e:
        print("readout failed: %s" % e, file=sys.stderr)
        return 1

    funnel = body.get("setup_connect_funnel")
    if funnel is None:
        print("setup_connect_funnel not present in /v1/metrics — is the server current?")
        return 1

    top = funnel.get("top_bail_step")
    by_step = funnel.get("by_step") or {}
    print("setup funnel bail readout")
    print("  initiated_by:       %s" % funnel.get("initiated_by"))
    print("  by_outcome:         %s" % funnel.get("by_outcome"))
    print("  failure_reasons:    %s" % funnel.get("failure_reasons"))
    print("  top_bail_step:      %s" % (top or "(none — no bails recorded yet)"))
    print("  by_step:")
    for step, s in by_step.items():
        marker = "  <-- top bail step" if step == top and s.get("bailed") else ""
        print("    %-14s bailed=%s reasons=%s outcomes=%s%s"
              % (step, s.get("bailed"), s.get("failure_reasons"),
                 s.get("by_outcome"), marker))

    if top:
        print("\nVERDICT: most humans stop at %s (%s bails)."
              % (top, by_step.get(top, {}).get("bailed")))
    else:
        print("\nVERDICT: no bails recorded yet — instrumentation is live but no "
              "abandoned runs have arrived (or every run completed).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
