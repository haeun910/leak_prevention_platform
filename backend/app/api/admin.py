from collections import Counter
from datetime import datetime, timezone, timedelta
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.database import (
    ChatConversation,
    ChatMessage,
    ExceptionKeyword,
    ExceptionRequest,
    MaskingLog,
    User,
    get_db,
    now_kst,
)
from app.core.security import ALLOWED_ROLES, ROLE_ADMIN, decode_token
from app.schemas.models import DashboardStats, LogEntry


router = APIRouter()
bearer = HTTPBearer()
KST = timezone(timedelta(hours=9))


def get_current_admin(
    credentials: HTTPAuthorizationCredentials = Depends(bearer),
    db: Session = Depends(get_db),
):
    payload = decode_token(credentials.credentials)
    # 토큰에 적힌 role이 아니라 DB의 현재 role을 확인한다.
    # (권한이 회수되거나 계정이 삭제된 뒤에도 기존 토큰으로 관리자 기능을 쓰는 것을 막음)
    user = db.query(User).filter(User.username == payload.get("sub")).first()
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="사용자를 찾을 수 없습니다.")
    if user.role != ROLE_ADMIN:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="관리자 권한이 필요합니다.")
    return payload


# 로그 한 건의 유형별 탐지 개수.
# 유형별 개수(entity_counts)를 기록하기 전의 로그는 유형 목록만 있으므로 유형마다 1건으로 센다.
def _log_entity_counts(log: MaskingLog) -> dict:
    if isinstance(log.entity_counts, dict) and log.entity_counts:
        return log.entity_counts
    types = [entity_type.strip() for entity_type in (log.entity_types or "").split(",")]
    return {entity_type: 1 for entity_type in types if entity_type}


@router.get("/stats", response_model=DashboardStats)
def get_stats(db: Session = Depends(get_db), _=Depends(get_current_admin)):
    total_requests = db.query(MaskingLog).count()
    total_masked = db.query(func.sum(MaskingLog.masked_count)).scalar() or 0
    masked_requests = db.query(MaskingLog).filter(MaskingLog.masked_count > 0).count()
    high_risk_count = db.query(MaskingLog).filter(func.lower(MaskingLog.risk_level) == "high").count()

    entity_counter = Counter()
    for log in db.query(MaskingLog).all():
        entity_counter.update(_log_entity_counts(log))

    return DashboardStats(
        total_requests=total_requests,
        total_masked=total_masked,
        masked_requests=masked_requests,
        high_risk_count=high_risk_count,
        entity_type_breakdown=dict(entity_counter),
    )


def _entity_count(message: ChatMessage) -> int:
    return len(message.entities or []) if isinstance(message.entities, list) else 0


@router.get("/dashboard/summary")
def get_dashboard_summary(db: Session = Depends(get_db), _=Depends(get_current_admin)):
    logs = db.query(MaskingLog).order_by(MaskingLog.timestamp.desc()).all()
    today = now_kst().date()

    # 날짜 순 정렬이 연도를 넘어가도 유지되도록 문자열이 아닌 날짜 값을 키로 집계하고, 표시할 때만 문자열로 바꾼다.
    by_day = Counter()
    by_month = Counter()
    by_year = Counter()
    entity_counter = Counter()

    for log in logs:
        count = log.masked_count or 0
        if log.timestamp:
            by_day[log.timestamp.date()] += count
            by_month[(log.timestamp.year, log.timestamp.month)] += count
            by_year[log.timestamp.year] += count
        entity_counter.update(_log_entity_counts(log))

    return {
        "summary": {
            "total_requests": len(logs),
            "total_masked": sum(log.masked_count or 0 for log in logs),
            "today_masked": by_day[today],
            "month_masked": by_month[(today.year, today.month)],
            "high_risk_count": sum(1 for log in logs if (log.risk_level or "").lower() == "high"),
            "pending_exception_requests": db.query(ExceptionRequest)
            .filter(ExceptionRequest.status == "pending")
            .count(),
        },
        "masking_stats": {
            "day": [{"label": day.strftime("%m/%d"), "count": value} for day, value in sorted(by_day.items())[-7:]],
            "month": [
                {"label": f"{year}-{month:02d}", "count": value}
                for (year, month), value in sorted(by_month.items())[-6:]
            ],
            "year": [{"label": str(year), "count": value} for year, value in sorted(by_year.items())[-5:]],
        },
        "categories": [
            {"category": key, "count": value}
            for key, value in entity_counter.most_common(8)
        ],
        "recent_logs": [
            {
                "id": log.id,
                "timestamp": log.timestamp.isoformat() if log.timestamp else None,
                "entity_types": log.entity_types or "-",
                "risk_level": log.risk_level or "none",
                "masked_count": log.masked_count or 0,
                "session_id": log.session_id,
            }
            for log in logs[:10]
        ],
    }


