"""Offline checks: no microphone, no network, no credits, no keys.

Run with:  uv run python tests/offline_checks.py
Prints PASS/FAIL per check and exits non-zero if any fail.
"""

import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from loguru import logger  # noqa: E402

logger.remove()  # keep output to PASS/FAIL lines
logger.add(sys.stderr, level="WARNING")

from pipecat.frames.frames import (  # noqa: E402
    EndFrame,
    EndWorkerFrame,
    Frame,
    FunctionCallResultProperties,
    InputAudioRawFrame,
    InterruptionFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    UserStartedSpeakingFrame,
    VADUserStartedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline  # noqa: E402
from pipecat.pipeline.worker import PipelineWorker  # noqa: E402
from pipecat.processors.aggregators.llm_context import LLMContext  # noqa: E402
from pipecat.processors.aggregators.llm_response_universal import (  # noqa: E402
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor  # noqa: E402
from pipecat.workers.runner import WorkerRunner  # noqa: E402

from screener.call_end import (  # noqa: E402
    END_REASON_COMPLETE,
    END_REASON_TIME_LIMIT,
    CallEnder,
    CallTimeLimit,
    WrapUpMuteStrategy,
    end_interview_tool,
)
from screener.config import ConfigError  # noqa: E402
from screener.interview import (  # noqa: E402
    INTERVIEW_CONFIG_PATH,
    build_interviewer_prompt,
    build_opening_line,
    load_interview_config,
)
from screener.transcript import CANDIDATE, INTERVIEWER, PROFILES_DIR, TranscriptRecorder, now_iso  # noqa: E402
from screener.turns import candidate_turn_strategies  # noqa: E402

results: list[bool] = []


def check(name: str, ok: bool, detail: str = ""):
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))


def section(title: str):
    print(f"\n== {title} ==")


class FakeWorker:
    def __init__(self, log: list | None = None):
        self.frames: list[Frame] = []
        self._log = log

    async def queue_frames(self, frames):
        if self._log is not None:
            self._log.append("frames queued")
        self.frames.extend(frames)


# ---------------------------------------------------------------- interview config
def check_interview_config():
    section("Interview config and prompt")
    cfg = load_interview_config()
    prompt = build_interviewer_prompt(cfg)
    opening = build_opening_line(cfg)
    check("interview.json loads", True, f"{len(cfg.topics)} topics, limit {cfg.max_call_seconds}s, agent {cfg.agent_name}")
    check("six topics in spec order", [t.id for t in cfg.topics] == [
        "current_role", "strongest_skills", "wants_next", "work_arrangement", "notice_period", "salary_expectation"])
    check("agent is Sam, never Jem", cfg.agent_name == "Sam" and "jem" not in (prompt + opening).lower())
    check("at most two follow-ups per topic", all(len(t.follow_ups) <= 2 for t in cfg.topics))
    check("salary topic optional, decline accepted", cfg.topics[-1].optional and "declines" in prompt)
    check("opening says AI, about three minutes, first question",
          "AI" in opening and "three minutes" in opening and cfg.topics[0].question in opening)
    check("prompt has no unfilled placeholders", "{" not in prompt and "}" not in prompt)
    for rule in ["one question at a time", "one or two short sentences", "never give advice", "never promise"]:
        check(f"prompt rule: {rule}", rule in prompt.lower())
    check("prompt tells LLM to call the end tool after the last topic",
          f"call the {cfg.prompt.end_tool_name} function" in prompt)
    check("closing line says a person will review the notes",
          "person from the team will review the notes" in cfg.prompt.closing_line)
    return cfg


def check_config_validation():
    section("Config validation")
    base = json.loads(INTERVIEW_CONFIG_PATH.read_text(encoding="utf-8"))
    bad_cases = {
        "three follow-ups": lambda d: d["topics"][0].__setitem__("follow_ups", ["a?", "b?", "c?"]),
        "agent named Jem": lambda d: d.__setitem__("agent_name", "Jem"),
        "unknown placeholder": lambda d: d["prompt"].__setitem__("opening_template", "Hi {nope}"),
        "zero time limit": lambda d: d.__setitem__("max_call_seconds", 0),
        "end tool name with spaces": lambda d: d["prompt"]["end_tool"].__setitem__("name", "end call"),
        "missing closing line": lambda d: d["prompt"].pop("closing_line"),
    }
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "interview.json"
        for name, mutate in bad_cases.items():
            d = json.loads(json.dumps(base))
            mutate(d)
            path.write_text(json.dumps(d), encoding="utf-8")
            try:
                load_interview_config(path)
                check(f"rejects {name}", False)
            except ConfigError:
                check(f"rejects {name}", True)

        d = json.loads(json.dumps(base))
        d["topics"][1]["question"] = "Which skill are you proudest of?"
        path.write_text(json.dumps(d), encoding="utf-8")
        check("edited question wording reaches the prompt, no code change",
              "Which skill are you proudest of?" in build_interviewer_prompt(load_interview_config(path)))


# ---------------------------------------------------------------- transcript
def check_transcript(opening: str):
    section("Transcript format")
    call_id = "_offline_check"
    rec = TranscriptRecorder()
    rec.add(INTERVIEWER, opening, "2026-10-28T08:00:00.000+00:00")
    rec.add(CANDIDATE, "I'm a junior React developer.", "2026-10-28T08:00:09.000+00:00")
    rec.add(INTERVIEWER, "", "2026-10-28T08:00:12.000+00:00")  # cut off before any word: skipped
    rec.add(INTERVIEWER, "Thanks. What are your strongest skills?", "2026-10-28T08:00:13.000+00:00")
    out = rec.save(call_id, {"mode": "voice"})
    try:
        saved = json.loads((out / "transcript.json").read_text(encoding="utf-8"))
        check("array of {turn, speaker, text, started_at}",
              isinstance(saved, list) and all(set(t) == {"turn", "speaker", "text", "started_at"} for t in saved))
        check("turns numbered 1..n, empty turn skipped", [t["turn"] for t in saved] == [1, 2, 3])
        check("mode is in call.json, not the transcript",
              json.loads((out / "call.json").read_text(encoding="utf-8"))["mode"] == "voice")
    finally:
        shutil.rmtree(PROFILES_DIR / call_id, ignore_errors=True)


# ---------------------------------------------------------------- bot hangs up
async def check_normal_finish_hangup(cfg):
    section("Normal finish: bot hangs up after the closing line")
    order: list[str] = []
    worker, mute = FakeWorker(order), WrapUpMuteStrategy()
    ender = CallEnder(mute)
    ender.attach(worker)
    tool = end_interview_tool(cfg.prompt.end_tool_name, cfg.prompt.end_tool_description, ender, cfg.prompt.closing_line)

    check("tool name and description come from config",
          tool.name == cfg.prompt.end_tool_name and tool.description == cfg.prompt.end_tool_description)

    captured = {}

    async def result_callback(result, *, properties=None):
        order.append("result_callback")
        captured["properties"] = properties

    class Params:
        pass

    params = Params()
    params.result_callback = result_callback
    await tool.handler(params)

    f = worker.frames
    check("LLM call resolved before any frame is queued", order == ["result_callback", "frames queued"])
    check("LLM told not to reply after the tool call",
          isinstance(captured.get("properties"), FunctionCallResultProperties) and captured["properties"].run_llm is False)
    check("frames: closing line, then end-after-audio (no interruption)", [type(x) for x in f] == [TTSSpeakFrame, EndWorkerFrame])
    check("closing line is config text and cannot be interrupted",
          f[0].text == cfg.prompt.closing_line and f[0].interruptible is False)
    check("candidate muted for the closing line", await mute.process_frame(Frame()) is True)
    check("end reason recorded", ender.reason == END_REASON_COMPLETE)

    limit = CallTimeLimit(ender, max_seconds=0, goodbye_text=cfg.prompt.time_limit_goodbye)
    limit.start()
    await asyncio.sleep(0.05)
    await tool.handler(params)
    check("a later time limit or second tool call does nothing", len(worker.frames) == 2 and ender.reason == END_REASON_COMPLETE)


