from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
import time
import uuid
from collections import Counter

from app.schemas.models import ChatRequest, ChatResponse, MaskRequest, MaskResponse
from app.pipeline.regex_layer import detect_and_mask
from app.pipeline.ner_layer import apply_ner_layer
from app.pipeline.risk_layer import apply_risk_layer
from app.llm.openai import get_openai_llm
from app.llm.anthropic import get_anthropic_llm
from app.llm.gemini import get_gemini_llm
from app.core.database import get_db, now_kst, MaskingLog, ChatConversation, ChatMessage, ExceptionKeyword, ExceptionRequest
from app.core.security import get_current_user  # JWT에서 유저 꺼내는 함수
from datetime import datetime, timezone, timedelta
KST = timezone(timedelta(hours=9))

router = APIRouter()

LLM_PROVIDERS = {
    "openai": get_openai_llm,
    "anthropic": get_anthropic_llm,
    "gemini": get_gemini_llm,
}

# < 예외 키워드 조회 > : 관리자가 등록·승인하고 활성화한 키워드는 마스킹하지 않음
def load_exception_keywords(db: Session) -> list:
    rows = db.query(ExceptionKeyword.keyword).filter(ExceptionKeyword.enabled == True).all()  # noqa: E712
    return [row.keyword for row in rows if row.keyword]


# < NER 엔티티 위치 환산 > : 정규식 마스킹을 거친 문장 기준 위치 → 원문 기준 위치
# NER은 정규식이 이미 태그로 바꾼 문장을 읽으므로, 그 위치를 그대로 쓰면 원문과 어긋난다.
# 정규식이 바꾼 구간(원문 길이 ≠ 태그 길이)만큼 되돌려 원문에서의 위치를 구한다.
def to_original_spans(ner_entities: list, regex_entities: list) -> list:
    replaced = []  # (마스킹된 문장에서의 시작, 끝, 원문에서의 시작, 끝)
    shift = 0
    for entity in sorted(regex_entities, key=lambda e: e.start):
        masked_start = entity.start + shift
        masked_end = masked_start + len(entity.masked)
        replaced.append((masked_start, masked_end, entity.start, entity.end))
        shift += len(entity.masked) - (entity.end - entity.start)

    def to_original(pos: int, is_end: bool) -> int:
        delta = 0
        for masked_start, masked_end, original_start, original_end in replaced:
            if (pos > masked_end) if is_end else (pos >= masked_end):  # 태그보다 뒤
                delta = original_end - masked_end
            elif (pos > masked_start) if is_end else (pos >= masked_start):  # 태그 안쪽 → 태그가 가린 원문 구간의 끝/시작
                return original_end if is_end else original_start
            else:
                break
        return pos + delta

    return [
        entity.model_copy(update={
            "start": to_original(entity.start, is_end=False),
            "end": to_original(entity.end, is_end=True),
        })
        for entity in ner_entities
    ]


# < 마스킹 파이프라인 (내부 로직) > : 텍스트 받아서 마스킹하고 엔티티 반환
# timings에 dict를 넘기면 단계별 소요 시간(ms)을 채워 줌 (regex / ner / risk / total)
# status에 dict를 넘기면 NER 적용 여부(ner_applied)를 채워 줌
def run_masking_pipeline(text: str, exception_keywords=(), timings=None, status=None):
    original_text = text
    all_entities = []
    t_start = time.perf_counter()

    # 1차 정규표현식 필터링 : 마스킹 된 텍스트 반환
    result = detect_and_mask(original_text, exception_keywords) # ← dict 반환
    text_after_regex = result["masked"]  # ← 마스킹 된 텍스트
    regex_entities = result["detections"]
    all_entities.extend(regex_entities) # ← 엔티티 목록
    t_regex = time.perf_counter()

    # 2차 모델 필터링
    # 로컬 NER 모델/torch 환경이 준비되지 않아도 정규식 마스킹과 LLM 흐름은 유지한다.
    # 다만 NER이 빠지면 이름·주소 같은 항목이 가려지지 않으므로, 호출한 쪽이 사용자에게 알릴 수 있게 결과를 남긴다.
    ner_applied = True
    try:
        text_after_ner, ner_entities = apply_ner_layer(text_after_regex, exception_keywords)
        all_entities.extend(to_original_spans(ner_entities, regex_entities))
    except Exception as e:
        print("NER ERROR:", repr(e))
        text_after_ner = text_after_regex
        ner_applied = False
    if status is not None:
        status["ner_applied"] = ner_applied
    t_ner = time.perf_counter()

    # 3차 위험도 판정
    text_after_risk, all_entities, overall_risk = apply_risk_layer(
        masked_text=text_after_ner,
        original_text=original_text,
        entities=all_entities,
    )
    t_end = time.perf_counter()

    # 단계별 소요 시간 기록 (원문은 로그에 남기지 않고 글자 수만 기록)
    elapsed = {
        "regex": (t_regex - t_start) * 1000,
        "ner": (t_ner - t_regex) * 1000,
        "risk": (t_end - t_ner) * 1000,
        "total": (t_end - t_start) * 1000,
    }
    if timings is not None:
        timings.update(elapsed)
    print(
        f"[TIMING] pipeline chars={len(original_text)} "
        f"regex={elapsed['regex']:.1f}ms ner={elapsed['ner']:.1f}ms "
        f"risk={elapsed['risk']:.1f}ms total={elapsed['total']:.1f}ms"
    )

    return text_after_risk, all_entities, overall_risk


