from llm_prompts import SYSTEM_PROMPT, CLOSING_PROMPT
import base64
import json
import re
import shutil
from queue import Empty, Full, Queue
from random import choice
from contextlib import closing
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from typing import Literal

import numpy as np
import soundfile as sf
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from faster_whisper import WhisperModel
import httpx
from pydantic import TypeAdapter, ValidationError
from starlette.responses import StreamingResponse
from ai_tasks import (
    GENERATION_SETTINGS, OPENING_TEXTS, TOPIC_OPENING_TEXTS, HistoryMessage, SceneContext, TopicConfig,
    TOPIC_SYSTEM_PROMPTS, TopicsRequest, TopicsResponse, build_conversation_messages,
    build_topics_messages, is_valid_closing_response, validate_topics,
)
from tts_runtime import SAMPLE_RATE, load_tts_engine, synthesize_sentence as synthesize_onnx_sentence

# ==========================================
# 1. 서버 초기화 및 모델 로드
# ==========================================
app = FastAPI(title="Voice AI Inference Server")
# 동기 엔드포인트는 FastAPI 작업 스레드에서 실행됩니다.
# STT/LLM/TTS를 공유하므로 초기 구현에서는 요청별 추론을 직렬화합니다.
inference_lock = Lock()
history_adapter = TypeAdapter(list[HistoryMessage])

CLOSING_FALLBACKS = (
    "Thanks for sharing that with me. Goodbye, and it was nice talking with you.",
    "I enjoyed hearing your thoughts today. Take care, and goodbye.",
    "That was a lovely conversation. Goodbye, and have a good day.",
    "Thank you for telling me about that. Goodbye, and take care.",
    "It was nice hearing about your day. Goodbye, and take care.",
    "Thanks for practicing English with me. Goodbye, and have a nice day.",
    "I appreciate you sharing that with me. Goodbye, and enjoy the rest of your day.",
    "Thanks for talking with me today. Goodbye, and take care.",
)

print("=== AI 추론 전용 서버 초기화 중 ===")
stt_model = WhisperModel(
    "large-v3-turbo",
    device="cuda",
    compute_type="float16",
)

OLLAMA_MODEL = "liveng-qwen"
ollama_client = httpx.Client(
    base_url="http://127.0.0.1:11434",
    timeout=httpx.Timeout(connect=5.0, read=120.0, write=30.0, pool=5.0),
)
ollama_stream_lock = Lock()
active_ollama_streams = {}

tts_pipeline = load_tts_engine()
print(f"STT/TTS loaded; LLM endpoint: Ollama model {OLLAMA_MODEL}\n")


# ==========================================
# 2. 핵심 AI 파이프라인 함수
# ==========================================
def transcribe_audio(audio_path: Path) -> str:
    segments, _ = stt_model.transcribe(
        str(audio_path),
        vad_filter=True,
        language="en",
        beam_size=1
    )
    return " ".join(segment.text for segment in segments).strip()


def generate_text_chunks(prompt_messages, task, cancellation_event=None):
    """Read Ollama continuously in a worker and yield queued text chunks."""
    if task not in GENERATION_SETTINGS:
        raise ValueError(f"Unsupported LLM task: {task}")

    settings = GENERATION_SETTINGS[task]
    do_sample = settings.get("do_sample", True)
    options = {
        "num_ctx": 2048,
        "num_predict": settings.get("max_new_tokens", 128),
        "temperature": settings.get("temperature", 0.7) if do_sample else 0.0,
        "top_p": settings.get("top_p", 1.0),
    }
    payload = {
        "model": OLLAMA_MODEL,
        "messages": prompt_messages,
        "stream": True,
        "keep_alive": -1,
        "options": options,
    }

    stream_cancellation = cancellation_event or Event()
    if stream_cancellation.is_set():
        return

    token_queue = Queue(maxsize=64)
    stream_finished = object()
    errors = []

    def queue_item(item):
        while not stream_cancellation.is_set():
            try:
                token_queue.put(item, timeout=0.1)
                return True
            except Full:
                continue
        return False

    def read_ollama_stream():
        try:
            with ollama_client.stream("POST", "/api/chat", json=payload) as response:
                with ollama_stream_lock:
                    active_ollama_streams[stream_cancellation] = response
                if stream_cancellation.is_set():
                    response.close()
                    return

                response.raise_for_status()
                for line in response.iter_lines():
                    if stream_cancellation.is_set():
                        break
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise RuntimeError(
                            "Ollama returned invalid JSON in its stream."
                        ) from exc

                    content = chunk.get("message", {}).get("content", "")
                    if content and not queue_item(content):
                        break
                    if chunk.get("done"):
                        break
        except Exception as exc:
            if not stream_cancellation.is_set():
                errors.append(exc)
        finally:
            with ollama_stream_lock:
                active_ollama_streams.pop(stream_cancellation, None)
            if not stream_cancellation.is_set():
                queue_item(stream_finished)

    reader_thread = Thread(
        target=read_ollama_stream,
        name="ollama_stream_reader",
        daemon=True,
    )
    reader_thread.start()

    try:
        while not stream_cancellation.is_set():
            try:
                item = token_queue.get(timeout=0.1)
            except Empty:
                if not reader_thread.is_alive():
                    break
                continue

            if item is stream_finished:
                break
            yield item

        if errors and not stream_cancellation.is_set():
            exc = errors[0]
            if isinstance(exc, httpx.HTTPError):
                raise RuntimeError(
                    "Ollama request failed. Check that the Ollama service is running "
                    "and the liveng-qwen model is available."
                ) from exc
            raise exc
    finally:
        if reader_thread.is_alive():
            stream_cancellation.set()
            cancel_ollama_generation(stream_cancellation)
        reader_thread.join()