@router.get("/dashboard/users")
def get_user_stats(db: Session = Depends(get_db), _=Depends(get_current_admin)):
    result = []
    for user in db.query(User).all():
        conversations = db.query(ChatConversation).filter(ChatConversation.user_id == user.id).all()
        conversation_ids = [conversation.id for conversation in conversations]
        messages = []
        if conversation_ids:
            messages = db.query(ChatMessage).filter(ChatMessage.conversation_id.in_(conversation_ids)).all()
        masked_messages = [message for message in messages if message.was_masked]
        result.append(
            {
                "user_id": user.id,
                "username": user.username,
                "name": user.name,
                "department": user.department,
                "role": user.role,
                "conversation_count": len(conversation_ids),
                "message_count": len(messages),
                "masked_message_count": len(masked_messages),
                "masked_count": sum(_entity_count(message) for message in masked_messages),
                "high_risk_count": sum(
                    1 for message in masked_messages if (message.risk_level or "").lower() == "high"
                ),
            }
        )
    return sorted(result, key=lambda item: item["masked_count"], reverse=True)


@router.get("/dashboard/departments")
def get_department_stats(db: Session = Depends(get_db), _=Depends(get_current_admin)):
    departments = {}
    for item in get_user_stats(db, _):
        department = item["department"] or "미지정"
        current = departments.setdefault(
            department,
            {
                "department": department,
                "user_count": 0,
                "conversation_count": 0,
                "message_count": 0,
                "masked_message_count": 0,
                "masked_count": 0,
                "high_risk_count": 0,
            },
        )
        current["user_count"] += 1
        for key in ["conversation_count", "message_count", "masked_message_count", "masked_count", "high_risk_count"]:
            current[key] += item[key]
    return sorted(departments.values(), key=lambda item: item["masked_count"], reverse=True)


@router.get("/logs", response_model=List[LogEntry])
def get_logs(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, le=200),
    risk_level: str = Query(None),
    db: Session = Depends(get_db),
    _=Depends(get_current_admin),
):
    query = db.query(MaskingLog)
    if risk_level:
        query = query.filter(MaskingLog.risk_level == risk_level)
    return query.order_by(MaskingLog.timestamp.desc()).offset(skip).limit(limit).all()


@router.get("/users")
def list_users(db: Session = Depends(get_db), _=Depends(get_current_admin)):
    result = []
    for user in db.query(User).order_by(User.created_at.desc()).all():
        conversations = db.query(ChatConversation).filter(ChatConversation.user_id == user.id).all()
        conversation_ids = [conversation.id for conversation in conversations]
        message_count = 0
        if conversation_ids:
            message_count = db.query(ChatMessage).filter(ChatMessage.conversation_id.in_(conversation_ids)).count()
        result.append(
            {
                "id": user.id,
                "username": user.username,
                "name": user.name,
                "department": user.department,
                "role": user.role,
                "created_at": user.created_at.isoformat() if user.created_at else None,
                "conversation_count": len(conversations),
                "message_count": message_count,
            }
        )
    return result


@router.patch("/users/{user_id}")
def update_user(user_id: int, body: dict, db: Session = Depends(get_db), current_admin=Depends(get_current_admin)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="사용자를 찾을 수 없습니다.")
    # 자기 자신의 관리자 권한을 내리는 것만 막는다 (이름·부서 수정은 허용)
    if user.username == current_admin.get("sub") and "role" in body and body["role"] != ROLE_ADMIN:
        raise HTTPException(status_code=400, detail="현재 로그인한 관리자 권한은 변경할 수 없습니다.")
    if "role" in body and body["role"] not in ALLOWED_ROLES:
        raise HTTPException(status_code=400, detail="유효하지 않은 권한입니다.")
    for key in ["name", "department", "role"]:
        if key in body:
            setattr(user, key, body[key])
    db.commit()
    return {"ok": True}


