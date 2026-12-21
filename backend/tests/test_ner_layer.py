"""NER 단계 테스트 (모델 가중치 없이 실행)

실제 모델 추론 대신 토큰별 레이블 예측을 가짜로 바꿔, 예측 이후의 처리
(BIO 묶기, 긴 글 창 합치기, 마스킹, 원문 기준 위치 환산)를 검증한다.
모델 자체의 정확도는 여기서 검증하지 않는다.
"""
from types import SimpleNamespace

import pytest

from app.api import mask as mask_api
from app.api.mask import run_masking_pipeline, to_original_spans
from app.pipeline import ner_layer
from app.schemas.models import DetectedEntity


def char_labels(text: str, entities: dict) -> list:
    """공백으로 나눈 단어를 토큰으로 보고, entities에 있는 단어에만 B- 레이블을 붙인 가짜 예측을 만든다."""
    labels, pos = [], 0
    for word in text.split(" "):
        start = text.index(word, pos)
        end = start + len(word)
        labels.append((f"B-{entities[word]}" if word in entities else "O", start, end))
        pos = end
    return labels


def fake_ner(monkeypatch, entities: dict):
    monkeypatch.setattr(ner_layer, "_predict_token_labels", lambda text: char_labels(text, entities))


# ── BIO 묶기 ──────────────────────────────────────────
def test_decode_entities_groups_bio_tokens():
    tokens = [("B-PERSON", 0, 1), ("I-PERSON", 1, 3), ("O", 4, 6), ("B-ORG", 7, 9), ("B-ORG", 10, 12), ("I-PERSON", 13, 15)]
    assert ner_layer._decode_entities(tokens) == [("PERSON", 0, 3), ("ORG", 7, 9), ("ORG", 10, 12)]


def test_decode_entities_keeps_entity_at_end_of_text():
    assert ner_layer._decode_entities([("O", 0, 2), ("B-ADDRESS", 3, 5), ("I-ADDRESS", 6, 9)]) == [("ADDRESS", 3, 9)]


# ── 긴 글 창 합치기 ──────────────────────────────────────────
def test_merge_windows_single_window_is_unchanged():
    tokens = [("O", 0, 2), ("B-PERSON", 3, 6)]
    assert ner_layer._merge_windows([tokens]) == tokens


def test_merge_windows_prefers_prediction_with_more_context():
    # 토큰 (6, 8)은 첫 창에서는 맨 끝(문맥 부족), 둘째 창에서는 가운데에 있다 → 둘째 창 예측을 쓴다.
    first = [("O", 0, 2), ("O", 3, 5), ("O", 6, 8)]
    second = [("O", 3, 5), ("B-PERSON", 6, 8), ("O", 9, 11)]
    assert ner_layer._merge_windows([first, second]) == [("O", 0, 2), ("O", 3, 5), ("B-PERSON", 6, 8), ("O", 9, 11)]


# ── 마스킹과 위치 ──────────────────────────────────────────
def test_entity_positions_refer_to_input_text(monkeypatch):
    text = "김민준 팀장과 한빛전자 미팅 후 박서연 에게 전달"
    fake_ner(monkeypatch, {"김민준": "PERSON", "한빛전자": "ORG", "박서연": "PERSON"})

    masked, entities = ner_layer.apply_ner_layer(text)

    assert masked == "[이름] 팀장과 [기관명] 미팅 후 [이름] 에게 전달"
    # 앞에서 마스킹한 만큼 위치가 밀리지 않고, 모두 입력 문장 기준이어야 한다.
    assert [text[e.start:e.end] for e in entities] == ["김민준", "한빛전자", "박서연"]
    assert [e.original for e in entities] == ["김민준", "한빛전자", "박서연"]


def test_job_title_is_left_and_position_covers_name_only(monkeypatch):
    text = "담당 김민준팀장 확인"
    fake_ner(monkeypatch, {"김민준팀장": "PERSON"})

    masked, entities = ner_layer.apply_ner_layer(text)

    assert masked == "담당 [이름]팀장 확인"
    assert text[entities[0].start:entities[0].end] == "김민준"


def test_exception_keyword_is_not_masked(monkeypatch):
    fake_ner(monkeypatch, {"한빛전자": "ORG"})
    masked, entities = ner_layer.apply_ner_layer("한빛전자 견적", exception_keywords=["한빛전자"])
    assert masked == "한빛전자 견적" and entities == []


def test_financial_label_is_masked_as_amount(monkeypatch):
    # FINANCIAL은 숫자가 들어간 금액을 뜻한다 (계좌·카드 번호는 정규식 단계가 담당)
    fake_ner(monkeypatch, {"3억": "FINANCIAL"})
    masked, entities = ner_layer.apply_ner_layer("계약 금액 3억 확정")
    assert masked == "계약 금액 [금액] 확정"
    assert entities[0].entity_type == "금액"


