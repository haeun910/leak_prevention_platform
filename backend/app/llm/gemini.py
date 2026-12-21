from typing import Dict, List

from app.core.config import settings
from app.llm.base import BaseLLM


class GeminiLLM(BaseLLM):
    def __init__(self):
        self.model_name = settings.GEMINI_MODEL

    async def chat(self, messages: List[Dict[str, str]]) -> str:
        if not settings.GEMINI_API_KEY:
            raise RuntimeError("GEMINI_API_KEY가 설정되지 않았습니다. backend/.env를 확인해 주세요.")
        import google.generativeai as genai

        genai.configure(api_key=settings.GEMINI_API_KEY)
        model = genai.GenerativeModel(self.model_name)
        prompt = messages[-1]["content"]
        # 동기 호출(generate_content)은 응답을 기다리는 동안 서버의 다른 요청까지 멈추므로 비동기 호출을 사용
        response = await model.generate_content_async(prompt)
        return response.text

    def get_provider_name(self) -> str:
        return "gemini"


def get_gemini_llm() -> GeminiLLM:
    return GeminiLLM()
