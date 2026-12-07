"""Voice Screener bot: a short candidate screening call.

SmallWebRTC in -> Deepgram STT -> Gemini -> ElevenLabs TTS -> SmallWebRTC out,
with Silero VAD on the user aggregator. Barge-in: the candidate's turn starts
on VAD speech only (screener.turns), which interrupts the bot.

The interview script comes from config/interview.json via screener.interview,
the same code simulate.py uses. The bot ends the call itself, in code
(screener.call_end), either when the LLM calls the end-interview tool after the
last topic, when Gemini sends an empty reply twice after the last topic, or
when the call-length limit is reached. The transcript is saved to
profiles/<call id>/ when the call ends, however it ends, then the candidate
profile and role matches are built from it (screener.profile and
screener.matching, the same code simulate.py uses). Recommendations start as
pending; nothing is sent anywhere. Last, one row is appended to
logs/usage.csv (screener.usage): call length, Deepgram audio seconds,
ElevenLabs characters, Gemini requests and median reply latency.

Run with:  uv run bot.py -t webrtc   then open http://localhost:7860/client
"""

import sys
import time
from datetime import datetime

from dotenv import load_dotenv
from loguru import logger

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import TTSSpeakFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    AssistantTurnStoppedMessage,
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
    UserTurnStoppedMessage,
)
from pipecat.runner.types import RunnerArguments
from pipecat.runner.utils import create_transport
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.elevenlabs.tts import ElevenLabsTTSService
from pipecat.transports.base_transport import BaseTransport, TransportParams
from pipecat.workers.runner import WorkerRunner

from screener.call_end import (
    END_REASON_LAST_TOPIC_NO_REPLY,
    CallEnder,
    CallTimeLimit,
    WrapUpMuteStrategy,
    end_interview_tool,
)
from screener.config import PROJECT_ROOT, ConfigError, load_voice_config, require_env
from screener.interview import build_opening_line, last_topic_asked, load_interview_config
from screener.latency import LatencyLog
from screener.llm import RequestCounter, interviewer_llm
from screener.matching import match_call
from screener.profile import profile_call
from screener.transcript import CANDIDATE, INTERVIEWER, TranscriptRecorder, now_iso
from screener.turns import candidate_turn_strategies
from screener.usage import UsageMeter, append_usage_row, usage_row

load_dotenv(PROJECT_ROOT / ".env", override=True)

BOT_LOG_PATH = PROJECT_ROOT / "logs" / "bot.log"


def add_file_log() -> int:
    return logger.add(BOT_LOG_PATH, level="DEBUG", rotation="5 MB", retention=5, encoding="utf-8")


# Captures preflight. The dev runner's main() then calls logger.remove(), which
# drops this sink, so bot() adds its own for each call.
add_file_log()


