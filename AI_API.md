# LIVENG AI 서버 연동

Qwen 모델 하나를 공유하며 AI 서버가 엔드포인트와 `mode`에 따라 시스템 프롬프트를 선택합니다.
백엔드는 시스템 프롬프트를 보내지 않고 아래의 데이터만 전송합니다.

| 요청 | 작업 | 생성 설정 | 음성 합성 |
| --- | --- | --- | --- |
| `POST /ai/topics` | 추천 주제 생성 | 최대 3072 토큰, 샘플링 끔 | 없음 |
| `POST /ai/converse`, `mode=free` | 자유 대화 | 최대 128 토큰, temperature 0.7 | 있음 |
| `POST /ai/converse`, `mode=topic` | 선택 주제 역할극 | 최대 128 토큰, temperature 0.7 | 있음 |

추천/역할극 프롬프트·스키마·생성 설정은 `ai_tasks.py`에 있습니다. 자유 대화 프롬프트와
세션 마무리 지시는 `llm_prompts.py`에서 서버와 텍스트 테스트 도구가 함께 가져옵니다.
피드백 기능은 포함하지 않습니다.

## 추천 주제 생성

`Content-Type: application/json`으로 요청합니다.

```json
{
  "scene_id": "scene_001",
  "place": "cafe",
  "objects": ["cup", "table", "chair"],
  "max_topics": 10
}
```

`place`는 필수입니다. `objects` 기본값은 빈 목록, `max_topics` 기본값은 10이며
상한을 1~10으로 지정할 수 있습니다. 필수적이거나 매우 자주 사용하는 주제를 상한 내에서
모두 선정하도록 요청하며, 불필요한 주제로 개수를 채우지 않습니다. 실제 개수는 1~상한 사이입니다.
`scene_id`는 선택이며 그대로 반환합니다. 기존 `topic_count` 필드는 `max_topics`로 변경됐습니다.

응답 구조 예시 (`max_topics=1`인 경우):

```json
{
  "scene_id": "scene_001",
  "topics": [
    {
      "topic_id": "cafe_order",
      "title_ko": "음료 주문하기",
      "title_en": "Ordering a drink",
      "user_role": "customer",
      "ai_role": "barista",
      "goal": "Order a drink and choose its size and temperature."
    }
  ]
}
```

필드·개수·ID 중복을 검증합니다. 잘못된 모델 출력은 한 번 재생성하며,
두 번 모두 실패하면 HTTP 502를 반환합니다. 잘못된 요청은 HTTP 422입니다.
문법적으로 올바른 JSON이라고 주제의 교육적 적합성까지 보장되는 것은 아닙니다.
STT와 TTS는 실행하지 않습니다.

## 음성 대화

`multipart/form-data`로 요청합니다. 기존 필드와 응답 구조를 유지합니다.

| 필드 | 설명 |
| --- | --- |
| `audio` | 음성 파일. 일반 대화에서는 필수 |
| `history_json` | `user`/`assistant` 메시지 목록을 JSON 문자열로 전달. 기본 `[]` |
| `is_closing` | 기본 `false`. 백엔드가 5분 종료 시 `true`로 보내면 `free`와 `topic` 모두 같은 `CLOSING_PROMPT`로 마무리하며, 종료 응답에는 음성이 필요 없음. 5분 측정은 백엔드 담당 |
| `is_opening` | 기본 `false`. 새 세션에서 `true`로 보내면 음성 입력 없이 첫 발화를 반환. `free`는 공통 인사, `topic`은 해당 주제의 첫 발화를 사용. 음성이 함께 있으면 사용자 발화에 우선 응답 |
| `mode` | `free` 또는 `topic`. 기본 `free` |
| `context_json` | 선택. `free` 모드에서만 비전모델의 장면 정보를 관련 발화에 활용하고, `topic` 모드에서는 무시 |
| `topic_id` | 선택한 주제 ID. AI 서버에 역할 설정이 있는 주제는 이 ID만으로 역할과 목표를 결정 |
| `topic_json` | 선택한 주제 객체 전체의 JSON 문자열. 서버에 ID별 역할 설정이 없는 주제에서 전달. `free`에서는 보내지 않음 |

### 자유 회화 및 추천 주제 회화 STT 우선 스트리밍

