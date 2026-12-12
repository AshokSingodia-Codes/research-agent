from pathlib import Path
from unittest.mock import patch

import pytest

from app.admin import _run_command, build_parser
from app.db.auth_repo import authenticate_api_key
from app.db.session import normalize_async_database_url


@pytest.mark.asyncio
@pytest.mark.unit
async def test_admin_cli_create_issue_and_revoke_key(capsys):
    parser = build_parser()

    # 1. create-user --issue-key
    args_create = parser.parse_args(["create-user", "--email", "alice@example.com", "--issue-key"])
    rc1 = await _run_command(args_create)
    assert rc1 == 0
    out1 = capsys.readouterr().out.strip().splitlines()
    raw_key_1 = out1[-1].strip()
    assert raw_key_1.startswith("ra_")

    # Authenticates via hashed DB lookup
    user = await authenticate_api_key(raw_key_1)
    assert user is not None
    assert user.email == "alice@example.com"

    # 2. issue-key for existing user
    args_issue = parser.parse_args(["issue-key", "--email", "alice@example.com"])
    rc2 = await _run_command(args_issue)
    assert rc2 == 0
    out2 = capsys.readouterr().out
    raw_key_2 = out2.strip().splitlines()[-1].strip()
    assert raw_key_2 != raw_key_1
    assert await authenticate_api_key(raw_key_2) is not None

    # Extract key_id from output "(key_id=key_...)"
    import re

    m = re.search(r"key_id=(key_[a-f0-9]+)", out2)
    assert m is not None
    key_id_2 = m.group(1)

    # 3. revoke-key
    args_revoke = parser.parse_args(["revoke-key", "--key-id", key_id_2])
    rc3 = await _run_command(args_revoke)
    assert rc3 == 0
    assert await authenticate_api_key(raw_key_2) is None
    # Key 1 still active
    assert await authenticate_api_key(raw_key_1) is not None


@pytest.mark.unit
def test_postgres_url_normalization():
    assert normalize_async_database_url("postgres://u:p@host:5432/db") == "postgresql+asyncpg://u:p@host:5432/db"
    assert normalize_async_database_url("postgresql://u:p@host:5432/db") == "postgresql+asyncpg://u:p@host:5432/db"


@pytest.mark.unit
def test_render_yaml_and_deploy_workflow_structure():
    render_txt = Path("render.yaml").read_text(encoding="utf-8")
    assert "databases:" in render_txt
    assert "envVarGroups:" in render_txt
    assert "preDeployCommand: alembic upgrade head" in render_txt
    assert "healthCheckPath: /health" in render_txt
    assert render_txt.count("fromDatabase:") == 2
    assert render_txt.count("fromGroup: research-agent-secrets") == 2

    deploy_txt = Path(".github/workflows/deploy.yml").read_text(encoding="utf-8")
    assert "workflow_run:" in deploy_txt
    assert "pull_request" not in deploy_txt
    assert "test-key-12345" not in deploy_txt
    assert "scripts/smoke_test.py" in deploy_txt


@pytest.mark.asyncio
@pytest.mark.unit
async def test_delete_run_and_ttl_cover_checkpoints_and_events_and_purge_cli(capsys):
    from datetime import UTC, datetime, timedelta

    from app.db.models import Run
    from app.db.run_repo import upsert_run
    from app.db.session import get_db_session
    from app.models.enums import RunStatus
    from app.persistence.redis_store import redis_store

    run_id = "run_full_cleanup_test"
    client = redis_store.get_client()
    redis_store.save_run_state(run_id, {"owner_id": "test_user", "status": RunStatus.COMPLETED})
    client.rpush(f"research:events:{run_id}", '{"id":1}')
    client.set(f"research:events_seq:{run_id}", "1")
    client.set(f"checkpoint:meta:{run_id}:cp1", "blob")

    redis_store.set_finished_ttl(run_id, ttl_seconds=120)
    assert client.ttl(f"research:events:{run_id}") > 0
    assert client.ttl(f"checkpoint:meta:{run_id}:cp1") > 0

    assert redis_store.delete_run(run_id) is True
    assert client.get(f"research:events:{run_id}") is None
    assert client.get(f"research:events_seq:{run_id}") is None
    assert client.get(f"checkpoint:meta:{run_id}:cp1") is None

    await upsert_run(run_id="run_old_cli", owner_id="test_user", question="Old", status=RunStatus.COMPLETED)
    async with get_db_session() as s:
        r = await s.get(Run, "run_old_cli")
        r.created_at = datetime.now(UTC) - timedelta(days=45)

    parser = build_parser()
    args = parser.parse_args(["purge-expired", "--days", "30"])
    rc = await _run_command(args)
    assert rc == 0
    assert "Purged 1 expired runs." in capsys.readouterr().out


@pytest.mark.unit
def test_smoke_test_script_passes_with_mocked_http():
    from unittest.mock import MagicMock

    from scripts.smoke_test import run_smoke_test

    r_health = MagicMock(status_code=200)
    r_health.json.return_value = {"status": "ok"}
    r_ready = MagicMock(status_code=200)
    r_metrics = MagicMock(status_code=401)
    r_post = MagicMock(status_code=202)
    r_post.json.return_value = {"run_id": "run_smoke_1"}
    r_status = MagicMock(status_code=200)
    r_status.json.return_value = {
        "status": "completed",
        "report": {"summary": "Raft summary", "citations": {"[1]": {"key": "[1]"}}},
    }

    mock_client = MagicMock()
    mock_client.get.side_effect = [r_health, r_ready, r_metrics, r_status]
    mock_client.post.return_value = r_post

    with patch("scripts.smoke_test.httpx.Client") as mock_cls:
        mock_cls.return_value.__enter__.return_value = mock_client
        assert run_smoke_test("https://api.example.com", "ra_test", timeout_seconds=5.0) == 0