def cancel_ollama_generation(cancellation_event):
    """Close an active Ollama stream when the client disconnects."""
    with ollama_stream_lock:
        response = active_ollama_streams.get(cancellation_event)
    if response is not None:
        response.close()


def generate_answer(prompt_messages, task):
    """추천 주제 등 텍스트 전용 작업. 음성 합성을 수행하지 않습니다."""
    with closing(generate_text_chunks(prompt_messages, task)) as chunks:
        return "".join(chunks).strip()


def synthesize_sentence(sentence):
    return synthesize_onnx_sentence(tts_pipeline, sentence)


def generate_spoken_answer(prompt_messages, mode):
    """회화에만 문장 단위 TTS를 연결합니다. 기존 내부 스트리밍 동작을 유지합니다."""
    answer_parts = []
    tts_buffer = ""
    audio_chunks = []
    sentence_delimiters = (".", "!", "?", "\n")

    with closing(generate_text_chunks(prompt_messages, mode)) as chunks:
        for new_token in chunks:
            answer_parts.append(new_token)
            tts_buffer += new_token
            if tts_buffer.rstrip().endswith(sentence_delimiters):
                sentence = tts_buffer.strip()
                if sentence:
                    audio_chunks.extend(synthesize_sentence(sentence))
                tts_buffer = ""

    # 잔여 버퍼 처리
    if tts_buffer.strip():
        audio_chunks.extend(synthesize_sentence(tts_buffer.strip()))

    return "".join(answer_parts).strip(), audio_chunks


def encode_audio(audio_chunks):
    if not audio_chunks:
        raise HTTPException(status_code=500, detail="음성이 생성되지 않았습니다.")
    with BytesIO() as buffer:
        sf.write(buffer, np.concatenate(audio_chunks), SAMPLE_RATE, format="WAV")
        return base64.b64encode(buffer.getvalue()).decode("utf-8")


# ==========================================
# 3. AI 연산 전용 API 엔드포인트
# ==========================================
@app.post("/ai/topics", response_model=TopicsResponse)
def topics(request: TopicsRequest):
    """비전 컨텍스트로 추천 주제를 생성합니다. STT/TTS는 실행하지 않습니다."""
    messages = build_topics_messages(request)
    with inference_lock:
        for attempt in range(2):
            text = generate_answer(messages, "topics")
            try:
                result = validate_topics(text, request.max_topics)
                return TopicsResponse(scene_id=request.scene_id, topics=result.topics)
            except (ValidationError, ValueError):
                if attempt == 0:
                    messages[0]["content"] += (
                        "\nThe previous attempt failed JSON/schema validation. "
                        "Generate a fresh JSON object with all required fields, "
                        "unique topic_id values, and between 1 and max_topics topics. "
                        "Include only essential or very frequent topics; do not pad the list."
                    )
    raise HTTPException(status_code=502, detail="추천 주제 형식 검증에 실패했습니다. 다시 요청해주세요.")