`POST /ai/converse/stream`은 `mode=free`와 `mode=topic`을 모두 지원합니다. 요청은 `multipart/form-data`이며 필수 `audio`, 기본 `[]`인 `history_json`, `mode`를 받습니다. `free`에서는 선택적으로 `context_json`을 받고, `topic`에서는 선택된 주제에 따라 `topic_id` 또는 `topic_json`을 받습니다. 서버에 해당 주제의 역할 지침이 등록되어 있으면 `topic_id`만으로 충분하고, 지침이 없는 주제는 `topic_json`으로 역할·목표를 전달해야 합니다. 두 값을 함께 보낼 경우 ID가 일치해야 합니다. 응답은 SSE(`text/event-stream`)이며 각 이벤트는 `event:` 이름과 JSON `data`를 가집니다. JSON에도 같은 `type`이 포함됩니다.

1. `user_transcript`: STT가 끝난 최종 인식 문장 (`{"type":"user_transcript","user_text":"..."}`). STT 완료 직후 LLM 생성을 백그라운드에서 시작하며, 스트림에서는 이 이벤트를 먼저 전달합니다.
2. `assistant_sentence_text`: 문장 생성이 끝나면 해당 문장 텍스트를 바로 전달합니다 (`sentence_index`, `text`).
3. `assistant_sentence_audio`: 해당 문장의 TTS가 준비되면 독립 WAV 오디오를 전달합니다 (`sentence_index`, `audio_base64`, `format: "wav"`, `sample_rate: 24000`). 텍스트 이벤트와 같은 `sentence_index`를 사용합니다.
4. `turn_completed`: 모든 문장 이벤트 전송 후 턴 완료와 누적된 최종 `ai_text`를 전달합니다 (`ai_text`, `is_closing: false`).

STT 결과가 비어 있으면 `error` 이벤트 (`{"type":"error","error":"음성을 인식하지 못했습니다."}`)를 보내고 종료합니다. LLM/TTS 오류도 `error` 이벤트로 전달됩니다. 클라이언트 연결이 끊기면 LLM 생성 중단을 요청하고, 진행 중인 TTS가 끝난 뒤 추론 스레드와 잠금을 정리합니다. 기존 `/ai/converse` 동기 JSON 엔드포인트는 그대로 유지됩니다.

`/ai/topics`는 장소 정보를 사용해 추천 주제를 만듭니다. `/ai/converse`와 `/ai/converse/stream`의 `topic` 모드는 가상 학습 상황이므로 장면 정보를 사용하지 않고, `free` 모드는 사용자가 관련 내용을 언급할 때 장면 정보를 참고합니다.
카페의 네 주제 ID(`cafe_order`, `cafe_customization`, `cafe_dine_in_or_takeout`,
`cafe_payment`)는 AI 서버가 역할과 대화 목표를 가지고 있으므로, 백엔드는 `topic_id`만 보내면 됩니다.
다른 ID는 아직 서버에 역할 설정이 없으므로 백엔드가 저장한 주제 객체를 `topic_json`으로 보내야 합니다.
세션 시작 시 백엔드는 `is_opening=true`로 첫 발화를 요청합니다. 자유 모드는
`ai_tasks.py`의 `OPENING_TEXTS`에서 공통 인사 하나를 선택합니다. 주제 모드는 `topic_id`
에 대응하는 `TOPIC_OPENING_TEXTS`의 준비된 문장 중 하나를 선택합니다. 두 경우 모두 LLM
추론 없이 선택한 영어 문장을 TTS로 합성해 `ai_text`와 `audio_base64`로 함께 반환합니다.
주제별 첫 발화는 선택된 역할극 상황으로 바로 시작하며, 주제 선택 전에 전송하지 않습니다.

- Hi! What would you like to talk about today?
- Hello! What's on your mind today?
- Hey! What shall we talk about today?
- Hi there! Ready for a little English conversation?
- Hello! Shall we practice some English together?

선택 결과는 `ai_text`와 합성 음성에 동일하게 적용됩니다. 세션 간 같은 문구가 다시 선택될 수 있습니다.

첫 인사 요청 예시 (폼 데이터, `audio` 없음):

```python
opening_data = {"mode": "free", "is_opening": "true", "history_json": "[]"}
# 카페의 서버 설정 ID를 선택한 경우 topic_json 없이 topic_id를 보냅니다.
# opening_data.update(
#     mode="topic",
#     topic_id="cafe_order",
# )
response = client.post(f"{AI_URL}/ai/converse", data=opening_data)
response.raise_for_status()
opening = response.json()
```

