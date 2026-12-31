"""陪练图节点。

先评估、后回复：客户态度由 evaluate_turn 更新后的信任值决定，客户 Agent 不能自行“被说服”。
"""

import asyncio

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.runtime import Runtime
from langgraph.types import interrupt

from app.core.errors import UpstreamError
from app.graph import rules
from app.graph.schemas import CoachOutput, TurnEvaluation
from app.graph.state import PracticeContext, PracticeState
from app.prompts.coach import coach_messages_text
from app.prompts.customer import customer_system
from app.prompts.evaluator import evaluator_messages_text
from app.prompts.hint import hint_messages_text
from app.services.memory import describe_profile, load_profile, save_practice_result
from app.services.scenarios import Rubric, Scenario


def _seq(state: PracticeState) -> int:
    return len(state.get("transcript", []))


_SENTENCE_END = tuple("。！？!?~…")


def _coach_timeout(ctx: PracticeContext) -> float:
    cfg = ctx.llm.cfg
    configured = cfg.for_purpose("coach").timeout_seconds or cfg.timeout_seconds
    return max(90.0, float(configured))


def _customer_fallback(scenario: Scenario, status: str, redirect: str) -> str:
    return {
        "deal": scenario.deal_line,
        "hangup": scenario.hangup_line,
        "max_turns": "我这会儿还有事，咱们下次再说吧。",
    }.get(status, redirect)


async def _stream_customer_reply(
    ctx: PracticeContext,
    runtime: Runtime[PracticeContext],
    messages: list,
    fallback: str,
) -> str:
    """边生成边推送客户回复；一旦检测出戏，改为兜底话术，避免把模型身份发给前端。"""
    pieces: list[str] = []
    pending = ""
    emitted = False
    tainted = False
    async for piece in ctx.llm.stream_text("customer", messages):
        if not piece:
            continue
        pieces.append(piece)
        if tainted:
            continue
        pending += piece
        snapshot = "".join(pieces)
        if rules.leaves_customer_role(snapshot):
            tainted = True
            continue
        if not emitted and len(pending) < 12 and not pending.endswith(_SENTENCE_END):
            continue
        runtime.stream_writer({"type": "token", "text": pending})
        pending = ""
        emitted = True
    text = "".join(pieces).strip()
    if not text or rules.leaves_customer_role(text):
        runtime.stream_writer({"type": "rewrite" if emitted else "token", "text": fallback})
        return fallback
    if pending:
        runtime.stream_writer({"type": "token", "text": pending})
    elif not emitted:
        runtime.stream_writer({"type": "token", "text": text})
    return text


def _scenario(state: PracticeState, ctx: PracticeContext) -> Scenario:
    if snapshot := state.get("scenario_snapshot"):
        return Scenario.model_validate(snapshot["scenario"])
    return ctx.scenarios.get(state["scenario_id"])


def _rubric(state: PracticeState, ctx: PracticeContext, scenario: Scenario) -> Rubric:
    if snapshot := state.get("scenario_snapshot"):
        return Rubric.model_validate(snapshot["rubric"])
    return ctx.scenarios.rubric_for(scenario)


async def init_scenario(state: PracticeState, runtime: Runtime[PracticeContext]) -> dict:
    scenario = _scenario(state, runtime.context)
    r = scenario.state_rules
    update: dict = {
        "trust": r.initial_trust,
        "trust_curve": [r.initial_trust],
        "open_objections": [o.id for o in scenario.persona.objections],
        "resolved_objections": [],
        "turn": 0,
        "hints_used": 0,
        "inner_thoughts": [],
        "status": "ongoing",
        "pending": None,
        "last_hint": None,
        "report": None,
    }
    if scenario.opening.speaker == "customer" and scenario.opening.line:
        line = scenario.opening.line
        update["messages"] = [AIMessage(content=line)]
        update["transcript"] = [{"seq": 0, "role": "customer", "turn": 0, "content": line}]
    return update


async def wait_input(state: PracticeState) -> dict:
    """中断等待员工操作：{"type": "message", "text": ...} / {"type": "hint"} / {"type": "end"}。"""
    payload = interrupt({"await": "input", "turn": state.get("turn", 0)})
    return {"pending": payload}


