"""S3 → Azure Function shipper for Bedrock Agent trace files.

Triggered by S3 ObjectCreated:* events. For each record:
  1. Parse the key to extract `agent_id` / `version` / date partitions.
  2. Look up the A365 GUID for that agent_id from AGENT_ID_MAP_JSON.
  3. GetObject from S3 (stream into memory).
  4. POST the bytes to Azure Function /api/transform with query-string
     params (?code=...&tenantId=...&a365AgentId=...&agentName=...).

The Azure Function does the actual JSONL → OTLP transform and forwards
to Agent 365.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import urllib.parse
from typing import Any

import boto3
import urllib3

log = logging.getLogger()
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

_s3 = boto3.client("s3")
_http = urllib3.PoolManager(timeout=urllib3.Timeout(connect=10, read=int(os.environ.get("HTTP_TIMEOUT_SECONDS", "60"))))


def _load_agent_map() -> dict[str, str]:
    raw = os.environ.get("AGENT_ID_MAP_JSON", "{}")
    try:
        m = json.loads(raw)
    except json.JSONDecodeError as ex:
        raise RuntimeError(f"AGENT_ID_MAP_JSON is not valid JSON: {ex}") from ex
    if not isinstance(m, dict):
        raise RuntimeError("AGENT_ID_MAP_JSON must be a JSON object {agent_id: a365GuidString}")
    return {str(k): str(v) for k, v in m.items()}


def parse_key(key: str) -> dict[str, str]:
    """Extract Hive-style partition values from an S3 key.

    Example input:
        agent_id=support-bot/version=v2_retail/year=2026/month=06/day=07/trace_session_abc.json

    Returns dict like:
        {"agent_id": "support-bot", "version": "v2_retail",
         "year": "2026", "month": "06", "day": "07"}
    """
    parts: dict[str, str] = {}
    for segment in key.split("/"):
        if "=" in segment:
            k, _, v = segment.partition("=")
            if k and v:
                parts[k] = urllib.parse.unquote_plus(v)
    return parts


def _content_type_for(key: str) -> str:
    k = key.lower()
    if k.endswith(".jsonl") or k.endswith(".ndjson"):
        return "application/x-ndjson"
    return "application/json"


def _build_post_url(base_url: str, func_key: str, qs_params: dict[str, str]) -> str:
    qs = {"code": func_key, **{k: v for k, v in qs_params.items() if v}}
    return f"{base_url.rstrip('/')}/transform?{urllib.parse.urlencode(qs)}"


def _process_record(bucket: str, key: str, env: dict[str, str], agent_map: dict[str, str]) -> dict[str, Any]:
    parts = parse_key(key)
    agent_id = parts.get("agent_id")

    a365_agent_id = agent_map.get(agent_id or "") or env.get("DEFAULT_A365_AGENT_ID")
    if not a365_agent_id:
        log.warning("skip s3://%s/%s — no a365AgentId mapping for agent_id=%r", bucket, key, agent_id)
        return {"bucket": bucket, "key": key, "status": "skipped", "reason": "no-mapping"}

    obj = _s3.get_object(Bucket=bucket, Key=key)
    body = obj["Body"].read()

    qs_params = {
        "tenantId": env["A365_TENANT_ID"],
        "a365AgentId": a365_agent_id,
        "agentName": agent_id or "",
    }
    if parts.get("version"):
        qs_params["blueprintId"] = parts["version"]

    url = _build_post_url(env["AZ_FUNCTION_BASE_URL"], env["AZ_FUNCTION_KEY"], qs_params)
    headers = {"Content-Type": _content_type_for(key)}

    log.info("POST s3://%s/%s (%d bytes) → %s", bucket, key, len(body), url.split("?", 1)[0])
    resp = _http.request("POST", url, body=body, headers=headers)

    out = {
        "bucket": bucket, "key": key,
        "status_code": resp.status,
        "agent_id": agent_id, "a365AgentId": a365_agent_id,
        "bytes": len(body),
    }
    if resp.status >= 300:
        snippet = (resp.data or b"")[:500].decode("utf-8", errors="replace")
        log.error("transform failed: %s body=%s", resp.status, snippet)
        out["error_body"] = snippet
        raise RuntimeError(f"Azure Function returned {resp.status} for s3://{bucket}/{key}")
    return out


def _required_env() -> dict[str, str]:
    needed = ("AZ_FUNCTION_BASE_URL", "AZ_FUNCTION_KEY", "A365_TENANT_ID")
    missing = [n for n in needed if not os.environ.get(n)]
    if missing:
        raise RuntimeError(f"missing required env vars: {', '.join(missing)}")
    env = {n: os.environ[n] for n in needed}
    if os.environ.get("DEFAULT_A365_AGENT_ID"):
        env["DEFAULT_A365_AGENT_ID"] = os.environ["DEFAULT_A365_AGENT_ID"]
    return env


def lambda_handler(event: dict, _context: object | None = None) -> dict:
    env = _required_env()
    agent_map = _load_agent_map()

    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for record in event.get("Records", []):
        s3 = record.get("s3") or {}
        bucket = (s3.get("bucket") or {}).get("name")
        key = urllib.parse.unquote_plus((s3.get("object") or {}).get("key", ""))
        if not bucket or not key:
            continue
        try:
            results.append(_process_record(bucket, key, env, agent_map))
        except Exception as ex:  # noqa: BLE001 — boundary handler; re-raise after collect
            errors.append({"bucket": bucket, "key": key, "error": str(ex)})

    summary = {"processed": len(results), "failed": len(errors), "results": results, "errors": errors}
    log.info("done: %s", json.dumps({"processed": summary["processed"], "failed": summary["failed"]}))

    if errors:
        # Surface failure so Lambda retries / DLQs the invocation.
        raise RuntimeError(f"{len(errors)} record(s) failed; see logs")
    return summary


if __name__ == "__main__":
    # Local smoke: python -m src.lambda_function samples/s3-put-event.json
    path = sys.argv[1] if len(sys.argv) > 1 else "samples/s3-put-event.json"
    with open(path, encoding="utf-8") as f:
        evt = json.load(f)
    print(json.dumps(lambda_handler(evt), indent=2))