async def check_time_limit_hangup(cfg):
    section("Time limit: bot cuts in, says goodbye, hangs up")
    worker, mute = FakeWorker(), WrapUpMuteStrategy()
    ender = CallEnder(mute)
    ender.attach(worker)
    limit = CallTimeLimit(ender, max_seconds=0, goodbye_text=cfg.prompt.time_limit_goodbye)
    check("candidate not muted before the limit", await mute.process_frame(Frame()) is False)
    limit.start()
    await asyncio.sleep(0.05)
    f = worker.frames
    check("frames: interruption, goodbye, end-after-audio",
          [type(x) for x in f] == [InterruptionFrame, TTSSpeakFrame, EndWorkerFrame])
    check("goodbye is config text and cannot be interrupted",
          f[1].text == cfg.prompt.time_limit_goodbye and f[1].interruptible is False)
    check("end reason recorded", ender.reason == END_REASON_TIME_LIMIT)

    worker2, mute2 = FakeWorker(), WrapUpMuteStrategy()
    ender2 = CallEnder(mute2)
    ender2.attach(worker2)
    limit2 = CallTimeLimit(ender2, max_seconds=60, goodbye_text="x")
    limit2.start()
    limit2.cancel()
    await asyncio.sleep(0.05)
    check("cancelled timer does nothing", worker2.frames == [] and ender2.reason is None)


class Capture(FrameProcessor):
    def __init__(self):
        super().__init__()
        self.seen: list[Frame] = []

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        self.seen.append(frame)
        await self.push_frame(frame, direction)


async def run_through_real_user_aggregator(interrupt: bool) -> tuple[list[Frame], WrapUpMuteStrategy, str | None]:
    """Sends the wrap-up frames through a real Pipecat user aggregator with the mute strategy."""
    mute = WrapUpMuteStrategy()
    user_agg, _ = LLMContextAggregatorPair(LLMContext(), user_params=LLMUserAggregatorParams(user_mute_strategies=[mute]))
    capture = Capture()
    worker = PipelineWorker(Pipeline([user_agg, capture]), enable_rtvi=False, idle_timeout_secs=None)
    ender = CallEnder(mute)
    ender.attach(worker)
    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)

    async def mic_audio():
        # Like a live call: silent mic frames keep arriving, so the aggregator
        # re-evaluates the mute between the wrap-up starting and its frames passing.
        silence = b"\x00" * 640
        while True:
            await worker.queue_frames([InputAudioRawFrame(audio=silence, sample_rate=16000, num_channels=1)])
            await asyncio.sleep(0.01)

    async def end_soon():
        await asyncio.sleep(0.3)
        await ender.end("check", "Goodbye.", interrupt=interrupt)

    mic = asyncio.create_task(mic_audio())
    asyncio.create_task(end_soon())
    try:
        await asyncio.wait_for(runner.run(), timeout=15)
    finally:
        mic.cancel()
    return [f for f in capture.seen if not isinstance(f, InputAudioRawFrame)], mute, ender.reason


async def check_real_aggregator():
    section("Real Pipecat user aggregator (catches frames the mute would drop)")
    def ordered(types, *wanted):
        try:
            idx = [types.index(w) for w in wanted]
        except ValueError:
            return False
        return idx == sorted(idx)

    seen, mute, _ = await run_through_real_user_aggregator(interrupt=True)
    types = [type(x) for x in seen]
    check("time limit: interruption gets past the muted aggregator", InterruptionFrame in types)
    check("time limit: goodbye, then end request, then pipeline EndFrame (in that order)",
          ordered(types, TTSSpeakFrame, EndWorkerFrame, EndFrame))
    check("time limit: candidate muted afterwards", mute.active is True)

    seen, mute, _ = await run_through_real_user_aggregator(interrupt=False)
    types = [type(x) for x in seen]
    check("normal finish: closing line, then end request, then pipeline EndFrame (in that order)",
          ordered(types, TTSSpeakFrame, EndWorkerFrame, EndFrame))
    check("normal finish: no interruption sent", InterruptionFrame not in types)


async def frames_after_user_aggregator(strategies, inputs: list[Frame]) -> list[Frame]:
    """Queues inputs through a real user aggregator using the given turn strategies."""
    user_agg, _ = LLMContextAggregatorPair(
        LLMContext(), user_params=LLMUserAggregatorParams(user_turn_strategies=strategies)
    )
    capture = Capture()
    worker = PipelineWorker(Pipeline([user_agg, capture]), enable_rtvi=False, idle_timeout_secs=None)
    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)

    async def feed():
        await asyncio.sleep(0.3)
        for frame in inputs:
            await worker.queue_frames([frame])
            await asyncio.sleep(0.2)
        await worker.queue_frames([EndFrame()])

    asyncio.create_task(feed())
    await asyncio.wait_for(runner.run(), timeout=15)
    return capture.seen


def turn_started(seen: list[Frame]) -> bool:
    return any(isinstance(f, (InterruptionFrame, UserStartedSpeakingFrame)) for f in seen)


async def check_turn_start():
    section("Candidate turn start (late words must not cut Sam off)")
    late_text = TranscriptionFrame(text="and that was the end of it", user_id="", timestamp=now_iso(), finalized=True)
    seen = await frames_after_user_aggregator(candidate_turn_strategies(), [late_text])
    check("late transcript alone does not start a turn or interrupt the bot", not turn_started(seen))

    seen = await frames_after_user_aggregator(candidate_turn_strategies(), [VADUserStartedSpeakingFrame()])
    check("real speech (VAD) still starts a turn and interrupts the bot", turn_started(seen))


def check_voice_config():
    section("Voice config (Gemini slow-start retry)")
    from screener.config import VOICE_CONFIG_PATH, load_voice_config

    vc = load_voice_config()
    check("retry on, first-reply timeout set",
          vc.llm_retry_if_slow_to_start is True and vc.llm_first_reply_timeout_secs > 0,
          f"timeout {vc.llm_first_reply_timeout_secs}s")
    base = json.loads(VOICE_CONFIG_PATH.read_text(encoding="utf-8"))
    bad_cases = {
        "retry flag not true/false": lambda d: d["llm"].__setitem__("retry_if_slow_to_start", "yes"),
        "zero timeout": lambda d: d["llm"].__setitem__("first_reply_timeout_secs", 0),
        "missing timeout": lambda d: d["llm"].pop("first_reply_timeout_secs"),
        "zero requests per minute": lambda d: d["llm"].__setitem__("max_requests_per_minute", 0),
        "negative retry wait": lambda d: d["llm"].__setitem__("post_call_retry_wait_secs", -1),
        "fractional error retries": lambda d: d["llm"].__setitem__("post_call_error_retries", 1.5),
        "missing VAD pause": lambda d: d.pop("vad"),
        "zero VAD pause": lambda d: d["vad"].__setitem__("stop_secs", 0),
        "VAD pause as long as Smart Turn's own 3s cut-off": lambda d: d["vad"].__setitem__("stop_secs", 3),
        "VAD pause as text": lambda d: d["vad"].__setitem__("stop_secs", "0.8"),
    }
    check("candidate pause before Sam may reply is longer than Pipecat's 0.2s default",
          0.2 < vc.vad_stop_secs < 3, f"{vc.vad_stop_secs}s")
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.audio.vad.vad_analyzer import VADParams
    vad = SileroVADAnalyzer(params=VADParams(stop_secs=vc.vad_stop_secs))
    check("Silero accepts the configured pause", vad.params.stop_secs == vc.vad_stop_secs)
    bot_src = (ROOT / "bot.py").read_text(encoding="utf-8")
    check("bot.py passes the configured pause to Silero",
          "SileroVADAnalyzer(params=VADParams(stop_secs=config.vad_stop_secs))" in bot_src)
    with tempfile.TemporaryDirectory() as tmp:
        bom = Path(tmp) / "bom.json"
        bom.write_bytes(b"\xef\xbb\xbf" + VOICE_CONFIG_PATH.read_bytes())
        check("config saved with a UTF-8 BOM (Notepad) still loads", load_voice_config(bom).llm_model == vc.llm_model)
        path = Path(tmp) / "voice.json"
        for name, mutate in bad_cases.items():
            d = json.loads(json.dumps(base))
            mutate(d)
            path.write_text(json.dumps(d), encoding="utf-8")
            try:
                load_voice_config(path)
                check(f"rejects {name}", False)
            except ConfigError:
                check(f"rejects {name}", True)


