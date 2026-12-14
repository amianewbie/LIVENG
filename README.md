# LIVENG AI Server

영어 회화 학습을 위한 AI 서버입니다. 장면에 맞는 대화 주제를 추천하고, 자유 회화나 주제별 역할극을 음성으로 진행합니다.

## 주요 기능

- 장소와 사물 정보를 바탕으로 영어 회화 주제 추천
- 음성 입력을 이용한 자유 회화 및 주제별 역할극
- 대화 응답의 음성 합성
- STT 결과와 문장별 텍스트·음성을 전달하는 SSE 스트리밍
- 세션 기록은 저장하지 않으며, 대화 이력은 요청마다 백엔드가 전달

## 주요 API

| 엔드포인트 | 기능 |
| --- | --- |
| `POST /ai/topics` | 장면 정보로 회화 주제 추천 |
| `POST /ai/converse` | 음성 대화 후 텍스트와 음성 응답 반환 |
| `POST /ai/converse/stream` | STT 결과와 문장별 텍스트·음성을 SSE로 반환 |

대화 모드는 `free`(자유 회화)와 `topic`(선택 주제 역할극)을 지원합니다. 상세 요청 형식과 응답 예시는 [AI_API.md](AI_API.md)를 참고하세요.

## 주요 파일

- `AI_API.md` — API 요청·응답 형식과 백엔드 연동 안내
- `ai_tasks.py` — 주제 추천·역할극 프롬프트, 생성 설정 및 메시지 구성
- `llm_prompts.py` — 자유 회화와 세션 종료 프롬프트
- `ollama_llm_test.py` — Ollama를 이용한 주제별 텍스트 대화 테스트

## 텍스트 대화 테스트

Ollama를 실행하고 `liveng-qwen` 모델을 사용할 수 있는 상태에서 실행합니다.

```bash
python -X utf8 ollama_llm_test.py
