"""인증·권한·마스킹 응답 회귀 테스트

실행: backend 폴더에서 `python -m pytest tests`
"""
import uuid

import pytest

from app.core import database
from app.core.config import settings


def _register(client, password="password1234", username=None, name="홍길동"):
    username = username or f"user-{uuid.uuid4().hex[:8]}@example.com"
    res = client.post(
        "/api/auth/register",
        json={"username": username, "password": password, "name": name, "department": "개발"},
    )
    return username, res


def _auth(res):
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _user_id(client, admin_headers, username):
    users = client.get("/api/admin/users", headers=admin_headers).json()
    return next(u["id"] for u in users if u["username"] == username)


# < 회원가입 입력 검증 >
@pytest.mark.parametrize("password", ["", "1234", "1234567"])
def test_register_rejects_short_password(client, password):
    _, res = _register(client, password=password)
    assert res.status_code == 400


@pytest.mark.parametrize("username", ["", "not-an-email", "a@b", "has space@example.com"])
def test_register_rejects_invalid_email(client, username):
    res = client.post(
        "/api/auth/register",
        json={"username": username, "password": "password1234", "name": "홍길동", "department": "개발"},
    )
    assert res.status_code == 400


def test_register_rejects_blank_name(client):
    _, res = _register(client, name="   ")
    assert res.status_code == 400


def test_register_accepts_valid_input(client):
    _, res = _register(client)
    assert res.status_code == 200
    assert res.json()["user"]["role"] == "user"


# < 관리자 권한 >
def test_admin_api_rejects_normal_user(client):
    _, res = _register(client)
    assert client.get("/api/admin/users", headers=_auth(res)).status_code == 403


def test_admin_token_stops_working_after_role_is_revoked(client, admin_headers):
    username, res = _register(client)
    user_headers = _auth(res)
    user_id = _user_id(client, admin_headers, username)

    assert client.patch(f"/api/admin/users/{user_id}", json={"role": "admin"}, headers=admin_headers).status_code == 200
    # 승격 전에 발급된 토큰이라도 DB의 현재 role이 admin이면 통과
    assert client.get("/api/admin/users", headers=user_headers).status_code == 200

    assert client.patch(f"/api/admin/users/{user_id}", json={"role": "user"}, headers=admin_headers).status_code == 200
    assert client.get("/api/admin/users", headers=user_headers).status_code == 403


def test_admin_token_stops_working_after_account_is_deleted(client, admin_headers):
    username, res = _register(client)
    user_headers = _auth(res)
    user_id = _user_id(client, admin_headers, username)
    client.patch(f"/api/admin/users/{user_id}", json={"role": "admin"}, headers=admin_headers)

    assert client.delete(f"/api/admin/users/{user_id}", headers=admin_headers).status_code == 200
    assert client.get("/api/admin/users", headers=user_headers).status_code == 401


def test_role_must_be_a_known_value(client, admin_headers):
    username, _ = _register(client)
    user_id = _user_id(client, admin_headers, username)
    res = client.patch(f"/api/admin/users/{user_id}", json={"role": "superman"}, headers=admin_headers)
    assert res.status_code == 400


@pytest.mark.parametrize("role", ["pending", "rejected"])
def test_inactive_account_cannot_use_masking_api(client, admin_headers, role):
    username, res = _register(client)
    user_id = _user_id(client, admin_headers, username)
    assert client.patch(f"/api/admin/users/{user_id}", json={"role": role}, headers=admin_headers).status_code == 200
    assert client.post("/api/mask/preview", json={"text": "안녕하세요"}, headers=_auth(res)).status_code == 403


# < NER 적용 여부 표시 >
def test_preview_reports_when_ner_is_not_applied(client, monkeypatch):
    def broken_ner(text, exception_keywords=()):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr("app.api.mask.apply_ner_layer", broken_ner)
    _, res = _register(client)
    body = client.post(
        "/api/mask/preview", json={"text": "김민준 팀장 연락처 010-2345-6789"}, headers=_auth(res)
    ).json()
    assert body["ner_applied"] is False
    assert body["masked_text"] == "김민준 팀장 연락처 [전화번호]"  # 정규식 마스킹은 유지


def test_preview_reports_when_ner_is_applied(client, monkeypatch):
    monkeypatch.setattr("app.api.mask.apply_ner_layer", lambda text, exception_keywords=(): (text, []))
    _, res = _register(client)
    body = client.post("/api/mask/preview", json={"text": "안녕하세요"}, headers=_auth(res)).json()
    assert body["ner_applied"] is True


# < 운영 환경 기본 비밀값 차단 >
def test_production_refuses_default_jwt_secret(monkeypatch):
    monkeypatch.setattr(database, "IS_SQLITE", False)
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "dev-secret-change-in-production")
    with pytest.raises(RuntimeError, match="JWT_SECRET_KEY"):
        database.init_db()


def test_production_refuses_default_admin_password(client, monkeypatch):
    monkeypatch.setattr(database, "IS_SQLITE", False)
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "a-long-random-secret-for-tests")
    monkeypatch.setattr(settings, "ADMIN_PASSWORD", "")
    with pytest.raises(RuntimeError, match="admin"):
        database.init_db()


def test_local_sqlite_only_warns_about_defaults(client, capsys):
    database.init_db()  # 예외 없이 통과해야 함
    assert "[SECURITY]" in capsys.readouterr().out