async def check_gemini_retry():
    """Drives Pipecat's real GoogleLLMService retry code with a fake stream: the
    first request stalls (like the 16s free-tier stalls), the re-sent one is fast.
    No network: _stream_content is replaced, the API key is a dummy."""
    section("Gemini slow-start retry (real Pipecat code, fake stream)")
    import time

    from pipecat.services.google.llm import GoogleLLMService

    timeout = 0.3
    llm = GoogleLLMService(api_key="offline-dummy", retry_on_timeout=True, retry_timeout_secs=timeout)
    attempts = []

    async def fake_stream_content(_context):
        attempts.append(time.monotonic())
        stall = len(attempts) == 1

        async def chunks():
            if stall:
                await asyncio.sleep(5)
            yield "first chunk"

        return chunks()

    llm._stream_content = fake_stream_content
    start = time.monotonic()
    got = [c async for c in llm._stream_response(LLMContext())]
    elapsed = time.monotonic() - start
    check("stalled request is re-sent once", len(attempts) == 2)
    check("reply arrives soon after the timeout, not after the stall",
          got == ["first chunk"] and elapsed < timeout + 1.0, f"{elapsed:.2f}s with a 5s stall")

    attempts.clear()
    llm_off = GoogleLLMService(api_key="offline-dummy", retry_on_timeout=False, retry_timeout_secs=timeout)

    async def fast_stream_content(_context):
        attempts.append(time.monotonic())

        async def chunks():
            yield "first chunk"

        return chunks()

    llm._stream_content = fast_stream_content
    got = [c async for c in llm._stream_response(LLMContext())]
    check("a normal fast reply is not re-sent", len(attempts) == 1 and got == ["first chunk"])
    check("retry can be switched off in config", llm_off._retry_on_timeout is False)


# ---------------------------------------------------------------- simulation (Ticket 02B)
def check_personas():
    section("Personas: the persona model sees the card only")
    import screener.personas as personas
    from screener.personas import build_persona_prompt, list_personas, load_card, load_simulation_config

    sim = load_simulation_config()
    check("simulation.json loads", True, f"persona model {sim.persona_model}, {sim.max_interviewer_turns} interviewer turns")
    check("three personas found, expected.json is not a persona", list_personas() == ["lerato", "pieter", "thandi"])
    for pid in list_personas():
        card = load_card(pid)
        prompt = build_persona_prompt(card, sim)
        check(f"{pid}: prompt has the name and every card value, no unfilled placeholders",
              card["name"] in prompt and all(str(v) in prompt for v in card.values())
              and "{" not in prompt and "}" not in prompt)

    secret = "GROUND-TRUTH-SECRET-7731"
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "probe.json").write_text(json.dumps({
            "card": {"name": "Probe", "salary_stance": "won't say"},
            "ground_truth": {"salary_expectation": secret, "notes": secret},
        }), encoding="utf-8")
        original_dir = personas.PERSONAS_DIR
        personas.PERSONAS_DIR = Path(tmp)
        try:
            card = load_card("probe")
            prompt = build_persona_prompt(card, sim)
        finally:
            personas.PERSONAS_DIR = original_dir
    check("load_card returns the card section only", "ground_truth" not in card and secret not in json.dumps(card))
    check("ground_truth never reaches the persona prompt", secret not in prompt)


def check_interviewer_is_shared():
    section("Voice bot and simulate.py share the interviewer (no copies)")
    sources = {p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8")
               for p in list(ROOT.glob("*.py")) + list((ROOT / "screener").glob("*.py"))}
    builds_service = [n for n, s in sources.items() if "GoogleLLMService(" in s and n != "screener/llm.py"]
    builds_prompt = [n for n, s in sources.items()
                     if "build_interviewer_prompt(" in s and n not in ("screener/llm.py", "screener/interview.py")]
    check("only screener/llm.py creates Gemini services", builds_service == [], ", ".join(builds_service))
    check("only screener/llm.py calls the interviewer prompt builder", builds_prompt == [], ", ".join(builds_prompt))
    check("bot.py and simulate.py both use interviewer_llm()",
          "interviewer_llm(" in sources["bot.py"] and "interviewer_llm(" in sources["simulate.py"])
    check("both use the same opening-line builder",
          "build_opening_line(" in sources["bot.py"] and "build_opening_line(" in sources["screener/simulation.py"])


async def check_simulated_request(cfg):
    section("Simulated interviewer request = voice request (offline conversion)")
    from screener.call_end import end_interview_schema
    from screener.config import load_voice_config
    from screener.interview import build_interviewer_prompt
    from screener.llm import interviewer_llm

    llm = interviewer_llm(load_voice_config(), cfg, "offline-dummy")
    tool = end_interview_schema(cfg.prompt.end_tool_name, cfg.prompt.end_tool_description)
    ctx = LLMContext(messages=[{"role": "assistant", "content": build_opening_line(cfg)},
                               {"role": "user", "content": "I'm a junior developer."}], tools=[tool])
    params = await llm.get_llm_adapter().get_llm_invocation_params(
        ctx, system_instruction=llm._settings.system_instruction,
        ensure_last_message_is_user=llm._should_inject_trailing_user_message())
    tool_names = [f["name"] for t in params["tools"] for f in t.get("function_declarations", [])]
    check("system instruction is the shared interviewer prompt",
          params["system_instruction"] == build_interviewer_prompt(cfg))
    check("end tool is advertised to Gemini", tool_names == [cfg.prompt.end_tool_name])
    check("conversation keeps both turns in order", [m.role for m in params["messages"]] == ["model", "user"])


def fake_interviewer(script: list):
    """Returns an interviewer turn that plays back Reply objects in order."""
    from screener.llm import Reply

    queue = list(script)

    async def turn(messages):
        turn.views.append(messages)
        return queue.pop(0) if queue else Reply(text="And another question?")

    turn.views = []
    return turn


def fake_persona():
    async def turn(messages):
        turn.views.append(messages)
        return f"Answer {len(turn.views)}."

    turn.views = []
    return turn


async def check_simulation_loop(cfg):
    section("Simulated call loop (fake Gemini, no requests)")
    from screener.llm import Reply
    from screener.personas import load_simulation_config
    from screener.simulation import END_REASON_NO_INTERVIEWER_REPLY, run_simulated_call

    sim = load_simulation_config()
    end = cfg.prompt.end_tool_name

    questions = [Reply(text=f"Question {i}?") for i in range(2, 7)] + [Reply(function_calls=[end])]
    interviewer, persona = fake_interviewer(questions), fake_persona()
    result = await run_simulated_call(cfg, sim, interviewer, persona)
    turns = result.transcript.turns
    check("normal finish: ends with the closing line from config",
          result.end_reason == END_REASON_COMPLETE and turns[-1]["text"] == cfg.prompt.closing_line)
    check("starts with the shared opening line", turns[0]["text"] == build_opening_line(cfg))
    check("turns alternate interviewer/candidate, numbered 1..n",
          [t["speaker"] for t in turns[:-1]] == [INTERVIEWER, CANDIDATE] * 6
          and [t["turn"] for t in turns] == list(range(1, len(turns) + 1)))
    check("same transcript format as voice", all(set(t) == {"turn", "speaker", "text", "started_at"} for t in turns))
    check("interviewer sees itself as assistant, candidate as user",
          [m["role"] for m in interviewer.views[0]] == ["assistant", "user"])
    check("persona sees the interviewer as user, itself as assistant",
          [m["role"] for m in persona.views[1]] == ["user", "assistant", "user"])

    interviewer, persona = fake_interviewer([]), fake_persona()
    result = await run_simulated_call(cfg, sim, interviewer, persona)
    turns = result.transcript.turns
    spoken_by_interviewer = sum(t["speaker"] == INTERVIEWER for t in turns)
    check("turn limit: ends with the time-limit goodbye",
          result.end_reason == END_REASON_TIME_LIMIT and turns[-1]["text"] == cfg.prompt.time_limit_goodbye)
    check("turn limit: interviewer spoke max turns, then the goodbye",
          spoken_by_interviewer == sim.max_interviewer_turns + 1, f"{spoken_by_interviewer} interviewer turns")

    interviewer = fake_interviewer([Reply(text="Thanks, that's all.", function_calls=[end])])
    result = await run_simulated_call(cfg, sim, interviewer, fake_persona())
    check("text plus end tool in one reply: text, then the closing line",
          [t["text"] for t in result.transcript.turns[-2:]] == ["Thanks, that's all.", cfg.prompt.closing_line])

    result = await run_simulated_call(cfg, sim, fake_interviewer([Reply()]), fake_persona())
    check("empty interviewer reply stops the run instead of looping",
          result.end_reason == END_REASON_NO_INTERVIEWER_REPLY)

    from screener.call_end import END_REASON_LAST_TOPIC_NO_REPLY
    script = [Reply(text=t.question) for t in cfg.topics[1:]] + [Reply()]
    result = await run_simulated_call(cfg, sim, fake_interviewer(script), fake_persona())
    turns = result.transcript.turns
    check("empty reply after the last topic: closing line, same as the voice bot",
          result.end_reason == END_REASON_LAST_TOPIC_NO_REPLY and turns[-1]["text"] == cfg.prompt.closing_line
          and turns[-2]["speaker"] == CANDIDATE)