# < chat 엔드포인트 정의 > ← API (외부에 노출) : 프론트에서 HTTP 요청하면 받음
@router.post("/chat", response_model=ChatResponse)
async def chat_with_masking(req: ChatRequest, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    session_id = req.session_id or str(uuid.uuid4())
    t_request = time.perf_counter()
    # NER 추론은 CPU를 오래 점유하므로 이벤트 루프를 막지 않도록 스레드풀에서 실행
    exception_keywords = load_exception_keywords(db)
    pipeline_status = {}
    pipeline_timings = {}
    masked_text, entities, overall_risk = await run_in_threadpool(
        run_masking_pipeline, req.text, exception_keywords, timings=pipeline_timings, status=pipeline_status
    ) # ← run_masking_pipeline() 호출 : 결과 반환
    was_masked = len(entities) > 0
    ner_applied = pipeline_status.get("ner_applied", True)

    if was_masked:
        # 원문은 남기지 않고 유형·개수·길이·처리 시간만 기록
        db.add(MaskingLog(
            session_id=session_id,
            entity_types=",".join(sorted(set(e.entity_type for e in entities))),
            detection_stage=",".join(sorted(set(e.stage for e in entities))),
            risk_level=overall_risk,
            masked_count=len(entities),
            was_masked=True,
            input_length=len(req.text),
            entity_counts=dict(Counter(e.entity_type for e in entities)),
            processing_time_ms=round(pipeline_timings.get("total", 0)),
        ))
        db.commit()

    provider = (req.provider or "openai").lower()
    if provider not in LLM_PROVIDERS:
        raise HTTPException(status_code=400, detail="지원하지 않는 LLM provider입니다.")

    try:
        llm = LLM_PROVIDERS[provider]()
        t_llm = time.perf_counter()
        answer = await llm.chat([{"role": "user", "content": masked_text}])
        t_done = time.perf_counter()
    except Exception as e:
        print("LLM ERROR:", repr(e))
        # LLM 호출이 실패해도 화면이 사용자 메시지를 마스킹된 문장으로 바꿀 수 있도록 마스킹 결과를 함께 돌려준다.
        return JSONResponse(
            status_code=502,
            content={
                "detail": f"LLM API 오류: {str(e)}",
                "question": masked_text,
                "was_masked": was_masked,
                "detected_entities": [entity.model_dump() for entity in entities],
                "overall_risk": overall_risk,
                "ner_applied": ner_applied,
            },
        )
    # 마스킹 → LLM 응답까지 전체 처리 시간
    print(
        f"[TIMING] chat provider={provider} llm={(t_done - t_llm) * 1000:.1f}ms "
        f"total={(t_done - t_request) * 1000:.1f}ms"
    )
    '''# LLM 호출 제거 (임시)
    answer = "[LLM 비활성화 상태] 마스킹 결과만 반환합니다."'''

    return ChatResponse(
        question=masked_text,
        answer=answer,
        was_masked=was_masked,
        detected_entities=entities,
        overall_risk=overall_risk,
        ner_applied=ner_applied,
    )

# < preview 엔드포인트 정의 > ← API (외부에 노출) : 프론트에서 HTTP 요청하면 받음
@router.post("/preview", response_model=MaskResponse)
def preview_masking(req: MaskRequest, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    """마스킹 결과 미리보기 (LLM 호출 없음)"""
    pipeline_status = {}
    masked_text, entities, overall_risk = run_masking_pipeline(
        req.text, load_exception_keywords(db), status=pipeline_status
    ) # ← run_masking_pipeline() 호출 : 결과 반환
    return MaskResponse(
        # original_text는 보안 정책 상 개인정보를 포함 가능성이 있는 것도 있으니 응답에 포함하지 않음 ⇒ 필드 제거
        masked_text=masked_text,
        detected_entities=entities,
        was_masked=len(entities) > 0,
        overall_risk=overall_risk,
        ner_applied=pipeline_status.get("ner_applied", True),
    )

# < 대화 목록 조회 >
@router.get("/conversations")
def get_conversations(db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    convs = db.query(ChatConversation)\
        .filter(ChatConversation.user_id == current_user.id)\
        .order_by(ChatConversation.updated_at.desc())\
        .all()
    return [
        {"id": c.id, "title": c.title, "project_id": c.project_id,
         "updated_at": c.updated_at.isoformat()}
        for c in convs
    ]

# < 특정 대화 메시지 조회 >
@router.get("/conversations/{conv_id}/messages")
def get_messages(conv_id: str, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    conv = db.query(ChatConversation).filter(
        ChatConversation.id == conv_id,
        ChatConversation.user_id == current_user.id
    ).first()
    if not conv:
        raise HTTPException(status_code=404, detail="대화를 찾을 수 없습니다.")
    msgs = db.query(ChatMessage)\
        .filter(ChatMessage.conversation_id == conv_id)\
        .order_by(ChatMessage.timestamp)\
        .all()
    return [
        {"id": m.id, "role": m.role, "content": m.content,
         "was_masked": m.was_masked, "entities": m.entities,
         "risk_level": m.risk_level, "timestamp": m.timestamp.isoformat()}
        for m in msgs
    ]

# < 대화 저장 (메시지 추가) >
@router.post("/conversations/{conv_id}/messages")
def save_messages(conv_id: str, body: dict, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    # 대화 없으면 새로 생성
    conv = db.query(ChatConversation).filter(
        ChatConversation.id == conv_id,
        ChatConversation.user_id == current_user.id
    ).first()
    if not conv:
        # 같은 ID의 대화가 다른 사용자 소유로 이미 있으면 새로 만들 수 없음 (DB 오류 대신 404)
        if db.query(ChatConversation.id).filter(ChatConversation.id == conv_id).first():
            raise HTTPException(status_code=404, detail="대화를 찾을 수 없습니다.")
        conv = ChatConversation(
            id=conv_id,
            user_id=current_user.id,
            title=body.get("title", ""),
        )
        db.add(conv)
    else:
        conv.title = body.get("title", conv.title)
        conv.updated_at = now_kst()

    for m in body.get("messages", []):
        exists = db.query(ChatMessage).filter(ChatMessage.id == m["id"]).first()
        if not exists:
            db.add(ChatMessage(
                id=m["id"],
                conversation_id=conv_id,
                role=m["role"],
                content=m["content"],           # 마스킹된 텍스트만 저장
                was_masked=m.get("was_masked", False),
                # 원문(original)은 개인정보이므로 DB에 저장하지 않음
                entities=[
                    {k: v for k, v in e.items() if k != "original"} if isinstance(e, dict) else e
                    for e in (m.get("entities") or [])
                ],
                risk_level=m.get("risk_level", "none"),
            ))
    db.commit()
    return {"ok": True}

# < 대화 삭제 >
@router.delete("/conversations/{conv_id}")
def delete_conversation(conv_id: str, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    conv = db.query(ChatConversation).filter(
        ChatConversation.id == conv_id,
        ChatConversation.user_id == current_user.id
    ).first()
    if not conv:
        raise HTTPException(status_code=404, detail="대화를 찾을 수 없습니다.")
    db.query(ChatMessage).filter(ChatMessage.conversation_id == conv_id).delete()
    db.delete(conv)
    db.commit()
    return {"ok": True}


@router.post("/exception-requests")
def create_exception_request(body: dict, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    keyword = body.get("keyword", "").strip()
    reason = body.get("reason", "").strip()
    if not keyword:
        raise HTTPException(status_code=400, detail="예외 처리할 키워드를 입력해 주세요.")
    if not reason:
        raise HTTPException(status_code=400, detail="요청 사유를 입력해 주세요.")

    row = ExceptionRequest(
        keyword=keyword,
        requester=current_user.name or current_user.username,
        department=current_user.department or "",
        reason=reason,
        status="pending",
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"id": row.id, "status": row.status}