`is_opening`과 `is_closing`을 동시에 켜거나, 기록이 있는 세션에서 음성 없이 첫 발화를
다시 요청하면 HTTP 422입니다. 첫 인사의 응답 구조는 기존 회화 응답과 같고 `user_text`는 빈 문자열입니다.

### 사용자가 먼저 말하거나 인사를 중단한 경우

- 첫 인사 요청 전에 사용자가 말했으면 인사 요청을 생략하고 음성을 `/ai/converse`로 보냅니다.
  `is_opening=true`가 함께 전달되어도 음성이 있으면 STT 후 사용자 발화에 응답합니다.
- 인사 생성 중이거나 재생 중에 사용자가 말하면 앱은 인사 오디오를 중단하고 사용자 음성을 전송합니다.
  서버는 빈 기록이나 인사 기록이 있는 경우 모두 정상적으로 사용자 발화에 응답합니다.
- STT 결과가 비어 있으면 기존 음성 인식 오류를 반환하며 인사를 다시 시작하지 않습니다.
- 백엔드/앱은 요청별 ID 또는 세션 내 순번으로 응답을 연결해야 합니다. 사용자 발화가 시작되면
  진행 중인 인사 요청을 오래된 요청으로 표시하고, 뒤늦게 도착한 인사 응답을 재생하거나 기록하지 않습니다.
- 첫 인사가 끝까지 재생된 경우에만 전체 인사를 `assistant` 기록으로 확정합니다.
  재생 전 취소되었거나 중단된 경우 전체 인사를 들었다고 기록하지 말고, 정확한 재생 구간을
  알 수 없다면 해당 인사를 회화 기록에서 생략합니다. 새 사용자 발화는 별도로 기록합니다.
- 이 AI 서버는 오디오 파일을 반환하는 역할입니다. 앱의 발화 감지, 재생 중단, 오래된 응답 무시는
  별도 백엔드/앱에서 구현해야 합니다. 서버가 실행 중인 TTS/GPU 연산을 선점 취소하지는 않습니다.
  모델 잠금을 사용하므로 사용자 음성 요청이 이미 실행 중인 합성의 완료를 잠시 기다릴 수 있습니다.
- 세션 상태와 시작 요청 중복 방지는 백엔드가 관리합니다. AI 서버는 재생 여부를 알 수 없습니다.

백엔드 호출 예시:

```python
import json
import httpx

AI_URL = "http://127.0.0.1:8000"  # 실제 AI 서버 주소로 변경
scene = {
    "scene_id": "scene_001",
    "place": "cafe",
    "objects": ["cup", "table", "chair"],
}

with httpx.Client(timeout=120) as client:
    response = client.post(
        f"{AI_URL}/ai/topics", json={**scene, "max_topics": 10},
    )
    response.raise_for_status()
    topics = response.json()["topics"]

    # 카페 네 ID는 AI 서버가 역할과 목표를 결정하므로 ID만 보냅니다.
    selected_topic_id = "cafe_order"
    history = []

    with open("sample.wav", "rb") as audio:
        response = client.post(
            f"{AI_URL}/ai/converse",
            files={"audio": ("sample.wav", audio, "audio/wav")},
            data={
                "mode": "topic",
                "topic_id": selected_topic_id,
                "history_json": json.dumps(history, ensure_ascii=False),
            },
        )
    response.raise_for_status()
    result = response.json()
```

자유 대화는 위 요청에서 `mode`를 `free`로 바꾸고 `topic_id`와 `topic_json`을 제외합니다.

응답 필드는 `user_text`, `ai_text`, `audio_base64`, `is_closing`입니다.
`audio_base64`는 24kHz WAV 파일의 Base64 표현입니다.
음성 인식 결과가 비어 있으면 기존과 동일하게 `{"error": "음성을 인식하지 못했습니다."}`를 반환합니다.
음성 없는 마무리의 `user_text`는 빈 문자열입니다.

## 세션 관리와 실행 방식