async def check_reply_parsing_and_counting():
    section("Gemini reply parsing and request counting (real Pipecat path, fake stream)")
    from google.genai import types

    from pipecat.services.google.llm import GoogleLLMService
    from screener.llm import RequestCounter, reply

    def chunk(*parts):
        return types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(role="model", parts=list(parts)))])

    llm = GoogleLLMService(api_key="offline-dummy")

    async def fake_stream(_ctx):
        async def gen():
            yield chunk(types.Part(text="Let me think about this.", thought=True))
            yield chunk(types.Part(text="Thanks. "))
            yield chunk(types.Part(text="Where are you based?"))
            yield chunk(types.Part(function_call=types.FunctionCall(name="end_interview", args={})))
        return gen()

    llm._stream_content = fake_stream
    counter = RequestCounter(llm)
    r = await reply(llm, LLMContext())
    check("text joined, Gemini's thinking text skipped", r.text == "Thanks. Where are you based?")
    check("tool call captured", r.function_calls == ["end_interview"])
    check("one request counted", counter.count == 1)

    retrying = GoogleLLMService(api_key="offline-dummy", retry_on_timeout=True, retry_timeout_secs=0.2)
    calls = []

    async def stalls_once(_ctx):
        calls.append(1)
        stall = len(calls) == 1

        async def gen():
            if stall:
                await asyncio.sleep(3)
            yield chunk(types.Part(text="Hello."))
        return gen()

    retrying._stream_content = stalls_once
    counter = RequestCounter(retrying)
    r = await reply(retrying, LLMContext())
    check("a slow-start retry counts as two requests", counter.count == 2 and r.text == "Hello.")


async def check_empty_reply_retry(cfg):
    """Gemini sometimes replies with nothing: no words, no tool call (seen after the
    salary answer, which left the voice call silent). Fake streams, no network."""
    section("Empty Gemini reply: one retry, then end after the last topic (fake stream)")
    from google.genai import types

    from pipecat.services.google.llm import GoogleLLMService
    from screener.llm import RequestCounter, _retry_if_empty, interviewer_llm, reply
    from screener.config import load_voice_config

    def chunk(*parts):
        return types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(role="model", parts=list(parts)))])

    empty = [chunk(types.Part(text="Thinking it over.", thought=True)),
             chunk(types.Part(text="", thought_signature=b"sig-of-empty-reply"))]

    def scripted(llm, script):
        """Each request plays the next list of chunks."""
        queue = list(script)

        async def stream(_ctx):
            chunks = queue.pop(0)

            async def gen():
                for c in chunks:
                    yield c
            return gen()

        llm._stream_content = stream

    def service(on_still_empty=None):
        llm = GoogleLLMService(api_key="offline-dummy")
        return _retry_if_empty(llm, on_still_empty)

    llm = service()
    scripted(llm, [empty, [chunk(types.Part(text="Thanks. Where are you based?"))]])
    counter = RequestCounter(llm)
    seen = [c async for c in llm._stream_response(LLMContext())]
    texts = [p.text for c in seen for cand in c.candidates for p in cand.content.parts if p.text and not p.thought]
    signatures = [p.thought_signature for c in seen for cand in c.candidates for p in cand.content.parts if p.thought_signature]
    check("empty reply is re-sent once and the second reply comes through",
          counter.count == 2 and texts == ["Thanks. Where are you based?"])
    check("nothing from the empty reply reaches the pipeline (no stray thought signature)", signatures == [])

    calls = []

    async def on_still_empty():
        calls.append(1)

    llm = service(on_still_empty)
    scripted(llm, [empty, empty])
    counter = RequestCounter(llm)
    r = await reply(llm, LLMContext())
    check("empty twice: stops after one retry and calls the handler once",
          counter.count == 2 and calls == [1] and r.text == "" and r.function_calls == [])

    calls.clear()
    llm = service(on_still_empty)
    scripted(llm, [[chunk(types.Part(text="Hello.")), chunk(types.Part(text="", thought_signature=b"sig"))]])
    counter = RequestCounter(llm)
    seen = [c async for c in llm._stream_response(LLMContext())]
    check("a normal reply is sent once, untouched, handler not called",
          counter.count == 1 and len(seen) == 2 and calls == [])

    llm = service(on_still_empty)
    scripted(llm, [empty, [chunk(types.Part(function_call=types.FunctionCall(name=cfg.prompt.end_tool_name, args={})))]])
    r = await reply(llm, LLMContext())
    check("a retry that calls the end tool counts as a reply", r.function_calls == [cfg.prompt.end_tool_name] and calls == [])

    llm = interviewer_llm(load_voice_config(), cfg, "offline-dummy")
    check("the interviewer service has the empty-reply retry", llm._stream_response.__name__ == "stream_response")

    from screener.interview import last_topic_asked
    last_q = cfg.topics[-1].question
    asked = [build_opening_line(cfg)] + [t.question for t in cfg.topics[1:-1]]
    check("last topic not yet asked: no", last_topic_asked(cfg, asked) is False)
    check("last topic asked with words around it, different case and punctuation: yes",
          last_topic_asked(cfg, asked + [f"Okay. {last_q.upper().replace('?', '')} Take your time."]) is True)

    from screener.call_end import END_REASON_LAST_TOPIC_NO_REPLY
    order: list[str] = []
    worker, mute = FakeWorker(order), WrapUpMuteStrategy()
    ender = CallEnder(mute)
    ender.attach(worker)
    await ender.end(END_REASON_LAST_TOPIC_NO_REPLY, cfg.prompt.closing_line, interrupt=False)
    f = worker.frames
    check("ending after an empty reply: closing line then end-after-audio, reason recorded",
          [type(x) for x in f] == [TTSSpeakFrame, EndWorkerFrame] and f[0].text == cfg.prompt.closing_line
          and ender.reason == END_REASON_LAST_TOPIC_NO_REPLY)

    bot_src = (ROOT / "bot.py").read_text(encoding="utf-8")
    check("bot.py passes its empty-reply handler to interviewer_llm and checks the last topic",
          "on_empty_reply=on_empty_reply" in bot_src and "last_topic_asked(" in bot_src)


# ---------------------------------------------------------------- profile (Ticket 03)
def sample_profile(schema: dict, turn: int = 2, marker: str | None = None) -> dict:
    """A schema-valid profile generated from the schema itself (no field names typed here)."""
    out = {}
    for name, prop in schema["properties"].items():
        if prop["type"] == "object":
            out[name] = {"value": marker or f"{name} text", "evidence": [] if marker else [turn]}
        else:
            item = {k: f"{name} {k}" for k, sub in prop["items"]["properties"].items() if sub.get("type") == "string"}
            out[name] = [] if marker else [{**item, "evidence": [turn]}]
    return out


def write_call(tmp: Path, turns: int = 6) -> Path:
    call_dir = tmp / "call"
    call_dir.mkdir()
    rows = [{"turn": i, "speaker": INTERVIEWER if i % 2 else CANDIDATE, "text": f"line {i}",
             "started_at": now_iso()} for i in range(1, turns + 1)]
    (call_dir / "transcript.json").write_text(json.dumps(rows), encoding="utf-8")
    return call_dir


def fake_generate(replies: list):
    """Plays back raw replies; an Exception instance is raised instead of returned."""
    queue = list(replies)

    async def generate(system, user, schema):
        generate.calls.append((system, user, schema))
        r = queue.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    generate.calls = []
    return generate


