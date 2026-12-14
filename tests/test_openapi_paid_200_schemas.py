"""Regression test for APP-03: every x402 paid operation must publish a
non-empty OpenAPI 200 application/json schema (never empty {})."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import api_server
import x402_verify


def test_all_paid_operations_publish_non_empty_200_schema():
    api_server.app.openapi_schema = None
    spec = api_server.app.openapi()
    paths = spec["paths"]

    expected_ops = [("post", "/v1/billing/x402")]
    for rk in x402_verify.RESOURCE_ROUTES:
        method, path = rk.split(" ", 1)
        expected_ops.append((method.lower(), path))

    assert len(expected_ops) >= 4
    for method, path in expected_ops:
        op = paths.get(path, {}).get(method)
        assert op is not None, f"Missing OpenAPI op {method.upper()} {path}"
        resp_200 = (op.get("responses") or {}).get("200") or {}
        schema = (
            (resp_200.get("content") or {})
            .get("application/json", {})
            .get("schema", {})
        )
        assert schema.get("type") == "object", f"Non-object 200 schema on {path}: {schema}"
        assert schema.get("properties"), f"Empty 200 properties on {path}: {schema}"
        assert "402" in (op.get("responses") or {}), f"Missing 402 response on {path}"