- 백엔드가 공간 정보·추천 목록·선택 주제·대화 기록을 세션별로 저장합니다.
- 각 대화 요청에 해당 세션의 컨텍스트와 기록을 다시 전달합니다. AI 서버에는 세션 저장 기능이 없습니다.
- 정상 응답의 `user_text`와 `ai_text`를 각각 `user`/`assistant` 메시지로 저장합니다. 빈 사용자 발화는 기록에 추가하지 않습니다.
- 새 사진의 결과와 이전 사진의 결과를 `scene_id`로 구분합니다. 주제 ID는 해당 추천 목록 안에서만 고유합니다.
- 서버 내부 잠금으로 요청별 STT/LLM/TTS 실행을 직렬화합니다. 우선순위 큐나 동시 배치 추론은 구현하지 않았습니다.
- 모델 중복 로딩을 피하려면 현재 구조에서는 서버 워커 하나로 실행합니다.
- 기존 `/ai/converse`는 전체 생성 후 JSON으로 반환합니다. `/ai/converse/stream`은 자유 회화와 추천 주제 회화 모두 STT 결과 및 문장별 답변 텍스트·WAV를 SSE로 순차 반환합니다.

## 검증

### 직접 입력하는 Qwen 텍스트 테스트

프로젝트 폴더에서 실행:

```powershell
.\venv\Scripts\python.exe -X utf8 .\llm_playground.py
```

- `1`: 자유 대화. 공간은 선택 입력하고 사용자 문장을 직접 입력합니다.
- `2`: 추천 주제 생성만. 공간(예: `cafe`)과 선택적으로 사물(예: `cup, table`)을
  입력하면 추천 주제를 최대 10개까지 원본 JSON으로 출력합니다.
- `3`: 공간 입력 → 추천 주제 최대 10개 생성 → 번호로 선택 → 해당 주제로 텍스트 대화.
- 대화 중 `/back`은 메뉴로 이동, `/close`는 LLM 마무리 응답 후 메뉴 이동,
  `/prompt`는 해당 세션에 적용되는 시스템 프롬프트 표시입니다. 메뉴에서 `0`으로 종료합니다.
- 첫 인사는 사전 저장 문구이며 LLM 평가 대상이 아닙니다. 사용자 선발화 또는
  첫 인사 중단 상황은 `--skip-opening` 옵션으로 테스트합니다.

```powershell
.\venv\Scripts\python.exe -X utf8 .\llm_playground.py --skip-opening
```

테스트 도구는 서버를 호출하지 않고 Qwen2.5-3B-Instruct만 CUDA/4-bit로 로드합니다.
STT/TTS 및 FastAPI 서버 모듈을 불러오지 않습니다. 최초 생성 시 한 번 로드하고
메뉴 전환 시 재사용합니다. 실행에는 서버와 같은 Qwen/CUDA 환경이 필요하며,
모델 캐시가 없으면 최초 로딩 시 다운로드가 발생할 수 있습니다.
이미 통합 AI 서버가 실행 중이면 Qwen이 별도로 로드되므로 GPU 메모리를 함께 사용합니다.

모든 요청은 실제 서버와 같은 메시지 구성 함수와 작업별 생성 설정을 사용합니다.
프롬프트 수정 후 도구를 재시작하면 수정된 내용을 읽습니다.
자유 대화 기본 지시는 `llm_prompts.py`, 추천/역할극 지시는 `ai_tasks.py`에서 수정하세요.

**평가를 위해 자동 교정·재시도·JSON 복구·응답 필터링을 하지 않습니다.** 추천 JSON의
검사 결과만 표시하고 첫 출력을 그대로 저장합니다. JSON 검증이 실패하면 주제를 임의로
고쳐 역할극을 시작하지 않고 메뉴로 돌아갑니다. 운영 `/ai/topics`의 1회 재시도와 다른 점입니다.
회화는 샘플링을 사용하므로 같은 입력도 응답이 달라질 수 있습니다.

`llm_playground_outputs/`에 실행별 JSON을 저장합니다. 실제 시스템 프롬프트를 포함한
각 요청의 전체 메시지, 생성 설정, 원본 응답, 생성 시간(모델 로딩 제외), 토큰 수,
선택 주제와 대화 기록을 확인할 수 있습니다. `--output-dir`로 저장 위치를 변경할 수 있습니다.

확인할 예:

- `cafe`, `hospital`, `office` 등에서 주제가 실제 상황에 맞고 서로 다른가?
- 주문한 음료·크기를 다음 턴에 기억하고 이미 답한 질문을 반복하지 않는가?
- `How do I say ... in English?`에 잠깐 도움을 준 뒤 역할극으로 돌아오는가?
- 짧거나 문법이 틀린 입력에도 자연스럽게 응답하며, 역할과 A2~B1 난이도를 유지하는가?
- `That's all, thank you.`라고 했을 때 불필요한 질문을 이어가지 않는가?