def check_profile_schema_and_prompt():
    section("Profile schema is the single source of field names")
    from screener.profile import (
        build_extraction_prompt,
        format_transcript,
        load_extraction_config,
        load_schema,
        schema_for_gemini,
    )

    schema, ext = load_schema(), load_extraction_config()
    names = list(schema["properties"])
    check("profile.schema.json is a valid JSON Schema", True, f"{len(names)} fields")
    check("every field is required", sorted(schema["required"]) == sorted(names))
    prompt = build_extraction_prompt(schema, ext)
    check("extraction prompt lists every schema field with its description",
          all(n in prompt and schema["properties"][n]["description"] in prompt for n in names))
    check("extraction prompt names the not-discussed marker", f'"{ext.not_discussed}"' in prompt)
    check("extraction prompt has no unfilled placeholders", "{" not in prompt and "}" not in prompt)
    sent = schema_for_gemini(schema)
    check("schema sent to Gemini is the same schema minus $schema",
          "$schema" not in sent and sent["properties"] == schema["properties"] and "$schema" in schema)
    text = format_transcript([{"turn": 3, "speaker": CANDIDATE, "text": "Hi.", "started_at": "x"}], ext)
    check("transcript lines carry turn numbers", "[turn 3] candidate: Hi." in text)

    code_files = ["bot.py", "simulate.py", "build_profile.py", "screener/profile.py",
                  "screener/ground_truth.py", "screener/llm.py", "screener/simulation.py"]
    hard_coded = [f"{f}: {n}" for f in code_files for n in names
                  if f'"{n}"' in (ROOT / f).read_text(encoding="utf-8") or f"'{n}'" in (ROOT / f).read_text(encoding="utf-8")]
    check("no code file hard-codes a profile field name", hard_coded == [], ", ".join(hard_coded))
    profile_src = (ROOT / "screener/profile.py").read_text(encoding="utf-8")
    check("profile step never reads call.json or mode (voice = simulated)",
          '"call.json"' not in profile_src and '"mode"' not in profile_src)


async def check_profile_paths():
    section("Profile step: valid, retry, invalid paths (fake Gemini, no requests)")
    from screener.profile import build_profile, load_extraction_config, load_schema

    schema, ext = load_schema(), load_extraction_config()
    good = json.dumps(sample_profile(schema))
    missing_field = sample_profile(schema)
    missing_field.pop(next(iter(schema["properties"])))
    bad = json.dumps(missing_field)

    with tempfile.TemporaryDirectory() as tmp:
        call_dir = write_call(Path(tmp))
        gen = fake_generate([good])
        r = await build_profile(call_dir, gen)
        saved = json.loads((call_dir / "profile.json").read_text(encoding="utf-8"))
        check("valid reply: status valid after 1 attempt, saved to profile.json",
              r["status"] == "valid" and r["attempts"] == 1 and saved["profile"] == json.loads(good))
        check("Gemini is sent the schema as its response schema", gen.calls[0][2]["properties"] == schema["properties"])
        check("clean profile: no evidence errors", r["evidence_errors"] == [])

    with tempfile.TemporaryDirectory() as tmp:
        r = await build_profile(write_call(Path(tmp)), fake_generate(["{not json", good]))
        check("bad first reply: retried once, then valid", r["status"] == "valid" and r["attempts"] == 2)

    with tempfile.TemporaryDirectory() as tmp:
        call_dir = write_call(Path(tmp))
        r = await build_profile(call_dir, fake_generate([bad, bad]))
        saved = json.loads((call_dir / "profile.json").read_text(encoding="utf-8"))
        check("invalid twice: saved with status invalid and the raw reply, no profile",
              saved["status"] == "invalid" and saved["raw_output"] == bad and saved["profile"] is None
              and saved["attempts"] == 2 and saved["validation_errors"])

    with tempfile.TemporaryDirectory() as tmp:
        r = await build_profile(write_call(Path(tmp)), fake_generate([RuntimeError("boom"), RuntimeError("boom")]))
        check("request failing twice: invalid, no crash", r["status"] == "invalid" and "boom" in r["validation_errors"][0])

    broken = json.loads(json.dumps(schema))
    first = broken["required"][0]
    broken["required"][0] = first + "_renamed"
    with tempfile.TemporaryDirectory() as tmp:
        call_dir = write_call(Path(tmp))
        r = await build_profile(call_dir, fake_generate([good, good]), schema=broken)
        check("broken schema (required field renamed): invalid path, raw saved, no crash",
              r["status"] == "invalid" and r["raw_output"] == good and (call_dir / "profile.json").exists())


def check_evidence_rules():
    section("Evidence rules (checked in code)")
    from screener.profile import check_evidence, load_extraction_config, load_schema

    schema, ext = load_schema(), load_extraction_config()
    turns = [{"turn": i, "speaker": INTERVIEWER if i % 2 else CANDIDATE} for i in range(1, 7)]
    obj_field = next(n for n, p in schema["properties"].items() if p["type"] == "object")
    arr_field = next(n for n, p in schema["properties"].items() if p["type"] == "array")

    def problems_for(mutate):
        p = sample_profile(schema)
        mutate(p)
        return check_evidence(p, schema, turns, ext.not_discussed)

    check("all-not-discussed profile: no errors",
          check_evidence(sample_profile(schema, marker=ext.not_discussed), schema, turns, ext.not_discussed) == [])
    probs = problems_for(lambda p: p[obj_field].__setitem__("evidence", [99]))
    check("cited turn that doesn't exist is flagged",
          any(e["turn"] == 99 and "does not exist" in e["problem"] for e in probs))
    probs = problems_for(lambda p: p[obj_field].__setitem__("evidence", []))
    check("fact with no cited turn is flagged", any("cites no turn" in e["problem"] for e in probs))
    probs = problems_for(lambda p: p[obj_field].update(value=ext.not_discussed, evidence=[2]))
    check("not-discussed value that cites turns is flagged", any("marked not discussed" in e["problem"] for e in probs))
    probs = problems_for(lambda p: p[obj_field].__setitem__("evidence", [1, 3]))
    check("evidence citing only interviewer turns is flagged", any("interviewer" in e["problem"] for e in probs))
    probs = problems_for(lambda p: p[arr_field][0].__setitem__("evidence", [42]))
    check("list items are checked too", any(e["field"] == f"{arr_field}[0]" and e["turn"] == 42 for e in probs))


def check_ground_truth():
    section("Ground truth (read only by the checker)")
    import screener.personas as personas
    from screener.ground_truth import check_against_ground_truth, load_ground_truth
    from screener.personas import list_personas, load_card
    from screener.profile import load_schema

    schema = load_schema()
    for pid in list_personas():
        truth = load_ground_truth(pid, schema)
        check(f"{pid}: ground_truth uses schema field names; card loader hides it",
              set(truth) <= set(schema["properties"]) and "ground_truth" not in load_card(pid), f"{len(truth)} fields")
    check("expected.json lists exactly the three personas",
          set(k for k in json.loads((personas.PERSONAS_DIR / "expected.json").read_text(encoding="utf-8")) if not k.startswith("_"))
          == set(list_personas()))

    names = list(schema["properties"])
    obj_field = next(n for n in names if schema["properties"][n]["type"] == "object")
    truth = {obj_field: {"fact": "declined, no number", "all_of": ["declin"], "none_of": ["\\d"]}}
    good = {obj_field: {"value": "Declined to share", "evidence": [2]}}
    bad = {obj_field: {"value": "R50,000 a month", "evidence": [2]}}
    check("checker passes a matching field", check_against_ground_truth(good, truth)[0].passed)
    result = check_against_ground_truth(bad, truth)[0]
    check("checker fails a wrong field and says why",
          not result.passed and "missing" in result.reason and "should not contain" in result.reason)
    evidence_only = {obj_field: {"value": "declined", "evidence": [12345]}}
    check("evidence numbers are not treated as field text",
          check_against_ground_truth(evidence_only, truth)[0].passed)

    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "x.json").write_text(json.dumps({"card": {"name": "X"},
                                                       "ground_truth": {"not_a_field": {"fact": "f"}}}), encoding="utf-8")
        original = personas.PERSONAS_DIR
        import screener.ground_truth as gt
        gt.PERSONAS_DIR = Path(tmp)
        try:
            load_ground_truth("x", schema)
            check("ground_truth with a field not in the schema is rejected", False)
        except ConfigError:
            check("ground_truth with a field not in the schema is rejected", True)
        finally:
            gt.PERSONAS_DIR = original


