"""API 테스트 공통 설정: 실제 DB 대신 임시 SQLite 파일을 사용한다.

app 모듈은 import 시점에 DATABASE_URL을 읽으므로, 어떤 app 모듈보다 먼저 환경변수를 지정해야 한다.
"""
import os
import tempfile

_db_dir = tempfile.mkdtemp(prefix="veil-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_db_dir, 'test.db')}"

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="session")
def client():
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="session")
def admin_headers(client):
    res = client.post("/api/auth/login", json={"username": "admin", "password": "12345678"})
    assert res.status_code == 200
    return {"Authorization": f"Bearer {res.json()['access_token']}"}
