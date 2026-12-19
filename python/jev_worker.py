import asyncio
import base64
import collections
from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Any

import mlx.core as mx
import numpy as np
import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from mlx_vlm import load, predict
from mlx_vlm.models.qwen_audio_jev import JevStreamingSession
from pydantic import BaseModel

ROOT_DIR = Path(__file__).resolve().parent.parent
MODELS_JSON = Path(os.environ.get("SKYDIVE_MODELS_JSON", str(ROOT_DIR / ".models.json")))
OWNER_VOICE_PATH = Path(os.environ.get("SKYDIVE_OWNER_VOICE", str(ROOT_DIR / ".owner_voice.wav")))
SAMPLE_RATE = 16000
MAX_UTTERANCE_BYTES = SAMPLE_RATE * 2 * 30  # 30s rolling buffer (16kHz int16 mono)
TURN_WINDOW_BYTES = SAMPLE_RATE * 2 * 5     # Trailing 5s for turn completion evaluation
SPEAKER_WINDOW_BYTES = SAMPLE_RATE * 2 * 4  # Trailing 4s voiced window for speaker verification

app = FastAPI(title="Qwen-Audio-3.1-Jev-Tiny Worker (v3.0)")

# MLX Metal streams are thread-local; pin all MLX work to one dedicated thread.
mlx_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mlx-jev")
jev_model = None
jev_processor = None
jev_checkpoint_path = ""
enroll_next_utterance = False
_owner_voice_cache: dict[str, Any] = {"path": "", "mtime": 0.0, "exists": False}
_local_mlx_vlm: dict[str, Any] = {"model": None, "processor": None, "name": ""}
_rolling_http_pcm = bytearray()


def refresh_owner_voice_cache() -> str | None:
    """Caches owner voiceprint file metadata at startup/enrollment to avoid repeated stat/re-encoding."""
    path_str = str(OWNER_VOICE_PATH)
    if OWNER_VOICE_PATH.exists():
        mtime = OWNER_VOICE_PATH.stat().st_mtime
        if _owner_voice_cache["path"] != path_str or _owner_voice_cache["mtime"] != mtime:
            _owner_voice_cache.update({"path": path_str, "mtime": mtime, "exists": True})
        return path_str
    _owner_voice_cache.update({"path": path_str, "mtime": 0.0, "exists": False})
    return None


def resolve_jev_checkpoint() -> str:
    env_ckpt = os.environ.get("JEV_CHECKPOINT", "").strip()
    if env_ckpt:
        return env_ckpt
    if MODELS_JSON.exists():
        data = json.loads(MODELS_JSON.read_text(encoding="utf-8"))
        if data.get("jev_tiny"):
            return data["jev_tiny"]
    return "FunAudioLLM/Qwen-Audio-3.1-Jev-Tiny"


def run_on_mlx(fn, *args, **kwargs):
    return mlx_executor.submit(fn, *args, **kwargs).result()


async def run_on_mlx_async(fn, *args, **kwargs):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(mlx_executor, lambda: fn(*args, **kwargs))


def ensure_loaded() -> None:
    global jev_model, jev_processor, jev_checkpoint_path
    if jev_model is None:
        mx.set_cache_limit(128 * 1024 * 1024)
        jev_checkpoint_path = resolve_jev_checkpoint()
        print(f"[jev_worker] Loading Jev-Tiny from: {jev_checkpoint_path}", flush=True)
        jev_model, jev_processor = load(jev_checkpoint_path)
        print("[jev_worker] Jev-Tiny loaded successfully.", flush=True)


def write_pcm16_wav(pcm_bytes: bytes, path: str) -> None:
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm_bytes)


def new_vad_session() -> JevStreamingSession:
    return JevStreamingSession(
        jev_model,
        jev_processor,
        "streaming_vad",
        {"type": "noul", "instructions": "Is human speech active now?"},
    )


def _slice_pcm_window(pcm_bytes: bytes, max_bytes: int) -> bytes:
    if len(pcm_bytes) <= max_bytes:
        return pcm_bytes
    return pcm_bytes[-max_bytes:]


