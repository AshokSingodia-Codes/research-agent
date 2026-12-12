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