async def run_bot(transport: BaseTransport, runner_args: RunnerArguments):
    # Re-read per call so config edits apply without restarting the server.
    config = load_voice_config()
    interview = load_interview_config()
    env = require_env()
    call_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    logger.info(
        f"Session {call_id}: stt={config.stt_model} llm={config.llm_model} tts={config.tts_model} "
        f"limit={interview.max_call_seconds}s vad_stop={config.vad_stop_secs}s llm_retry="
        f"{f'{config.llm_first_reply_timeout_secs}s' if config.llm_retry_if_slow_to_start else 'off'}"
    )

    stt = DeepgramSTTService(
        api_key=env["DEEPGRAM_API_KEY"],
        settings=DeepgramSTTService.Settings(model=config.stt_model),
    )

    wrap_up_mute = WrapUpMuteStrategy()
    ender = CallEnder(wrap_up_mute)
    transcript = TranscriptRecorder()

    async def on_empty_reply():
        # Gemini sent no words and no tool call, twice. After the last topic
        # that means the interview is done, so end it the normal way.
        asked = [t["text"] for t in transcript.turns if t["speaker"] == INTERVIEWER]
        if last_topic_asked(interview, asked):
            logger.warning(f"Session {call_id}: no reply after the last topic; ending the call in code")
            await ender.end(END_REASON_LAST_TOPIC_NO_REPLY, interview.prompt.closing_line, interrupt=False)
        else:
            logger.warning(
                f"Session {call_id}: no reply before the last topic; waiting for the candidate "
                f"(the {interview.max_call_seconds}s limit is the backstop)"
            )

    llm = interviewer_llm(config, interview, env["GOOGLE_API_KEY"], on_empty_reply=on_empty_reply)
    interviewer_requests = RequestCounter(llm)

    tts = ElevenLabsTTSService(
        api_key=env["ELEVENLABS_API_KEY"],
        settings=ElevenLabsTTSService.Settings(
            model=config.tts_model,
            voice=env["ELEVENLABS_VOICE_ID"],
        ),
    )

    end_tool = end_interview_tool(
        interview.prompt.end_tool_name,
        interview.prompt.end_tool_description,
        ender,
        interview.prompt.closing_line,
    )
    context = LLMContext(tools=[end_tool])
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            vad_analyzer=SileroVADAnalyzer(params=VADParams(stop_secs=config.vad_stop_secs)),
            user_turn_strategies=candidate_turn_strategies(),
            user_mute_strategies=[wrap_up_mute],
        ),
    )

    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            user_aggregator,
            llm,
            tts,
            transport.output(),
            assistant_aggregator,
        ]
    )

    latency_log = LatencyLog(call_id)
    usage = UsageMeter()

    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
        observers=[latency_log.observer, usage.observer],
        idle_timeout_secs=runner_args.pipeline_idle_timeout_secs,
    )

    ender.attach(worker)
    runner = WorkerRunner(handle_sigint=runner_args.handle_sigint)
    time_limit = CallTimeLimit(ender, interview.max_call_seconds, interview.prompt.time_limit_goodbye)
    call = {"started_at": None, "started_monotonic": None, "duration": None, "out_dir": None}

    @user_aggregator.event_handler("on_user_turn_stopped")
    async def on_user_turn_stopped(_aggregator, _strategy, message: UserTurnStoppedMessage):
        transcript.add(CANDIDATE, message.content, message.timestamp)

    @assistant_aggregator.event_handler("on_assistant_turn_stopped")
    async def on_assistant_turn_stopped(_aggregator, message: AssistantTurnStoppedMessage):
        transcript.add(INTERVIEWER, message.content, message.timestamp)

    @worker.rtvi.event_handler("on_client_ready")
    async def on_client_ready(_rtvi):
        call["started_at"] = now_iso()
        call["started_monotonic"] = time.monotonic()
        time_limit.start()
        await worker.queue_frames([TTSSpeakFrame(build_opening_line(interview))])

    @transport.event_handler("on_client_connected")
    async def on_client_connected(_transport, _client):
        logger.info(f"Session {call_id}: client connected")

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(_transport, _client):
        if ender.ending:
            # The bot hung up; the client leaving is the result, not the cause.
            logger.info(f"Session {call_id}: client disconnected after bot ended the call")
            return
        logger.info(f"Session {call_id}: client disconnected, ending call")
        await runner.cancel()

    @worker.event_handler("on_pipeline_finished")
    async def on_pipeline_finished(_worker, _frame):
        time_limit.cancel()
        duration = (
            round(time.monotonic() - call["started_monotonic"], 1)
            if call["started_monotonic"] is not None
            else None
        )
        out_dir = transcript.save(
            call_id,
            {
                "call_id": call_id,
                "mode": "voice",
                "started_at": call["started_at"],
                "ended_at": now_iso(),
                "duration_secs": duration,
                "end_reason": ender.reason or "candidate_disconnected",
                "max_call_seconds": interview.max_call_seconds,
            },
        )
        call["out_dir"] = out_dir
        call["duration"] = duration
        logger.info(f"Session {call_id}: transcript saved to {out_dir} ({len(transcript.turns)} turns)")

    await runner.add_workers(worker)
    await runner.run()
    logger.info(f"Session {call_id}: ended cleanly")

    post_call_requests = 0
    if call.get("out_dir") and transcript.turns:
        try:
            result, requests = await profile_call(call["out_dir"], env["GOOGLE_API_KEY"])
            post_call_requests += requests
            logger.info(
                f"Session {call_id}: profile {result['status']} after {result['attempts']} attempt(s), "
                f"{len(result['evidence_errors'])} evidence error(s), {requests} Gemini request(s)"
            )
        except Exception as e:
            logger.error(f"Session {call_id}: profile step failed: {type(e).__name__}: {e}")
        try:
            matches, requests = await match_call(call["out_dir"], env["GOOGLE_API_KEY"])
            post_call_requests += requests
            outcomes = ", ".join(f"{r['role_id']}={r['recommendation']['outcome']}" for r in matches["roles"])
            logger.info(
                f"Session {call_id}: matches {matches['status']} ({outcomes or 'none'}), "
                f"all pending human approval, {requests} Gemini request(s)"
            )
        except Exception as e:
            logger.error(f"Session {call_id}: matching step failed: {type(e).__name__}: {e}")

    if call.get("out_dir"):
        row = usage_row(
            call_id=call_id,
            mode="voice",
            started_at=call["started_at"],
            call_seconds=call["duration"],
            deepgram_audio_seconds=usage.deepgram_audio_seconds,
            elevenlabs_characters=usage.elevenlabs_characters,
            gemini_requests=interviewer_requests.count + post_call_requests,
            latencies_secs=latency_log.latencies_secs,
        )
        try:
            append_usage_row(row)
            logger.info(f"Session {call_id}: usage logged: {row}")
        except OSError as e:
            logger.error(f"Session {call_id}: could not write usage log: {e}")


async def bot(runner_args: RunnerArguments):
    transport_params = {
        "webrtc": lambda: TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
        ),
    }
    log_sink = add_file_log()
    try:
        transport = await create_transport(runner_args, transport_params)
        await run_bot(transport, runner_args)
    finally:
        logger.remove(log_sink)


def preflight():
    """Fail fast at start-up, before the browser connects, naming what is wrong."""
    try:
        config = load_voice_config()
        interview = load_interview_config()
        require_env()
    except ConfigError as e:
        logger.error(str(e))
        sys.exit(1)
    logger.info(
        f"Preflight OK: config loaded (stt={config.stt_model}, llm={config.llm_model}, "
        f"tts={config.tts_model}); interview has {len(interview.topics)} topics, "
        f"limit {interview.max_call_seconds}s; all 4 .env values present"
    )


if __name__ == "__main__":
    from pipecat.runner.run import main

    preflight()
    main()