def eval_turn_and_verify_sync(
    pcm_bytes: bytes,
    ref_wav_path: str | None,
    need_speaker_check: bool,
    speaker_thresh: float,
    silence_steps: int,
    forced: bool,
) -> tuple[float, bool, float | None, bool | None]:
    turn_pcm = _slice_pcm_window(pcm_bytes, TURN_WINDOW_BYTES)
    spk_pcm = _slice_pcm_window(pcm_bytes, SPEAKER_WINDOW_BYTES)

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf_turn:
        turn_wav_path = tf_turn.name
    spk_wav_path: str | None = None
    try:
        write_pcm16_wav(turn_pcm, turn_wav_path)
        turn_q = {
            "type": "noul",
            "instructions": "Has the speaker finished their current conversational turn by the end of this audio?",
            "criteria": {
                "true": "The speaker has finished their turn.",
                "false": "The speaker has not finished their turn.",
            },
        }
        res_turn = predict(
            jev_model,
            jev_processor,
            None,
            {"turn_completion": turn_q},
            audio=[turn_wav_path],
        )
        turn_prob = float(res_turn["answers"]["turn_completion"]["probability"])
        if silence_steps == 2:
            turn_complete = bool(turn_prob >= 0.74)
        else:
            turn_complete = bool(turn_prob >= 0.64 or forced)

        spk_prob: float | None = None
        spk_verified: bool | None = None
        if turn_complete and need_speaker_check and ref_wav_path and _owner_voice_cache.get("exists"):
            # Write dedicated trailing 4s speaker verification window
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf_spk:
                spk_wav_path = tf_spk.name
            write_pcm16_wav(spk_pcm, spk_wav_path)
            spk_q = {
                "type": "noul",
                "instructions": "Are audio_0 and audio_1 spoken by the same person?",
                "criteria": {"true": "Same speaker.", "false": "Different speakers."},
            }
            res_spk = predict(
                jev_model,
                jev_processor,
                None,
                {"speaker_verification": spk_q},
                audio=[ref_wav_path, spk_wav_path],
                audio_roles=["reference", "comparison"],
            )
            spk_prob = round(float(res_spk["answers"]["speaker_verification"]["probability"]), 4)
            spk_verified = bool(spk_prob >= speaker_thresh)
        return turn_prob, turn_complete, spk_prob, spk_verified
    finally:
        for p in (turn_wav_path, spk_wav_path):
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass


class DecideRequest(BaseModel):
    task: str
    question_id: str = "decision"
    question: str
    criteria: Any
    audio_path: str | None = None
    audio_b64_wav: str | None = None
    audio_roles: list[str] | None = None
    score_values: list[float] | None = None


@app.on_event("startup")
async def on_startup() -> None:
    refresh_owner_voice_cache()
    await run_on_mlx_async(ensure_loaded)


@app.post("/audio/chunk")
async def ingest_audio_chunk(request: Request) -> dict[str, Any]:
    """Non-blocking rolling PCM ingress for Go gateway binary frame forwarding."""
    chunk = await request.body()
    if chunk:
        _rolling_http_pcm.extend(chunk)
        if len(_rolling_http_pcm) > MAX_UTTERANCE_BYTES:
            del _rolling_http_pcm[: len(_rolling_http_pcm) - MAX_UTTERANCE_BYTES]
    return {"ok": True, "buffered_bytes": len(_rolling_http_pcm)}


@app.post("/v1/chat/completions")
async def local_mlx_chat_completions(payload: dict[str, Any]) -> dict[str, Any]:
    """Optional lazy-loaded local MLX offline VLM adapter (only active when SKYDIVE_VLM_BACKEND=mlx)."""
    if os.environ.get("SKYDIVE_VLM_BACKEND", "").lower() != "mlx":
        raise HTTPException(status_code=503, detail="local MLX VLM disabled (set SKYDIVE_VLM_BACKEND=mlx)")

    def _generate_vlm() -> str:
        from mlx_vlm import generate as mlx_generate

        if _local_mlx_vlm["model"] is None:
            model_id = os.environ.get("SKYDIVE_MLX_VLM_MODEL", "mlx-community/Qwen3-VL-4B-Instruct-4bit")
            m, p = load(model_id)
            _local_mlx_vlm.update({"model": m, "processor": p, "name": model_id})
        messages = payload.get("messages") or []
        prompt = ""
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, str):
                prompt += f"\n{content}"
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        prompt += f"\n{part.get('text', '')}"
        max_tokens = int(payload.get("max_tokens", 200))
        out = mlx_generate(
            _local_mlx_vlm["model"],
            _local_mlx_vlm["processor"],
            prompt=prompt.strip(),
            max_tokens=max_tokens,
            verbose=False,
        )
        return str(out.text if hasattr(out, "text") else out)

    reply_text = await run_on_mlx_async(_generate_vlm)
    return {
        "id": "local-mlx-v3",
        "object": "chat.completion",
        "model": _local_mlx_vlm["name"],
        "choices": [{"index": 0, "message": {"role": "assistant", "content": reply_text}, "finish_reason": "stop"}],
    }


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok" if jev_model is not None else "loading",
        "model": "Qwen-Audio-3.1-Jev-Tiny",
        "checkpoint": jev_checkpoint_path,
        "voiceprint_enrolled": OWNER_VOICE_PATH.exists(),
    }


class EnrollWavRequest(BaseModel):
    audio_path: str | None = None
    audio_b64_wav: str | None = None