def route_input(state: PracticeState) -> str:
    match (state.get("pending") or {}).get("type"):
        case "message":
            return "evaluate_turn"
        case "hint":
            return "hint"
        case _:
            return "coach_report"


async def evaluate_turn(state: PracticeState, runtime: Runtime[PracticeContext]) -> dict:
    ctx = runtime.context
    scenario = _scenario(state, ctx)
    said = state["pending"]["text"].strip()
    if rules.clearly_off_topic(said):
        return _off_topic_turn(state, said)
    turn = state["turn"] + 1
    rubric = _rubric(state, ctx, scenario)
    system, user = evaluator_messages_text(
        scenario,
        state["trust"],
        state["open_objections"],
        state.get("transcript", []),
        said,
        rubric.red_lines,
    )
    ev = await ctx.llm.structured(
        "evaluator", [SystemMessage(content=system), HumanMessage(content=user)], TurnEvaluation
    )
    if not ev.is_relevant:
        return _off_topic_turn(state, said)
    red_line = (ev.red_line or "").strip() or None if rubric.red_lines else None
    if red_line and ev.trust_delta > -20:
        ev = ev.model_copy(update={"trust_delta": -20})
    o = rules.apply_evaluation(scenario, state["trust"], state["open_objections"], turn, ev)
    thought = {
        "turn": turn,
        "trust_before": o.trust_before,
        "trust_after": o.trust_after,
        "delta": o.delta,
        "thought": ev.inner_thought,
        "behaviors": ev.behaviors,
        "resolved": o.resolved,
        "red_line": red_line,
    }
    return {
        "turn": turn,
        "trust": o.trust_after,
        "trust_curve": [*state["trust_curve"], o.trust_after],
        "open_objections": o.open_objections,
        "resolved_objections": [*state["resolved_objections"], *o.resolved],
        "status": o.status,
        "inner_thoughts": [*state["inner_thoughts"], thought],
        "messages": [HumanMessage(content=said)],
        "transcript": [
            {
                "seq": _seq(state),
                "role": "user",
                "turn": turn,
                "content": said,
                "trust_delta": o.delta,
                "trust_after": o.trust_after,
                "inner_thought": ev.inner_thought,
                "meta": {"behaviors": ev.behaviors, "resolved": o.resolved, "red_line": red_line},
            }
        ],
        "pending": None,
    }


def _off_topic_turn(state: PracticeState, said: str) -> dict:
    return {
        "pending": None,
        "transcript": [
            {
                "seq": _seq(state),
                "role": "user",
                "turn": state["turn"],
                "content": said,
                "meta": {"off_topic": True},
            }
        ],
    }


async def customer_reply(state: PracticeState, runtime: Runtime[PracticeContext]) -> dict:
    ctx = runtime.context
    scenario = _scenario(state, ctx)
    redirect = "咱们还是说正事吧，你刚才是想跟我确认什么？"
    off_topic = state["transcript"][-1].get("meta", {}).get("off_topic", False)
    text = "这个先不聊。你打这通电话是想跟我确认什么？"
    if not off_topic:
        system = customer_system(
            scenario, state["trust"], state["open_objections"], state["resolved_objections"], state["status"]
        )
        text = await _stream_customer_reply(
            ctx,
            runtime,
            [SystemMessage(content=system), *state["messages"][-13:]],
            _customer_fallback(scenario, state["status"], redirect),
        )
    else:
        runtime.stream_writer({"type": "token", "text": text})
    update = {
        "transcript": [{"seq": _seq(state), "role": "customer", "turn": state["turn"], "content": text}]
    }
    if not off_topic:
        update["messages"] = [AIMessage(content=text)]
    return update


def check_end(state: PracticeState) -> str:
    return "wait_input" if state["status"] == "ongoing" else "coach_report"


async def _references(ctx: PracticeContext, query: str, scenario_id: str, k: int = 3) -> list:
    return await ctx.knowledge.search(query, scenario_id, k) if ctx.knowledge else []