async def check_rate_limiter():
    section("Gemini pacing (free tier: requests per minute)")
    import time

    from screener.config import load_voice_config
    from screener.llm import RateLimiter, interviewer_llm, limiter_for, persona_llm

    limiter = RateLimiter(per_window=2, window_secs=0.4)
    start = time.monotonic()
    for _ in range(3):
        await limiter.acquire()
    elapsed = time.monotonic() - start
    check("third request in the window waits for a slot instead of failing", 0.35 <= elapsed < 1.5, f"{elapsed:.2f}s")

    voice = load_voice_config()
    check("cap is below Google's free-tier 15 per minute", 0 < voice.llm_max_requests_per_minute < 15,
          f"{voice.llm_max_requests_per_minute}/min")
    check("one shared pacer per model",
          limiter_for("model-a", 5) is limiter_for("model-a", 5) and limiter_for("model-a", 5) is not limiter_for("model-b", 5))

    from pipecat.services.google.llm import GoogleLLMService
    from screener.llm import _paced, reply

    service = GoogleLLMService(api_key="offline-dummy")

    async def fake_network(_ctx):
        async def gen():
            if False:
                yield None
        return gen()

    service._stream_content = fake_network
    _paced(service, RateLimiter(per_window=2, window_secs=0.4))
    start = time.monotonic()
    for _ in range(3):
        await reply(service, LLMContext())
    elapsed = time.monotonic() - start
    check("a paced service's third request waits for a slot", 0.35 <= elapsed < 1.5, f"{elapsed:.2f}s")

    llm = interviewer_llm(voice, load_interview_config(), "offline-dummy")
    persona = persona_llm(voice.llm_model, "x", "offline-dummy", voice.llm_max_requests_per_minute)
    check("interviewer and persona services are both paced",
          llm._stream_content.__name__ == "paced" and persona._stream_content.__name__ == "paced")


# ---------------------------------------------------------------- matching (Ticket 04)
def ratings_reply(schema: dict, cfg, overrides: dict | None = None) -> str:
    """A reply rating every requirement in the schema 'met' (turn 2), with overrides."""
    overrides = overrides or {}
    out = {}
    for role_id, role in schema["properties"].items():
        out[role_id] = {}
        for req_id in role["properties"]:
            rating, evidence = overrides.get((role_id, req_id), (cfg.ratings["met"], [2]))
            out[role_id][req_id] = {"rating": rating, "evidence": evidence, "reason": "x"}
    return json.dumps(out)


def check_roles_config():
    section("Roles and matching config")
    from jsonschema import Draft202012Validator

    from screener.ground_truth import load_expected
    from screener.matching import build_matching_prompt, load_matching_config, load_roles, reply_schema
    from screener.personas import list_personas

    roles, cfg = load_roles(), load_matching_config()
    check("roles.json loads", True, ", ".join(r.id for r in roles))
    for pid in list_personas():
        load_expected(pid, {r.id for r in roles}, set(cfg.outcomes.values()))
    check("every role id and outcome in expected.json exists in roles.json / matching.json", True)
    data_role = next(r for r in roles if r.id == "data_engineer")
    cloud = [q for q in data_role.requirements if "cloud" in q.text.lower()]
    check("data engineer has a cloud must-have whose follow-up question names cloud",
          len(cloud) == 1 and cloud[0].must_have and "cloud" in cloud[0].follow_up_question.lower())

    prompt = build_matching_prompt(roles, cfg)
    check("prompt lists every role and requirement",
          all(r.id in prompt and all(q.id in prompt and q.text in prompt for q in r.requirements) for r in roles))
    check("prompt defines every rating and has no unfilled placeholders",
          all(f'"{label}"' in prompt for label in cfg.ratings.values()) and "{" not in prompt and "}" not in prompt)
    schema = reply_schema(roles, cfg)
    Draft202012Validator.check_schema(schema)
    check("reply schema requires every requirement of every role, ratings from config only",
          all(set(schema["properties"][r.id]["required"]) == {q.id for q in r.requirements} for r in roles)
          and schema["properties"][roles[0].id]["properties"][roles[0].requirements[0].id]["properties"]["rating"]["enum"]
          == list(cfg.ratings.values()))
    src = (ROOT / "screener/matching.py").read_text(encoding="utf-8")
    check("matching reads transcript.json only (never call.json or mode)", '"call.json"' not in src and '"mode"' not in src)


def check_recommendation_rule():
    section("Recommendation rule (computed in code)")
    from screener.matching import Requirement, Role, load_matching_config, recommend

    cfg = load_matching_config()
    met, partly, not_met, unknown = (cfg.ratings[k] for k in ("met", "partly_met", "not_met", "unknown"))
    role = Role("r", "R", "s", (
        Requirement("a", "A", "Ask about A?", True),
        Requirement("b", "B", "Ask about B?", True),
        Requirement("n", "N", "Ask about N?", False),
    ))

    def outcome(a, b, n=met):
        return recommend(role, {"a": a, "b": b, "n": n}, cfg)

    check("all must-haves met -> advance", outcome(met, met) == (cfg.outcomes["advance"], []))
    check("must-have partly met -> advance (spec rule)", outcome(partly, met)[0] == cfg.outcomes["advance"])
    check("must-have unknown -> follow up, asking that requirement's question",
          outcome(met, unknown) == (cfg.outcomes["follow_up"], ["Ask about B?"]))
    check("must-have not met -> not a fit, even with another unknown", outcome(not_met, unknown)[0] == cfg.outcomes["not_a_fit"])
    check("nice-to-have not met doesn't change the outcome", outcome(met, met, not_met)[0] == cfg.outcomes["advance"])


async def check_matching_paths():
    section("Matching step: evidence guard, valid/retry/invalid paths (fake Gemini)")
    from screener.ground_truth import check_against_expected
    from screener.matching import build_matches, load_matching_config, load_roles, reply_schema

    roles, cfg = load_roles(), load_matching_config()
    schema = reply_schema(roles, cfg)
    data_role = next(r for r in roles if r.id == "data_engineer")
    cloud_id = next(q.id for q in data_role.requirements if "cloud" in q.text.lower())

    with tempfile.TemporaryDirectory() as tmp:
        call_dir = write_call(Path(tmp))
        reply = ratings_reply(schema, cfg, {("data_engineer", cloud_id): (cfg.ratings["unknown"], [])})
        r = await build_matches(call_dir, fake_generate([reply]))
        saved = json.loads((call_dir / "matches.json").read_text(encoding="utf-8"))
        de = next(x for x in saved["roles"] if x["role_id"] == "data_engineer")
        check("valid reply: saved, every recommendation pending",
              saved["status"] == "valid" and all(x["recommendation"]["status"] == cfg.pending_status for x in saved["roles"]))
        check("cloud unknown -> data engineer follow up, question names cloud",
              de["recommendation"]["outcome"] == cfg.outcomes["follow_up"]
              and "cloud" in " ".join(de["recommendation"]["follow_up_questions"]).lower())
        expected = {"data_engineer": {"outcome": cfg.outcomes["follow_up"], "follow_up_must_mention": "cloud"}}
        check("expected-outcome checker passes it", all(c.passed for c in check_against_expected(r, expected)))
        wrong = {"data_engineer": {"outcome": cfg.outcomes["advance"]}}
        check("expected-outcome checker fails a different outcome", not check_against_expected(r, wrong)[0].passed)

    with tempfile.TemporaryDirectory() as tmp:
        reply = ratings_reply(schema, cfg, {("data_engineer", cloud_id): (cfg.ratings["met"], [])})
        r = await build_matches(write_call(Path(tmp)), fake_generate([reply]))
        de = next(x for x in r["roles"] if x["role_id"] == "data_engineer")
        q = next(x for x in de["requirements"] if x["id"] == cloud_id)
        check("'met' with no evidence is counted as unknown and flagged",
              q["rating_used"] == cfg.ratings["unknown"] and de["recommendation"]["outcome"] == cfg.outcomes["follow_up"]
              and any(e["requirement"] == cloud_id for e in r["evidence_errors"]))

    with tempfile.TemporaryDirectory() as tmp:
        reply = ratings_reply(schema, cfg, {("data_engineer", cloud_id): (cfg.ratings["not_met"], [1])})
        r = await build_matches(write_call(Path(tmp)), fake_generate([reply]))
        de = next(x for x in r["roles"] if x["role_id"] == "data_engineer")
        check("'not met' citing only the interviewer is counted as unknown (no not-a-fit on a guess)",
              de["recommendation"]["outcome"] == cfg.outcomes["follow_up"])

    with tempfile.TemporaryDirectory() as tmp:
        reply = ratings_reply(schema, cfg, {("data_engineer", cloud_id): (cfg.ratings["met"], [77])})
        r = await build_matches(write_call(Path(tmp)), fake_generate([reply]))
        check("cited turn that doesn't exist is flagged", any("77" in e["problem"] for e in r["evidence_errors"]))

    with tempfile.TemporaryDirectory() as tmp:
        r = await build_matches(write_call(Path(tmp)), fake_generate(["{bad", ratings_reply(schema, cfg)]))
        check("bad first reply: retried once, then valid", r["status"] == "valid" and r["attempts"] == 2)
    import time
    busy = RuntimeError("503 UNAVAILABLE")
    with tempfile.TemporaryDirectory() as tmp:
        start = time.monotonic()
        r = await build_matches(write_call(Path(tmp)),
                                fake_generate([busy, busy, busy, ratings_reply(schema, cfg)]),
                                error_retries=3, error_wait_secs=0.05)
        waited = time.monotonic() - start
        check("three 503s, then success: retried with growing waits (0.05+0.1+0.2s)",
              r["status"] == "valid" and r["attempts"] == 4 and waited >= 0.35, f"waited {waited:.2f}s")
    with tempfile.TemporaryDirectory() as tmp:
        r = await build_matches(write_call(Path(tmp)), fake_generate([busy] * 4), error_retries=3, error_wait_secs=0)
        check("request errors past the limit: invalid after 1 + 3 tries, no crash",
              r["status"] == "invalid" and r["attempts"] == 4 and "503" in r["validation_errors"][0])
    with tempfile.TemporaryDirectory() as tmp:
        r = await build_matches(write_call(Path(tmp)), fake_generate(["{bad", "{bad", ratings_reply(schema, cfg)]),
                                error_retries=3, error_wait_secs=0)
        check("an invalid reply is still retried only once, however many error retries are allowed",
              r["status"] == "invalid" and r["attempts"] == 2)
    with tempfile.TemporaryDirectory() as tmp:
        r = await build_matches(write_call(Path(tmp)), fake_generate([busy, "{bad", ratings_reply(schema, cfg)]),
                                error_retries=3, error_wait_secs=0)
        check("an error doesn't use up the one retry for an invalid reply",
              r["status"] == "valid" and r["attempts"] == 3)

    from screener.postcall import with_error_retries
    calls = []

    async def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise busy
        return "ok"

    got = await with_error_retries("Persona", flaky, error_retries=3, error_wait_secs=0)
    check("simulated turn: 503s are retried, the conversation carries on", got == "ok" and len(calls) == 3)
    calls.clear()

    async def always_busy():
        calls.append(1)
        raise busy

    try:
        await with_error_retries("Interviewer", always_busy, error_retries=2, error_wait_secs=0)
        check("simulated turn: gives up (raises) after the retry limit", False)
    except RuntimeError:
        check("simulated turn: gives up (raises) after the retry limit", len(calls) == 3)
    with tempfile.TemporaryDirectory() as tmp:
        missing = json.loads(ratings_reply(schema, cfg))
        missing.pop(roles[0].id)
        call_dir = write_call(Path(tmp))
        r = await build_matches(call_dir, fake_generate([json.dumps(missing)] * 2))
        check("invalid twice: saved as invalid with the raw reply, no recommendations, no crash",
              r["status"] == "invalid" and r["raw_output"] and r["roles"] == [] and (call_dir / "matches.json").exists())


