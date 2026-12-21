"""채팅·대화 저장·관리자 대시보드 동작 회귀 테스트

실행: backend 폴더에서 `python -m pytest tests`
"""
import uuid
from datetime import datetime

import pytest

from app.api import mask as mask_api
from app.core.database import MaskingLog, SessionLocal, now_kst


class FakeLLM:
    def __init__(self, error=None):
        self.error = error
        self.received = []

    async def chat(self, messages):
        self.received.append(messages)
        if self.error:
            raise self.error
        return "응답"


@pytest.fixture
def user_headers(client):
    username = f"user-{uuid.uuid4().hex[:8]}@example.com"
    res = client.post(
        "/api/auth/register",
        json={"username": username, "password": "password1234", "name": "홍길동", "department": "개발"},
    )
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


@pytest.fixture
def fake_llm(monkeypatch):
    llm = FakeLLM()
    monkeypatch.setitem(mask_api.LLM_PROVIDERS, "openai", lambda: llm)
    # NER 모델 없이도 결과가 일정하도록 NER 단계는 통과만 시킨다
    monkeypatch.setattr(mask_api, "apply_ner_layer", lambda text, exception_keywords=(): (text, []))
    return llm


def _categories(client, admin_headers):
    summary = client.get("/api/admin/dashboard/summary", headers=admin_headers).json()
    return {item["category"]: item["count"] for item in summary["categories"]}


# < 채팅 >
def test_chat_sends_only_masked_text_to_llm(client, user_headers, fake_llm):
    res = client.post(
        "/api/mask/chat", json={"text": "연락처 010-2345-6789로 안내해 줘"}, headers=user_headers
    )
    assert res.status_code == 200
    assert res.json()["question"] == "연락처 [전화번호]로 안내해 줘"
    assert fake_llm.received == [[{"role": "user", "content": "연락처 [전화번호]로 안내해 줘"}]]


def test_chat_returns_masked_question_when_llm_fails(client, user_headers, fake_llm):
    fake_llm.error = RuntimeError("quota exceeded")
    res = client.post(
        "/api/mask/chat", json={"text": "연락처 010-2345-6789로 안내해 줘"}, headers=user_headers
    )
    body = res.json()
    assert res.status_code == 502
    assert "quota exceeded" in body["detail"]
    assert body["question"] == "연락처 [전화번호]로 안내해 줘"
    assert body["was_masked"] is True
    assert body["detected_entities"][0]["entity_type"] == "전화번호"


def test_chat_log_records_counts_length_and_time(client, user_headers, admin_headers, fake_llm):
    session_id = str(uuid.uuid4())
    text = "010-2345-6789, 010-9876-5432 그리고 hong@test.com"
    client.post("/api/mask/chat", json={"text": text, "session_id": session_id}, headers=user_headers)

    logs = client.get("/api/admin/logs", headers=admin_headers).json()
    log = next(item for item in logs if item["session_id"] == session_id)
    assert log["masked_count"] == 3
    assert log["entity_counts"] == {"전화번호": 2, "이메일": 1}
    assert log["input_length"] == len(text)
    assert log["processing_time_ms"] >= 0
    assert log["entity_types"] == "이메일,전화번호"


def test_dashboard_categories_count_each_entity_once(client, user_headers, admin_headers, fake_llm):
    before = _categories(client, admin_headers)
    client.post(
        "/api/mask/chat",
        json={"text": "010-2345-6789, 010-9876-5432 그리고 hong@test.com"},
        headers=user_headers,
    )
    after = _categories(client, admin_headers)
    assert after.get("전화번호", 0) - before.get("전화번호", 0) == 2
    assert after.get("이메일", 0) - before.get("이메일", 0) == 1


# < 대화 저장 >
def test_saving_into_another_users_conversation_id_is_rejected(client, user_headers, admin_headers):
    conv_id = str(uuid.uuid4())
    assert client.post(
        f"/api/mask/conversations/{conv_id}/messages", json={"title": "t", "messages": []}, headers=admin_headers
    ).status_code == 200
    res = client.post(
        f"/api/mask/conversations/{conv_id}/messages", json={"title": "x", "messages": []}, headers=user_headers
    )
    assert res.status_code == 404
    # 원래 소유자의 대화는 그대로
    titles = [c["title"] for c in client.get("/api/mask/conversations", headers=admin_headers).json() if c["id"] == conv_id]
    assert titles == ["t"]


# < 관리자 >
def _admin_id(client, admin_headers):
    users = client.get("/api/admin/users", headers=admin_headers).json()
    return next(u["id"] for u in users if u["username"] == "admin")


def test_admin_can_edit_own_name_but_not_drop_own_role(client, admin_headers):
    admin_id = _admin_id(client, admin_headers)
    assert client.patch(f"/api/admin/users/{admin_id}", json={"name": "관리자"}, headers=admin_headers).status_code == 200
    assert client.patch(f"/api/admin/users/{admin_id}", json={"role": "user"}, headers=admin_headers).status_code == 400
    assert client.patch(f"/api/admin/users/{admin_id}", json={"role": "admin"}, headers=admin_headers).status_code == 200


def _add_log(timestamp, masked_count):
    db = SessionLocal()
    try:
        db.add(MaskingLog(
            timestamp=timestamp, session_id="dashboard-test", entity_types="전화번호",
            detection_stage="regex", risk_level="medium", masked_count=masked_count,
        ))
        db.commit()
    finally:
        db.close()


def test_dashboard_days_stay_in_date_order_across_new_year(client, admin_headers):
    _add_log(datetime(2025, 12, 31, 10), 1)
    _add_log(datetime(2026, 1, 1, 10), 1)
    _add_log(datetime(2026, 1, 2, 10), 1)
    stats = client.get("/api/admin/dashboard/summary", headers=admin_headers).json()["masking_stats"]
    labels = [item["label"] for item in stats["day"]]
    assert labels.index("12/31") < labels.index("01/01") < labels.index("01/02")
    assert [item["label"] for item in stats["month"]][:2] == ["2025-12", "2026-01"]


def test_dashboard_month_total_ignores_same_month_of_other_years(client, admin_headers):
    now = now_kst()
    before = client.get("/api/admin/dashboard/summary", headers=admin_headers).json()["summary"]["month_masked"]
    _add_log(now.replace(year=now.year - 1, day=1), 7)  # 작년 같은 달
    _add_log(now, 3)  # 이번 달
    after = client.get("/api/admin/dashboard/summary", headers=admin_headers).json()["summary"]["month_masked"]
    assert after - before == 3
