#!/usr/bin/env python3
"""End-to-end deployment smoke test using stdlib + httpx only."""

import argparse
import os
import sys
import time

import httpx

TERMINAL_STATUSES = {"completed", "needs_review", "failed", "cancelled"}


def run_smoke_test(base_url: str, api_key: str, timeout_seconds: float = 300.0) -> int:
    base = base_url.rstrip("/")
    headers = {"X-API-Key": api_key}

    with httpx.Client(timeout=15.0) as client:
        # 1. GET /health -> {"status": "ok"}
        r_health = client.get(f"{base}/health")
        if r_health.status_code != 200 or r_health.json() != {"status": "ok"}:
            print(f"FAIL /health: status={r_health.status_code} body={r_health.text}", file=sys.stderr)
            return 1

        # 2. GET /ready -> 200
        r_ready = client.get(f"{base}/ready")
        if r_ready.status_code != 200:
            print(f"FAIL /ready: status={r_ready.status_code} body={r_ready.text}", file=sys.stderr)
            return 1

        # 3. GET /metrics without token -> 401 or 403
        r_metrics = client.get(f"{base}/metrics")
        if r_metrics.status_code not in (401, 403):
            print(f"FAIL /metrics unauthenticated: expected 401/403, got {r_metrics.status_code}", file=sys.stderr)
            return 1

        # 4. POST /v1/research -> 202 + run_id, then poll until terminal status or 5m timeout
        r_post = client.post(
            f"{base}/v1/research",
            json={"question": "What are the key trade-offs of Raft consensus?"},
            headers=headers,
        )
        if r_post.status_code != 202:
            print(f"FAIL POST /v1/research: status={r_post.status_code} body={r_post.text}", file=sys.stderr)
            return 1
        run_id = r_post.json().get("run_id")
        if not run_id:
            print(f"FAIL POST /v1/research: missing run_id in {r_post.text}", file=sys.stderr)
            return 1

        deadline = time.monotonic() + timeout_seconds
        final_data = None
        while time.monotonic() < deadline:
            r_status = client.get(f"{base}/v1/research/{run_id}", headers=headers)
            if r_status.status_code != 200:
                print(f"FAIL GET /v1/research/{run_id}: status={r_status.status_code}", file=sys.stderr)
                return 1
            data = r_status.json()
            st = str(data.get("status", "")).lower()
            if st in TERMINAL_STATUSES:
                final_data = data
                break
            time.sleep(2.0)

        if final_data is None:
            print(f"FAIL: run {run_id} did not reach terminal status within {timeout_seconds}s", file=sys.stderr)
            return 1

        if final_data.get("status") in ("failed", "cancelled"):
            print(f"FAIL: run {run_id} ended with status={final_data.get('status')} error={final_data.get('error')}", file=sys.stderr)
            return 1

        # 5. Verify report is non-empty and has citations
        report = final_data.get("report")
        if not report or not report.get("summary") or not report.get("citations"):
            print(f"FAIL: run {run_id} report is empty or missing citations", file=sys.stderr)
            return 1

    print(f"PASS: smoke test succeeded for run_id={run_id} (citations={len(report['citations'])})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run deployment smoke test against research-agent API.")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("SMOKE_BASE_URL") or os.environ.get("BASE_URL", ""),
        help="API base URL",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("SMOKE_API_KEY") or os.environ.get("API_KEY", ""),
        help="User API key",
    )
    parser.add_argument("--timeout", type=float, default=300.0, help="Polling timeout in seconds")
    args = parser.parse_args()

    if not args.base_url or not args.api_key:
        print("Error: BASE_URL and API_KEY are required (via --base-url/--api-key or env vars).", file=sys.stderr)
        return 1

    return run_smoke_test(args.base_url, args.api_key, timeout_seconds=args.timeout)


if __name__ == "__main__":
    sys.exit(main())