async def check_roles_edit_changes_outcome():
    section("Editing a must-have in roles.json changes the outcome (no code change)")
    from screener.matching import build_matches, load_matching_config, load_roles, reply_schema

    cfg = load_matching_config()
    raw = json.loads((ROOT / "config/roles.json").read_text(encoding="utf-8"))
    react = next(r for r in raw["roles"] if r["id"] == "react_developer")
    moved = react["nice_to_haves"].pop()
    react["must_haves"].append(moved)  # a nice-to-have becomes a must-have

    with tempfile.TemporaryDirectory() as tmp:
        edited = Path(tmp) / "roles.json"
        edited.write_text(json.dumps(raw), encoding="utf-8")
        before_roles, after_roles = load_roles(), load_roles(edited)
        override = {("react_developer", moved["id"]): (cfg.ratings["not_met"], [2])}
        (Path(tmp) / "before").mkdir()
        (Path(tmp) / "after").mkdir()
        before = await build_matches(write_call(Path(tmp) / "before"),
                                     fake_generate([ratings_reply(reply_schema(before_roles, cfg), cfg, override)]),
                                     roles=before_roles)
        after = await build_matches(write_call(Path(tmp) / "after"),
                                    fake_generate([ratings_reply(reply_schema(after_roles, cfg), cfg, override)]),
                                    roles=after_roles)

    def react_outcome(r):
        return next(x for x in r["roles"] if x["role_id"] == "react_developer")["recommendation"]["outcome"]

    check("same ratings: advance before the edit, not a fit after it",
          react_outcome(before) == cfg.outcomes["advance"] and react_outcome(after) == cfg.outcomes["not_a_fit"],
          f"{react_outcome(before)} -> {react_outcome(after)}")


# ---------------------------------------------------------------- review page (Ticket 05)
def make_review_calls(root: Path, schema: dict, mcfg) -> list[str]:
    """Three fake call folders with transcript, call, profile and matches (no real data)."""
    from screener.matching import load_roles, score

    roles = load_roles()
    ids = []
    for i, started in enumerate(["2026-11-20T09:00:00.000+00:00", "2026-11-22T09:00:00.000+00:00",
                                 "2026-11-21T09:00:00.000+00:00"]):
        call_id = f"2026112{i}-090000-test"
        d = root / call_id
        d.mkdir(parents=True)
        turns = [{"turn": n, "speaker": INTERVIEWER if n % 2 else CANDIDATE, "text": f"line {n}",
                  "started_at": started} for n in range(1, 7)]
        (d / "transcript.json").write_text(json.dumps(turns), encoding="utf-8")
        (d / "call.json").write_text(json.dumps({"call_id": call_id, "mode": "simulated", "started_at": started}),
                                     encoding="utf-8")
        (d / "profile.json").write_text(json.dumps({"status": "valid", "profile": sample_profile(schema),
                                                    "evidence_errors": []}), encoding="utf-8")
        ratings = json.loads(ratings_reply(__import__("screener.matching", fromlist=["reply_schema"])
                                           .reply_schema(roles, mcfg), mcfg))
        scored, _ = score(ratings, roles, turns, mcfg)
        (d / "matches.json").write_text(json.dumps({"status": "valid", "roles": scored}), encoding="utf-8")
        ids.append(call_id)
    bad = root / "20261123-090000-invalid"
    bad.mkdir()
    (bad / "transcript.json").write_text("[]", encoding="utf-8")
    (bad / "matches.json").write_text(json.dumps({"status": "invalid", "roles": []}), encoding="utf-8")
    return ids


def check_review_server():
    section("Review page server (temporary call folders, no real data)")
    from fastapi.testclient import TestClient

    from screener.matching import load_matching_config
    from screener.profile import load_schema
    from screener.review import create_app, load_review_config

    schema, mcfg, rcfg = load_schema(), load_matching_config(), load_review_config()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ids = make_review_calls(root, schema, mcfg)
        client = TestClient(create_app(root))

        page = client.get("/")
        check("serves the single-file page", page.status_code == 200 and "Screening review" in page.text)
        listed = [c["call_id"] for c in client.get("/api/calls").json()]
        check("calls listed newest first", listed[:3] == [ids[1], ids[2], ids[0]], ", ".join(listed))
        detail = client.get(f"/api/calls/{ids[0]}").json()
        check("call detail has transcript, profile and matches",
              len(detail["transcript"]) == 6 and detail["profile"]["status"] == "valid" and detail["matches"]["roles"])
        check("schema endpoint is the real profile schema", client.get("/api/schema").json() == schema)
        cfg = client.get("/api/config").json()
        check("config gives the voice page link and decision words",
              cfg["voice_page_url"] == rcfg.voice_page_url and cfg["decisions"]["approved"] == rcfg.approved)

        role_id = detail["matches"]["roles"][0]["role_id"]
        r = client.post(f"/api/calls/{ids[0]}/decision", json={"role_id": role_id, "decision": rcfg.approved})
        saved = json.loads((root / ids[0] / "matches.json").read_text(encoding="utf-8"))
        rec = next(x for x in saved["roles"] if x["role_id"] == role_id)["recommendation"]
        check("approve: written to matches.json with a timestamp",
              r.status_code == 200 and rec["status"] == rcfg.approved and rec["decided_at"])
        again = client.get(f"/api/calls/{ids[0]}").json()
        check("approve survives a reload",
              next(x for x in again["matches"]["roles"] if x["role_id"] == role_id)["recommendation"]["status"]
              == rcfg.approved)
        others = [x for x in saved["roles"] if x["role_id"] != role_id]
        check("other roles untouched", all(x["recommendation"]["status"] == mcfg.pending_status for x in others))
        client.post(f"/api/calls/{ids[0]}/decision", json={"role_id": role_id, "decision": mcfg.pending_status})
        saved = json.loads((root / ids[0] / "matches.json").read_text(encoding="utf-8"))
        rec = next(x for x in saved["roles"] if x["role_id"] == role_id)["recommendation"]
        check("undo: back to pending, timestamp cleared", rec["status"] == mcfg.pending_status and rec["decided_at"] is None)

        check("unknown decision word rejected",
              client.post(f"/api/calls/{ids[0]}/decision", json={"role_id": role_id, "decision": "hire"}).status_code == 400)
        check("unknown role rejected",
              client.post(f"/api/calls/{ids[0]}/decision", json={"role_id": "nope", "decision": rcfg.approved}).status_code == 404)
        check("decision on a call with invalid matches refused",
              client.post("/api/calls/20261123-090000-invalid/decision",
                          json={"role_id": role_id, "decision": rcfg.approved}).status_code == 409)
        check("unknown call: 404", client.get("/api/calls/20990101-000000-none").status_code == 404)
        check("path tricks in the call id are refused",
              client.get("/api/calls/..%5C..%5Cconfig").status_code in (400, 404)
              and client.get("/api/calls/.env").status_code in (400, 404))

    html = (ROOT / "review/review.html").read_text(encoding="utf-8")
    quoted = [n for n in schema["properties"] if any(f"{q}{n}{q}" in html for q in ('"', "'", "`"))]
    check("review page hard-codes no profile field name", quoted == [], ", ".join(quoted))
    check("review page inserts data as text, never innerHTML", "innerHTML" not in html and "insertAdjacentHTML" not in html)
    check("review page is one file with no external scripts or frameworks",
          "<script src" not in html and "import " not in html.split("<script>")[1])