# ── 원문 기준 위치 환산 ──────────────────────────────────────────
def test_pipeline_reports_ner_positions_in_original_text(monkeypatch):
    original = "김민준 연락처 010-1234-5678 메일 kim@corp.com 주소 판교로 확인"
    fake_ner(monkeypatch, {"김민준": "PERSON", "판교로": "ADDRESS"})
    monkeypatch.setattr(mask_api, "apply_ner_layer", ner_layer.apply_ner_layer)

    masked, entities, _ = run_masking_pipeline(original)

    assert masked == "[이름] 연락처 [전화번호] 메일 [이메일] 주소 [주소] 확인"
    # 정규식 태그([전화번호], [이메일]) 길이가 원문과 달라도 모든 엔티티 위치는 원문 기준이어야 한다.
    for entity in entities:
        assert original[entity.start:entity.end] == entity.original
    assert {e.entity_type for e in entities} == {"이름", "전화번호", "이메일", "주소"}


def make_entity(start, end, original, masked, stage):
    return DetectedEntity(original=original, masked=masked, entity_type=masked.strip("[]"),
                          start=start, end=end, stage=stage, risk_level="medium")


def test_ner_entity_overlapping_regex_tag_maps_to_whole_original_value():
    original = "번호 010-1234-5678 끝"            # 정규식 후: "번호 [전화번호] 끝"
    regex_entities = [make_entity(3, 16, "010-1234-5678", "[전화번호]", "regex")]
    # NER이 태그 안쪽 일부("전화번호", 마스킹된 문장의 4~8)를 엔티티로 본 경우
    ner_entities = [make_entity(4, 8, "전화번호", "[금융번호]", "ner")]

    mapped = to_original_spans(ner_entities, regex_entities)

    assert (mapped[0].start, mapped[0].end) == (3, 16)
    assert original[mapped[0].start:mapped[0].end] == "010-1234-5678"


def test_positions_are_unchanged_without_regex_masking():
    ner_entities = [make_entity(0, 3, "김민준", "[이름]", "ner")]
    assert to_original_spans(ner_entities, []) == ner_entities


# ── 512토큰을 넘는 글 ──────────────────────────────────────────
def test_long_text_is_processed_beyond_first_window(monkeypatch):
    """실제 fast 토크나이저로 창을 나누고, 모델 추론만 가짜로 바꿔 뒤쪽 창의 항목도 마스킹되는지 확인"""
    tokenizers = pytest.importorskip("tokenizers")
    transformers = pytest.importorskip("transformers")

    words = [f"단어{i}" for i in range(60)]
    words[5], words[30], words[57] = "홍길동", "이순신", "강감찬"   # 첫 창, 가운데 창, 마지막 창
    text = " ".join(words)
    vocab = {"[PAD]": 0, "[UNK]": 1, "[CLS]": 2, "[SEP]": 3, **{w: i + 4 for i, w in enumerate(dict.fromkeys(words))}}
    raw = tokenizers.Tokenizer(tokenizers.models.WordLevel(vocab, unk_token="[UNK]"))
    raw.pre_tokenizer = tokenizers.pre_tokenizers.WhitespaceSplit()
    raw.post_processor = tokenizers.processors.TemplateProcessing(
        single="[CLS] $A [SEP]", special_tokens=[("[CLS]", 2), ("[SEP]", 3)])
    tokenizer = transformers.PreTrainedTokenizerFast(
        tokenizer_object=raw, pad_token="[PAD]", unk_token="[UNK]", cls_token="[CLS]", sep_token="[SEP]")

    names = {vocab["홍길동"], vocab["이순신"], vocab["강감찬"]}
    window_sizes = []

    def fake_run_model(model, model_inputs):
        window_sizes.append(len(model_inputs["input_ids"]))
        return [1 if token_id in names else 0 for token_id in model_inputs["input_ids"]]

    model = SimpleNamespace(config=SimpleNamespace(id2label={0: "O", 1: "B-PERSON"}))
    monkeypatch.setattr(ner_layer, "_load_model", lambda: (tokenizer, model))
    monkeypatch.setattr(ner_layer, "_run_model", fake_run_model)
    monkeypatch.setattr(ner_layer, "MAX_TOKENS", 16)
    monkeypatch.setattr(ner_layer, "WINDOW_STRIDE", 4)

    token_labels = ner_layer._predict_token_labels(text)
    masked, entities = ner_layer.apply_ner_layer(text)

    assert len(window_sizes) > 2 and max(window_sizes) <= 16          # 여러 창으로 나뉘고 창 크기를 넘지 않음
    assert [text[s:e] for _, s, e in token_labels] == words           # 모든 단어가 빠짐·중복 없이 한 번씩
    assert [e.original for e in entities] == ["홍길동", "이순신", "강감찬"]
    assert masked.count("[이름]") == 3 and "강감찬" not in masked