@router.delete("/users/{user_id}")
def delete_user(user_id: int, db: Session = Depends(get_db), current_admin=Depends(get_current_admin)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="사용자를 찾을 수 없습니다.")
    if user.username == current_admin.get("sub"):
        raise HTTPException(status_code=400, detail="현재 로그인한 관리자 계정은 삭제할 수 없습니다.")

    conversations = db.query(ChatConversation).filter(ChatConversation.user_id == user.id).all()
    conversation_ids = [conversation.id for conversation in conversations]
    if conversation_ids:
        db.query(ChatMessage).filter(ChatMessage.conversation_id.in_(conversation_ids)).delete(synchronize_session=False)
    for conversation in conversations:
        db.delete(conversation)
    db.delete(user)
    db.commit()
    return {"ok": True}


@router.get("/exception-requests")
def list_exception_requests(db: Session = Depends(get_db), _=Depends(get_current_admin)):
    rows = db.query(ExceptionRequest).order_by(ExceptionRequest.created_at.desc()).all()
    return [
        {
            "id": row.id,
            "keyword": row.keyword,
            "requester": row.requester,
            "department": row.department,
            "reason": row.reason,
            "status": row.status,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


@router.post("/exception-requests")
def create_exception_request(body: dict, db: Session = Depends(get_db), _=Depends(get_current_admin)):
    keyword = body.get("keyword", "").strip()
    if not keyword:
        raise HTTPException(status_code=400, detail="키워드는 필수입니다.")
    row = ExceptionRequest(
        keyword=keyword,
        requester=body.get("requester", "").strip(),
        department=body.get("department", "").strip(),
        reason=body.get("reason", "").strip(),
        status=body.get("status", "pending"),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"id": row.id}


@router.patch("/exception-requests/{request_id}")
def update_exception_request(request_id: int, body: dict, db: Session = Depends(get_db), _=Depends(get_current_admin)):
    row = db.query(ExceptionRequest).filter(ExceptionRequest.id == request_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="예외 요청을 찾을 수 없습니다.")
    for key in ["keyword", "requester", "department", "reason", "status"]:
        if key in body:
            setattr(row, key, body[key])
    row.updated_at = now_kst()

    if row.status == "approved" and row.keyword:
        exists = db.query(ExceptionKeyword).filter(ExceptionKeyword.keyword == row.keyword).first()
        if not exists:
            db.add(
                ExceptionKeyword(
                    keyword=row.keyword,
                    category=row.department or "request",
                    description=row.reason or "승인된 예외 요청",
                    enabled=True,
                )
            )
    db.commit()
    return {"ok": True}


@router.delete("/exception-requests/{request_id}")
def delete_exception_request(request_id: int, db: Session = Depends(get_db), _=Depends(get_current_admin)):
    row = db.query(ExceptionRequest).filter(ExceptionRequest.id == request_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="예외 요청을 찾을 수 없습니다.")
    db.delete(row)
    db.commit()
    return {"ok": True}


@router.get("/exception-keywords")
def list_exception_keywords(db: Session = Depends(get_db), _=Depends(get_current_admin)):
    rows = db.query(ExceptionKeyword).order_by(ExceptionKeyword.created_at.desc()).all()
    return [
        {
            "id": row.id,
            "keyword": row.keyword,
            "category": row.category,
            "description": row.description,
            "enabled": row.enabled,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


@router.post("/exception-keywords")
def create_exception_keyword(body: dict, db: Session = Depends(get_db), _=Depends(get_current_admin)):
    keyword = body.get("keyword", "").strip()
    if not keyword:
        raise HTTPException(status_code=400, detail="키워드는 필수입니다.")
    if db.query(ExceptionKeyword).filter(ExceptionKeyword.keyword == keyword).first():
        raise HTTPException(status_code=400, detail="이미 등록된 키워드입니다.")
    row = ExceptionKeyword(
        keyword=keyword,
        category=body.get("category", "general"),
        description=body.get("description", ""),
        enabled=body.get("enabled", True),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"id": row.id}


@router.patch("/exception-keywords/{keyword_id}")
def update_exception_keyword(keyword_id: int, body: dict, db: Session = Depends(get_db), _=Depends(get_current_admin)):
    row = db.query(ExceptionKeyword).filter(ExceptionKeyword.id == keyword_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="예외 키워드를 찾을 수 없습니다.")
    for key in ["keyword", "category", "description", "enabled"]:
        if key in body:
            setattr(row, key, body[key])
    row.updated_at = now_kst()
    db.commit()
    return {"ok": True}


@router.delete("/exception-keywords/{keyword_id}")
def delete_exception_keyword(keyword_id: int, db: Session = Depends(get_db), _=Depends(get_current_admin)):
    row = db.query(ExceptionKeyword).filter(ExceptionKeyword.id == keyword_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="예외 키워드를 찾을 수 없습니다.")
    db.delete(row)
    db.commit()
    return {"ok": True}
