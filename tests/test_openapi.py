import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/export_openapi.py"
SNAPSHOT = ROOT / "docs/api/openapi.json"


def export(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=ROOT,
        # A developer's database and runtime settings must not affect the schema.
        env={**os.environ, "DATABASE_URL": "invalid", "METRICS_ENABLED": "invalid"},
        capture_output=True,
        text=True,
    )


def test_committed_openapi_is_current():
    result = export("--check")
    assert result.returncode == 0, result.stderr
    schema = json.loads(SNAPSHOT.read_bytes())
    assert schema["openapi"].startswith("3.")
    expected = {
        "/health": {"get"},
        "/ready": {"get"},
        "/metrics": {"get"},
        "/v1/events": {"get", "post"},
        "/v1/events/{event_id}": {"get"},
        "/v1/events/{event_id}/attempts": {"get"},
        "/v1/events/{event_id}/replay": {"post"},
        "/v1/attempts": {"get"},
        "/v1/analytics/summary": {"get"},
        "/v1/system/info": {"get"},
        "/v1/schemas": {"get", "post"},
        "/v1/schemas/{schema_id}": {"get"},
        "/v1/schemas/{schema_id}/versions/{version}": {"get"},
        "/v1/schemas/{schema_id}/versions/{version}/activate": {"post"},
    }
    for path, methods in expected.items():
        assert methods <= schema["paths"][path].keys()


def test_openapi_check_never_updates_snapshot(tmp_path):
    snapshot = tmp_path / "openapi.json"
    missing = export("--check", "--output", snapshot)
    assert missing.returncode == 1
    assert not snapshot.exists()

    generated = export("--output", snapshot)
    assert generated.returncode == 0, generated.stderr
    assert snapshot.read_bytes() == SNAPSHOT.read_bytes()
    assert snapshot.read_bytes().endswith(b"\n")

    # Even a byte-only difference must fail the check.
    stale = snapshot.read_bytes().rstrip(b"\n")
    snapshot.write_bytes(stale)
    result = export("--check", "--output", snapshot)
    assert result.returncode == 1
    assert "python scripts/export_openapi.py" in result.stderr
    assert snapshot.read_bytes() == stale