### 자동 검사

```powershell
.\venv\Scripts\python.exe -m unittest test_ai_api test_llm_playground -v
```

테스트는 실제 FastAPI 요청 검증과 오디오 인코딩을 실행하고 GPU 모델은 대체합니다.
실제 Qwen 추천 품질, 역할극의 여러 턴 일관성, STT/TTS 추론 및 GPU 지연 시간은 별도로 확인해야 합니다.


## Topic IDs and backend integration

The IDs below are accepted by `/ai/converse` in `mode=topic` and match keys in `ai_tasks.py`'s `TOPIC_SYSTEM_PROMPTS`. The AI server has topic-specific role and learning-expression instructions for the four cafe topics and the three park topics `park_weather_and_atmosphere`, `park_picnic_and_relaxing`, and `park_with_pets_and_children`; the backend can select these topics by sending only `topic_id`. Other IDs still need the selected topic object in `topic_json` until their ID-specific instructions are added. The backend remains responsible for storing and selecting place-specific recommendation lists.

- `cafe`: `cafe_order`, `cafe_customization`, `cafe_dine_in_or_takeout`, `cafe_payment`
- `restaurant`: `restaurant_reservation`, `restaurant_order`, `restaurant_menu_customization`, `restaurant_request_during_meal`, `restaurant_payment`
- `office`: `office_small_talk`, `office_meeting`, `office_progress_update`, `office_requests_and_scheduling`, `office_apology_refusal_problem_solving`
- `classroom`: `classroom_answer_teacher`, `classroom_ask_question`, `classroom_discussion`, `classroom_presentation`
- `park`: `park_walking`, `park_weather_and_atmosphere`, `park_picnic_and_relaxing`, `park_with_pets_and_children`
- `street`: `street_ask_directions`, `street_ask_transportation`, `street_run_into_someone`
- `kitchen`: `kitchen_prepare_ingredients`, `kitchen_cooking`, `kitchen_find_utensils`, `kitchen_clean_up`, `kitchen_set_the_table`, `kitchen_taste_and_adjust`, `kitchen_offer_and_pass_food`, `kitchen_finish_meal`
- `living_room`: `living_room_watch_tv`, `living_room_choose_streaming`, `living_room_play_music`, `living_room_use_appliances`, `living_room_tidy_up`
- `bedroom`: `bedroom_wake_up`, `bedroom_choose_clothes`, `bedroom_prepare_for_sleep`, `bedroom_sleep_habits`
- `beach`: `beach_find_a_spot`, `beach_weather_and_sea_conditions`, `beach_sunscreen_and_tanning`, `beach_activities`, `beach_swimming`
- `airport`: `airport_check_in`, `airport_immigration`, `airport_find_gate`
- `zoo`: `zoo_ticket_office`, `zoo_view_animals`, `zoo_follow_rules`, `zoo_gift_shop`
- `bathroom`: `bathroom_shower_and_wash_hair`, `bathroom_brush_teeth`, `bathroom_clean_up_after_use`, `bathroom_report_condition`
- `library`: `library_register_membership`, `library_find_book`, `library_borrow_book`, `library_return_book`

For `mode=topic`, `/ai/converse` requires either a configured `topic_id` or `topic_json`; it ignores `context_json` because the lesson is a fictional practice situation. The four cafe IDs and the three park topic IDs have topic-specific instructions in `TOPIC_SYSTEM_PROMPTS`, so the server can use these IDs without `topic_json`. For other IDs, send a topic object containing `topic_id`, `title_ko`, `title_en`, `user_role`, `ai_role`, and `goal`; `topic_id` may also be sent separately and must match. The shared role-play prompt applies to all topic conversations, while topic-specific learning instructions are currently available for the four cafe topics and the three park topics.

The AI server does not persist `session_id` or conversation history. The backend owns the session ID, selected topic ID, and history, and sends the selected topic fields (`topic_id` for cafe topics and the three configured park topics, or `topic_json` for other topics) and `history_json` again on each turn, along with `audio` for user speech. In `free` mode it can also send `context_json` for relevant scene-aware replies. The AI server returns a result for each request; no separate session-creation API is needed.

Example topic request fields:

```python
data = {
    "mode": "topic",
    "topic_id": "cafe_order",
    "history_json": json.dumps(history, ensure_ascii=False),
}
response = client.post(f"{AI_URL}/ai/converse", data=data, files={"audio": audio_file})
```