async def hint(state: PracticeState, runtime: Runtime[PracticeContext]) -> dict:
    ctx = runtime.context
    scenario = _scenario(state, ctx)
    rubric = _rubric(state, ctx, scenario)
    transcript = state.get("transcript", [])
    recent = [
        t["content"][:240]
        for t in transcript
        if t["role"] in {"user", "customer"} and not (t.get("meta") or {}).get("off_topic")
    ][-4:]
    open_texts = " ".join(o.text for oid in state["open_objections"] if (o := scenario.objection(oid)))
    refs = await _references(
        ctx, " ".join([scenario.name, scenario.goal, open_texts, *recent]), scenario.id, 4
    )
    profile = describe_profile(await load_profile(runtime.store, state["user_id"]))
    system, user = hint_messages_text(scenario, rubric, state["open_objections"], transcript, refs, profile)
    text = (await ctx.llm.text("hint", [SystemMessage(content=system), HumanMessage(content=user)])).strip()
    if not text:
        raise UpstreamError("教练提示生成失败，请再点一次求助")
    runtime.stream_writer({"type": "hint", "text": text})
    return {
        "hints_used": state["hints_used"] + 1,
        "last_hint": text,
        "transcript": [{"seq": _seq(state), "role": "hint", "turn": state["turn"], "content": text}],
        "pending": None,
    }


async def coach_report(state: PracticeState, runtime: Runtime[PracticeContext]) -> dict:
    ctx = runtime.context
    scenario = _scenario(state, ctx)
    rubric = _rubric(state, ctx, scenario)
    status = "user_end" if state["status"] == "ongoing" else state["status"]
    runtime.stream_writer({"type": "status", "status": status})
    base = {
        "scenario_id": scenario.id,
        "scenario_name": scenario.name,
        "rubric": rubric.name,
        "outcome": status,
        "turns": state["turn"],
        "hints_used": state["hints_used"],
        "trust_curve": state["trust_curve"],
        "inner_thoughts": state["inner_thoughts"],
    }
    if state["turn"] == 0:
        report = {
            **base,
            "total_score": 0,
            "summary": "本次没有进行有效对话，再来一次吧！",
            "dimension_scores": [
                {"name": d.name, "score": 1, "comment": "未进行对话"} for d in rubric.dimensions
            ],
            "highlights": ["愿意开始尝试就是第一步"],
            "improvements": ["大胆开口，先从礼貌开场和一个开放式问题开始"],
            "turn_reviews": [],
            "references": [],
            "red_lines": [],
        }
    else:
        user_lines = " ".join(t["content"] for t in state.get("transcript", []) if t["role"] == "user")
        refs = await _references(ctx, f"{scenario.goal} {user_lines[-300:]}", scenario.id, 3)
        profile = describe_profile(await load_profile(runtime.store, state["user_id"]))
        system, user = coach_messages_text(scenario, rubric, {**state, "status": status}, refs, profile)
        try:
            async with asyncio.timeout(_coach_timeout(ctx)):
                out = await ctx.llm.structured(
                    "coach", [SystemMessage(content=system), HumanMessage(content=user)], CoachOutput
                )
        except TimeoutError as exc:
            raise UpstreamError("评分等待超时，请重试评分") from exc
        dims = rules.normalize_dimensions(rubric, out)
        violations = (
            rules.red_line_violations(state["inner_thoughts"], out.red_line_violations)
            if rubric.red_lines
            else []
        )
        report = {
            **base,
            "total_score": rules.total_score(rubric, dims, state["hints_used"], bool(violations)),
            "summary": out.summary,
            "dimension_scores": [d.model_dump() for d in dims],
            "highlights": out.highlights or ["坚持完成了整场对练"],
            "improvements": out.improvements,
            "turn_reviews": [r.model_dump() for r in out.turn_reviews],
            "references": [s.title for s in refs],
            "red_lines": violations,
        }
        await save_practice_result(runtime.store, state["user_id"], scenario.id, report)
    runtime.stream_writer({"type": "report_ready", "total_score": report["total_score"]})
    return {"status": status, "report": report, "pending": None}