@app.post("/ai/converse")
def converse(
    audio: UploadFile | None = File(None),
    is_closing: bool = Form(False),  # 백엔드가 5분 초과 여부를 알려줌
    history_json: str = Form("[]"),  # 백엔드가 DB에서 꺼내서 보내주는 대화 기록
    mode: Literal["free", "topic"] = Form("free"),
    context_json: str | None = Form(None),
    topic_id: str | None = Form(None),
    topic_json: str | None = Form(None),
    is_opening: bool = Form(False),
):
    """
    메인 백엔드 서버가 호출할 AI 추론 전용 API.
    일반 대화는 audio 필수. is_opening=True이면 첫 발화, is_closing=True이면 마무리.
    is_opening=True여도 audio가 있으면 인사 대신 사용자 발화에 응답합니다.
    음성 없는 응답의 user_text는 빈 문자열이며 대화기록에 추가하지 않음.
    시간 측정과 세션 종료는 백엔드가 담당함.
    """
    if is_opening and is_closing:
        raise HTTPException(status_code=422, detail="시작과 종료를 동시에 요청할 수 없습니다.")
    if audio is None and not is_closing and not is_opening:
        raise HTTPException(status_code=422, detail="일반 대화 요청에는 audio가 필요합니다.")

    # 잘못된 요청에는 STT/LLM을 실행하지 않습니다. 시스템 역할은 서버만 설정합니다.
    try:
        history = history_adapter.validate_json(history_json)
        if is_opening and audio is None and history:
            raise ValueError("첫 인사는 대화 기록이 없는 새 세션에서만 요청할 수 있습니다.")
        # Free conversation may use scene context when relevant. Topic role-play
        # is a fictional lesson and intentionally ignores vision scene data.
        scene = (
            SceneContext.model_validate_json(context_json)
            if mode == "free" and context_json is not None else None
        )
        topic = TopicConfig.model_validate_json(topic_json) if topic_json is not None else None
        if topic is not None and topic_id is not None and topic.topic_id != topic_id:
            raise ValueError("topic_id와 topic_json의 ID가 일치하지 않습니다.")
        selected_topic_id = topic_id or (topic.topic_id if topic is not None else None)
        topic_prompt = ""
        if mode == "topic" and selected_topic_id is not None:
            if selected_topic_id not in TOPIC_SYSTEM_PROMPTS:
                raise HTTPException(status_code=404, detail="등록되지 않은 topic_id입니다.")
            topic_prompt = TOPIC_SYSTEM_PROMPTS[selected_topic_id]
            if topic is None and not topic_prompt.strip():
                raise ValueError("이 topic_id에는 아직 역할 지침이 없어 topic_json이 필요합니다.")
        build_conversation_messages(
            mode, scene, topic, history, "", is_closing, SYSTEM_PROMPT, CLOSING_PROMPT,
            selected_topic_id, topic_prompt,
        )
    except (ValidationError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    with inference_lock:
        return run_conversation(
            audio, is_closing, history, mode, scene, topic, is_opening,
            selected_topic_id, topic_prompt,
        )


def sse_event(event_name: str, payload: dict) -> str:
    event_payload = {"type": event_name, **payload}
    return (
        f"event: {event_name}\n"
        f"data: {json.dumps(event_payload, ensure_ascii=False)}\n\n"
    )


@app.post("/ai/converse/stream")
def converse_stream(
    audio: UploadFile = File(...),
    history_json: str = Form("[]"),
    context_json: str | None = Form(None),
    mode: Literal["free", "topic"] = Form("free"),
    topic_id: str | None = Form(None),
    topic_json: str | None = Form(None),
):
    """Stream STT and sentence-level assistant text/audio for either mode."""
    try:
        history = history_adapter.validate_json(history_json)
        scene = (
            SceneContext.model_validate_json(context_json)
            if mode == "free" and context_json is not None else None
        )
        topic = TopicConfig.model_validate_json(topic_json) if topic_json is not None else None
        if topic is not None and topic_id is not None and topic.topic_id != topic_id:
            raise ValueError("topic_id와 topic_json의 ID가 일치하지 않습니다.")
        selected_topic_id = topic_id or (topic.topic_id if topic is not None else None)
        topic_prompt = ""
        if mode == "topic" and selected_topic_id is not None:
            if selected_topic_id not in TOPIC_SYSTEM_PROMPTS:
                raise HTTPException(status_code=404, detail="등록되지 않은 topic_id입니다.")
            topic_prompt = TOPIC_SYSTEM_PROMPTS[selected_topic_id]
            if topic is None and not topic_prompt.strip():
                raise ValueError("이 topic_id에는 아직 역할 지침이 없어 topic_json이 필요합니다.")
        # Validate prompt inputs before starting expensive inference.
        build_conversation_messages(
            mode, scene, topic, history, "", False, SYSTEM_PROMPT, CLOSING_PROMPT,
            selected_topic_id, topic_prompt,
        )
    except (ValidationError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    # The request body can be closed once the StreamingResponse starts, so keep
    # the uploaded audio available to the response generator as bytes.
    audio_bytes = audio.file.read()
    if not audio_bytes:
        raise HTTPException(status_code=422, detail="음성 파일이 비어 있습니다.")

    return StreamingResponse(
        stream_conversation(
            audio_bytes, history, mode, scene, topic, selected_topic_id, topic_prompt,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )


def stream_conversation(audio_bytes, history, mode, scene, topic, topic_id, topic_prompt):
    """Emit STT immediately, then stream each completed sentence and its audio."""
    try:
        with inference_lock:
            with TemporaryDirectory(prefix="liveng_stream_") as temp_dir:
                temp_audio_path = Path(temp_dir) / "input.wav"
                temp_audio_path.write_bytes(audio_bytes)
                user_text = transcribe_audio(temp_audio_path)

        if not user_text:
            yield sse_event("error", {"error": "음성을 인식하지 못했습니다."})
            return

        event_queue = Queue()
        cancellation_event = Event()
        generation_thread = Thread(
            target=stream_assistant_response,
            args=(
                user_text, history, mode, scene, topic, topic_id, topic_prompt,
                event_queue, cancellation_event,
            ),
            name="free_sentence_stream",
            daemon=True,
        )
        generation_thread.start()

        try:
            # Model generation runs in parallel; the SSE order remains stable.
            yield sse_event("user_transcript", {"user_text": user_text})
            while True:
                item = event_queue.get()
                if item is None:
                    break
                event_name, payload = item
                yield sse_event(event_name, payload)
                if event_name in {"turn_completed", "error"}:
                    break
        finally:
            cancellation_event.set()
            cancel_ollama_generation(cancellation_event)
            generation_thread.join()
    except Exception:
        print("[AI stream] 자유 회화 스트림 처리에 실패했습니다.", flush=True)
        yield sse_event("error", {"error": "AI 응답 생성에 실패했습니다."})


SENTENCE_ENDINGS = re.compile(r"[.!?](?:[\"'’”)]*)?(?=\s|$)")
SENTENCE_ABBREVIATIONS = re.compile(r"\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr)\.$", re.IGNORECASE)


def pop_complete_sentences(buffer: str):
    """Split complete spoken sentences while retaining an unfinished suffix."""
    sentences = []
    while True:
        boundary = None
        for match in SENTENCE_ENDINGS.finditer(buffer):
            if SENTENCE_ABBREVIATIONS.search(buffer[:match.end()]):
                continue
            boundary = match
            break
        if boundary is None:
            break

        sentence = buffer[:boundary.end()].strip()
        buffer = buffer[boundary.end():].lstrip()
        if sentence:
            sentences.append(sentence)
    return sentences, buffer


def stream_assistant_response(
    user_text, history, mode, scene, topic, topic_id, topic_prompt,
    event_queue, cancellation_event,
):
    """Generate the reply and enqueue text/audio events as sentence units."""
    lock_acquired = False
    try:
        while not cancellation_event.is_set():
            lock_acquired = inference_lock.acquire(timeout=0.1)
            if lock_acquired:
                break
        if not lock_acquired or cancellation_event.is_set():
            return

        messages = build_conversation_messages(
            mode, scene, topic, history, user_text, False,
            SYSTEM_PROMPT, CLOSING_PROMPT, topic_id, topic_prompt,
        )
        answer_parts = []
        sentence_buffer = ""
        sentence_index = 0

        def enqueue_sentence(sentence: str, index: int) -> bool:
            if cancellation_event.is_set():
                return False
            event_queue.put((
                "assistant_sentence_text",
                {"sentence_index": index, "text": sentence},
            ))
            audio_chunks = synthesize_sentence(sentence)
            if cancellation_event.is_set():
                return False
            event_queue.put((
                "assistant_sentence_audio",
                {
                    "sentence_index": index,
                    "audio_base64": encode_audio(audio_chunks),
                    "format": "wav",
                    "sample_rate": SAMPLE_RATE,
                },
            ))
            return True

        with closing(generate_text_chunks(
            messages, mode, cancellation_event=cancellation_event,
        )) as chunks:
            for chunk in chunks:
                if cancellation_event.is_set():
                    break
                answer_parts.append(chunk)
                sentence_buffer += chunk
                complete_sentences, sentence_buffer = pop_complete_sentences(sentence_buffer)
                for sentence in complete_sentences:
                    sentence_index += 1
                    if not enqueue_sentence(sentence, sentence_index):
                        break
                if cancellation_event.is_set():
                    break

        if cancellation_event.is_set():
            return

        remaining_text = sentence_buffer.strip()
        if remaining_text:
            sentence_index += 1
            if not enqueue_sentence(remaining_text, sentence_index):
                return

        final_text = "".join(answer_parts).strip()
        event_queue.put((
            "turn_completed",
            {"ai_text": final_text, "is_closing": False},
        ))
    except Exception:
        print("[AI stream] 문장별 답변 생성에 실패했습니다.", flush=True)
        event_queue.put(("error", {"error": "AI 응답 생성에 실패했습니다."}))
    finally:
        if lock_acquired:
            inference_lock.release()
        event_queue.put(None)


def run_conversation(audio, is_closing, history, mode, scene, topic, is_opening=False,
                     topic_id=None, topic_prompt=""):
    # 입력 음성이 있으면 첫 발화보다 사용자 발화를 우선합니다.
    if is_opening and audio is None:
        if mode == "topic":
            topic_openings = TOPIC_OPENING_TEXTS.get(topic_id or "")
            if not topic_openings:
                raise HTTPException(status_code=404, detail="해당 주제의 첫 발화가 등록되지 않았습니다.")
            opening_text = choice(topic_openings)
        else:
            opening_text = choice(OPENING_TEXTS)
        return {
            "user_text": "",
            "ai_text": opening_text,
            "audio_base64": encode_audio(synthesize_sentence(opening_text)),
            "is_closing": False,
        }

    # 1~2. 음성이 있는 경우에만 임시 저장 및 STT 수행
    user_text = ""
    if audio is not None:
        with TemporaryDirectory(prefix="liveng_") as temp_dir:
            temp_audio_path = Path(temp_dir) / "input.wav"
            with open(temp_audio_path, "wb") as buffer:
                shutil.copyfileobj(audio.file, buffer)
            user_text = transcribe_audio(temp_audio_path)
    
    if not user_text and not is_closing:
        return {"error": "음성을 인식하지 못했습니다."}

    # 3. 백엔드가 넘겨준 히스토리 파싱 및 프롬프트 구성
    messages = build_conversation_messages(
        mode, scene, topic, history, user_text, is_closing, SYSTEM_PROMPT, CLOSING_PROMPT,
        topic_id, topic_prompt,
    )

    # 4. LLM 및 TTS 추론 수행. 종료 응답은 텍스트를 먼저 검증한 뒤 음성화합니다.
    if is_closing:
        ai_text = generate_answer(messages, mode)
        if not is_valid_closing_response(ai_text):
            retry_messages = [dict(message) for message in messages]
            retry_messages[0]["content"] += (
                "\n\nYour previous draft violated the closing format. Rewrite it as "
                "exactly two short declarative sentences: one context-based response, "
                "then a goodbye. Do not ask or invite anything. Do not use a question mark."
            )
            ai_text = generate_answer(retry_messages, mode)
        if not is_valid_closing_response(ai_text):
            ai_text = choice(CLOSING_FALLBACKS)
        audio_chunks = synthesize_sentence(ai_text)
    else:
        ai_text, audio_chunks = generate_spoken_answer(messages, mode)

    # 5. 생성된 오디오를 Base64 문자열로 변환 (백엔드로 쉽게 전달하기 위함)
    audio_base64 = encode_audio(audio_chunks)

    # 6. 메인 백엔드로 결과 리턴
    print(
        f"[AI -> Backend] mode={mode} is_closing={is_closing} ai_text={ai_text!r}",
        flush=True,
    )
    return {
        "user_text": user_text,
        "ai_text": ai_text,
        "audio_base64": audio_base64,
        "is_closing": is_closing,
    }