@app.get("/voiceprint")
async def get_voiceprint() -> dict[str, Any]:
    return {
        "enrolled": OWNER_VOICE_PATH.exists(),
        "enroll_armed": enroll_next_utterance,
        "path": str(OWNER_VOICE_PATH),
    }


@app.post("/voiceprint/arm")
async def arm_voiceprint() -> dict[str, Any]:
    global enroll_next_utterance
    enroll_next_utterance = True
    return {"ok": True, "enroll_armed": True}


@app.post("/voiceprint/enroll_wav")
async def enroll_voiceprint_wav(req: EnrollWavRequest) -> dict[str, Any]:
    global enroll_next_utterance
    tmp_in: str | None = None
    try:
        if req.audio_path:
            src_path = req.audio_path
        elif req.audio_b64_wav:
            raw = base64.b64decode(req.audio_b64_wav)
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                tf.write(raw)
                tmp_in = tf.name
            src_path = tmp_in
        else:
            raise HTTPException(status_code=400, detail="Provide audio_path or audio_b64_wav")

        OWNER_VOICE_PATH.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", src_path, "-ac", "1", "-ar", "16000", str(OWNER_VOICE_PATH)],
            check=True,
        )
        enroll_next_utterance = False
        refresh_owner_voice_cache()
        return {"ok": True, "enrolled": True, "path": str(OWNER_VOICE_PATH)}
    finally:
        if tmp_in:
            try:
                os.unlink(tmp_in)
            except OSError:
                pass


@app.delete("/voiceprint")
async def delete_voiceprint() -> dict[str, Any]:
    global enroll_next_utterance
    enroll_next_utterance = False
    try:
        if OWNER_VOICE_PATH.exists():
            OWNER_VOICE_PATH.unlink()
    except OSError:
        pass
    refresh_owner_voice_cache()
    return {"ok": True, "enrolled": False}


@app.post("/decide")
async def decide(req: DecideRequest) -> dict[str, Any]:
    await run_on_mlx_async(ensure_loaded)
    tmp_path: str | None = None
    try:
        if req.audio_path:
            audio_files = [req.audio_path]
        elif req.audio_b64_wav:
            raw = base64.b64decode(req.audio_b64_wav)
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                tf.write(raw)
                tmp_path = tf.name
            audio_files = [tmp_path]
        else:
            raise HTTPException(status_code=400, detail="Provide audio_path or audio_b64_wav")

        q_obj: dict[str, Any] = {
            "type": req.task,
            "instructions": req.question,
            "criteria": req.criteria,
        }
        if req.score_values is not None:
            q_obj["score_values"] = req.score_values

        def _run() -> dict[str, Any]:
            return predict(
                jev_model,
                jev_processor,
                None,
                {req.question_id: q_obj},
                audio=audio_files,
                audio_roles=req.audio_roles,
            )

        res = await run_on_mlx_async(_run)
        return {
            "question_id": req.question_id,
            "answer": res["answers"][req.question_id],
        }
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