async def settle():
    """Pipecat runs event handlers as tasks; let them finish."""
    for _ in range(5):
        await asyncio.sleep(0)


async def check_usage_log():
    section("Ticket 06: usage log and monthly totals")
    from pipecat.frames.frames import MetricsFrame
    from pipecat.metrics.metrics import STTUsage, STTUsageMetricsData, TTSUsageMetricsData
    from pipecat.observers.base_observer import FramePushed
    from pipecat.observers.user_bot_latency_observer import LatencyBreakdown, MeasuredFrom

    from screener.latency import LatencyLog
    from screener.usage import (
        COLUMNS,
        UsageMeter,
        append_usage_row,
        describe_totals,
        load_usage_limits,
        read_usage,
        usage_row,
    )

    # Usage arrives the way Pipecat's services send it: MetricsFrames seen by ServiceMetricsObserver.
    meter = UsageMeter()
    src, dst = FrameProcessor(), FrameProcessor()
    for data in (
        STTUsageMetricsData(processor="DeepgramSTTService#0", model="m", value=STTUsage(audio_seconds=22.9)),
        TTSUsageMetricsData(processor="ElevenLabsTTSService#0", model="m", value=52),
        STTUsageMetricsData(processor="DeepgramSTTService#0", model="m", value=STTUsage(audio_seconds=13.44)),
        TTSUsageMetricsData(processor="ElevenLabsTTSService#0", model="m", value=28),
    ):
        await meter.observer.on_push_frame(
            FramePushed(source=src, destination=dst, frame=MetricsFrame(data=[data]),
                        direction=FrameDirection.DOWNSTREAM, timestamp=0))
    await settle()
    check("usage meter sums Deepgram audio seconds from Pipecat's STT usage metrics",
          abs(meter.deepgram_audio_seconds - 36.34) < 1e-6, f"{meter.deepgram_audio_seconds}")
    check("usage meter sums ElevenLabs characters from Pipecat's TTS usage metrics",
          meter.elevenlabs_characters == 80, f"{meter.elevenlabs_characters}")

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)

        # Latency log keeps each turn's value for the median.
        lat = LatencyLog("test", path=tmp / "latency.log")
        breakdown = LatencyBreakdown.model_construct(measured_from=MeasuredFrom.USER_SILENCE, contributions=[])
        for secs in (1.2, 3.0, 1.8):
            await lat.observer._call_event_handler("on_latency_measured", secs)
            await settle()
            await lat.observer._call_event_handler("on_latency_breakdown", breakdown)
            await settle()
        check("latency log keeps one value per user turn for the usage log",
              lat.latencies_secs == [1.2, 3.0, 1.8], f"{lat.latencies_secs}")

        log = tmp / "usage.csv"
        voice = usage_row(call_id="20261124-101500", mode="voice", started_at="2026-11-24T08:15:00.000+00:00",
                          call_seconds=187.44, deepgram_audio_seconds=meter.deepgram_audio_seconds,
                          elevenlabs_characters=meter.elevenlabs_characters, gemini_requests=17,
                          latencies_secs=lat.latencies_secs)
        sim = usage_row(call_id="20261124-111500-sim-thandi", mode="simulated",
                        started_at="2026-11-24T09:15:00.000+00:00", call_seconds=95.0,
                        deepgram_audio_seconds=0.0, elevenlabs_characters=0, gemini_requests=28, latencies_secs=[])
        old = {**sim, "date": "2026-10-30", "call_id": "20261030-sim-old", "gemini_requests": 30}
        for row in (voice, sim, old):
            append_usage_row(row, path=log)
        lines = log.read_text(encoding="utf-8").splitlines()
        rows = read_usage(log)
        check("usage.csv gets one header line and one row per call",
              lines[0] == ",".join(COLUMNS) and len(lines) == 4 and len(rows) == 3, f"{len(lines)} lines")
        filled = [c for c in ("date", "call_seconds", "deepgram_audio_seconds", "elevenlabs_characters",
                              "gemini_requests", "median_latency_secs") if rows[0][c] in ("", None)]
        check("a voice call's row has all six values filled", filled == [], ", ".join(filled))
        check("voice row values are right (median latency 1.8s, 36.3s audio, 80 characters)",
              rows[0]["median_latency_secs"] == "1.8" and rows[0]["deepgram_audio_seconds"] == "36.3"
              and rows[0]["elevenlabs_characters"] == "80" and rows[0]["call_seconds"] == "187.4",
              f"{rows[0]}")
        try:
            append_usage_row({k: v for k, v in voice.items() if k != "gemini_requests"}, path=log)
            check("a row missing a column is refused", False)
        except ValueError:
            check("a row missing a column is refused", True)

        limits = load_usage_limits()
        report = "\n".join(describe_totals(rows, limits, "2026-11", rows[0]["date"]))
        check("monthly totals count only this month's calls",
              "Calls logged: 2 (1 simulated, 1 voice)" in report and "This month: 45 requests" in report)
        check("today's Gemini count is shown against the daily limit",
              f"Today: 45 of about {limits.gemini_requests_per_day} per day" in report)
        check("ElevenLabs characters are shown against the monthly credits",
              f"of {limits.elevenlabs_credits_per_month:,} credits" in report and "This month: 80 characters" in report)

        bad = tmp / "usage.json"
        cfg = json.loads((ROOT / "config/usage.json").read_text(encoding="utf-8"))
        cfg["elevenlabs"]["credits_per_month"] = 0
        bad.write_text(json.dumps(cfg), encoding="utf-8")
        try:
            load_usage_limits(bad)
            check("a zero limit in usage.json is refused", False)
        except ConfigError:
            check("a zero limit in usage.json is refused", True)

    bot_src = (ROOT / "bot.py").read_text(encoding="utf-8")
    sim_src = (ROOT / "simulate.py").read_text(encoding="utf-8")
    check("voice bot counts usage and appends a row after each call",
          "usage.observer" in bot_src and "RequestCounter(llm)" in bot_src and "append_usage_row(row)" in bot_src)
    check("simulate.py appends a row for finished and failed runs", sim_src.count("log_usage(") == 3)


async def main():
    check_voice_config()
    await check_gemini_retry()
    cfg = check_interview_config()
    check_config_validation()
    check_transcript(build_opening_line(cfg))
    await check_normal_finish_hangup(cfg)
    await check_time_limit_hangup(cfg)
    await check_real_aggregator()
    await check_turn_start()
    check_personas()
    check_interviewer_is_shared()
    await check_simulated_request(cfg)
    await check_simulation_loop(cfg)
    await check_reply_parsing_and_counting()
    await check_empty_reply_retry(cfg)
    await check_rate_limiter()
    check_profile_schema_and_prompt()
    await check_profile_paths()
    check_evidence_rules()
    check_ground_truth()
    check_roles_config()
    check_recommendation_rule()
    await check_matching_paths()
    await check_roles_edit_changes_outcome()
    check_review_server()
    await check_usage_log()
    print(f"\n{sum(results)}/{len(results)} passed")
    return all(results)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