@app.websocket("/stream")
async def stream_ws(ws: WebSocket) -> None:
    await ws.accept()
    await run_on_mlx_async(ensure_loaded)

    session = await run_on_mlx_async(new_vad_session)

    pre_roll: collections.deque[bytes] = collections.deque(maxlen=2)
    utterance_pcm = bytearray()
    in_speech = False
    active_speech_steps = 0
    silence_steps = 0
    idle_steps = 0

    def reset_state(recreate_session: bool = True) -> None:
        nonlocal session, utterance_pcm, in_speech, active_speech_steps, silence_steps, idle_steps
        pre_roll.clear()
        utterance_pcm = bytearray()
        in_speech = False
        active_speech_steps = 0
        silence_steps = 0
        idle_steps = 0
        if recreate_session:
            session = new_vad_session()
        mx.clear_cache()

    async def emit_turn_or_enroll(
        pcm_snapshot: bytes,
        dur: float,
        turn_prob: float,
        forced: bool,
        turn_complete: bool,
        spk_prob: float | None = None,
        spk_verified: bool | None = None,
    ) -> None:
        global enroll_next_utterance
        if turn_complete and enroll_next_utterance:
            if dur >= 1.0:
                OWNER_VOICE_PATH.parent.mkdir(parents=True, exist_ok=True)
                write_pcm16_wav(pcm_snapshot, str(OWNER_VOICE_PATH))
                enroll_next_utterance = False
                refresh_owner_voice_cache()
                await ws.send_json({"event": "voiceprint_enrolled", "seconds": dur})
            else:
                await ws.send_json({"event": "voiceprint_too_short", "seconds": dur})
            await run_on_mlx_async(reset_state, True)
            return

        await ws.send_json(
            {
                "event": "turn_eval",
                "turn_complete_prob": round(turn_prob, 4),
                "turn_complete": turn_complete,
                "forced": forced,
                "utterance_seconds": dur,
                "speaker_prob": spk_prob,
                "speaker_verified": spk_verified,
            }
        )
        if turn_complete:
            await run_on_mlx_async(reset_state, True)

    async def handle_steps(steps: list[dict[str, Any]], chunk_bytes: bytes | None) -> None:
        nonlocal in_speech, active_speech_steps, silence_steps, idle_steps
        for step in steps:
            prob = float(step["response"]["answers"]["streaming_vad"]["probability"])
            t_sec = float(step.get("time_seconds", 0.0))
            speech_onset = False

            if prob >= 0.50:
                if not in_speech:
                    for prev_b in pre_roll:
                        utterance_pcm.extend(prev_b)
                    pre_roll.clear()
                    in_speech = True
                    speech_onset = True
                    active_speech_steps = 0
                    silence_steps = 0
                active_speech_steps += 1
                silence_steps = 0
                idle_steps = 0
                if chunk_bytes:
                    utterance_pcm.extend(chunk_bytes)
            else:
                if in_speech:
                    if chunk_bytes:
                        utterance_pcm.extend(chunk_bytes)
                    if prob < 0.42:
                        silence_steps += 1
                    else:
                        silence_steps = 0
                else:
                    if chunk_bytes:
                        pre_roll.append(chunk_bytes)
                    idle_steps += 1

            if len(utterance_pcm) > MAX_UTTERANCE_BYTES:
                del utterance_pcm[: len(utterance_pcm) - MAX_UTTERANCE_BYTES]

            await ws.send_json(
                {
                    "event": "vad",
                    "time_seconds": round(t_sec, 3),
                    "speech_prob": round(prob, 4),
                    "in_speech": in_speech,
                    "speech_onset": speech_onset,
                }
            )

            if in_speech and active_speech_steps >= 2 and silence_steps in (2, 3, 5, 8):
                pcm_snapshot = bytes(utterance_pcm)
                dur = round(len(pcm_snapshot) / (SAMPLE_RATE * 2), 2)
                forced = silence_steps >= 8
                need_spk = (not enroll_next_utterance) and OWNER_VOICE_PATH.exists()
                spk_thresh = float(os.environ.get("SKYDIVE_SPEAKER_THRESHOLD", "0.60"))
                turn_prob, turn_complete, spk_prob, spk_verified = await run_on_mlx_async(
                    eval_turn_and_verify_sync,
                    pcm_snapshot,
                    str(OWNER_VOICE_PATH) if need_spk else None,
                    need_spk,
                    spk_thresh,
                    silence_steps,
                    forced,
                )
                await emit_turn_or_enroll(
                    pcm_snapshot, dur, turn_prob, forced, turn_complete, spk_prob, spk_verified
                )
            elif not in_speech and idle_steps >= 150:
                await run_on_mlx_async(reset_state, True)

    try:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break

            if msg.get("bytes") is not None:
                chunk_bytes = msg["bytes"]
                if not chunk_bytes:
                    continue
                samples = np.frombuffer(chunk_bytes, dtype="<i2").astype(np.float32) / 32768.0

                steps = await run_on_mlx_async(session.push, samples)
                await handle_steps(steps, chunk_bytes)

            elif msg.get("text") is not None:
                try:
                    ctrl = json.loads(msg["text"])
                except Exception:
                    continue
                ctype = ctrl.get("type")
                if ctype == "reset":
                    await run_on_mlx_async(reset_state, True)
                    await ws.send_json({"event": "reset_ok"})
                elif ctype == "finish":
                    steps = await run_on_mlx_async(lambda: session.finish(pad_final_chunk=True))
                    await handle_steps(steps, None)
                    if in_speech and active_speech_steps >= 1:
                        pcm_snapshot = bytes(utterance_pcm)
                        dur = round(len(pcm_snapshot) / (SAMPLE_RATE * 2), 2)
                        need_spk = (not enroll_next_utterance) and OWNER_VOICE_PATH.exists()
                        spk_thresh = float(os.environ.get("SKYDIVE_SPEAKER_THRESHOLD", "0.60"))
                        turn_prob, _, spk_prob, spk_verified = await run_on_mlx_async(
                            eval_turn_and_verify_sync,
                            pcm_snapshot,
                            str(OWNER_VOICE_PATH) if need_spk else None,
                            need_spk,
                            spk_thresh,
                            8,
                            True,
                        )
                        await emit_turn_or_enroll(
                            pcm_snapshot, dur, turn_prob, True, True, spk_prob, spk_verified
                        )
                    else:
                        await run_on_mlx_async(reset_state, True)
    except WebSocketDisconnect:
        pass


if __name__ == "__main__":
    port = int(os.environ.get("JEV_PORT", "18761"))
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=port,
        log_level="info",
        ws_ping_interval=None,
        ws_ping_timeout=None,
    )
