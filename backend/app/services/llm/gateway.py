"""模型封装层：所有大模型调用的唯一出口。

- 按用途（customer/evaluator/coach/hint）选择模型与温度，便于切换厂商；
- 进入模型前统一做敏感信息脱敏；
- 结构化输出采用 JSON 模式 + Pydantic 校验 + 一次纠错重试，兼容各家 OpenAI 兼容接口；
- 每次调用记录 token 与估算费用（成本统计是比赛汇报重点）。
"""

import json
import logging
import re
import time
from collections.abc import AsyncIterator, Sequence
from functools import cache

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, ValidationError

from app.core.config import Purpose, Settings
from app.core.errors import UpstreamError
from app.services.guard import mask_pii
from app.services.llm.stub import StubChatModel
from app.services.llm.usage import UsageRecord, record_usage, token_cost

logger = logging.getLogger(__name__)
# 千问混合思考模型（qwen3 及以后，含 qwen3.8、qwen4）默认先思考再回复
_QWEN_HYBRID = re.compile(r"qwen-?([3-9]|\d{2,})")
# 这些模型支持 JSON Schema 结构化输出；JSON Object 只保证是 JSON，不保证字段和类型
_JSON_SCHEMA_MODEL = re.compile(r"qwen-?(?:4|3\.[7-9])|deepseek-v4")


def reply_text(content: object) -> str:
    """取出回复正文。思考内容在 reasoning_content 中，不属于回复。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block if isinstance(block, str) else str(block.get("text") or "")
            for block in content
            if isinstance(block, str) or (isinstance(block, dict) and block.get("type", "text") == "text")
        )
    return ""


def _extract_json(text: str) -> str:
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("输出中没有 JSON 对象")
    return text[start : end + 1]


class LLMGateway:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.cfg = settings.llm

    def model_name(self, purpose: Purpose) -> str:
        if self.cfg.provider == "stub":
            return "stub"
        return self.cfg.for_purpose(purpose).model or self.cfg.model

    @cache  # noqa: B019 - 网关为进程级单例
    def chat_model(self, purpose: Purpose, *, token_limit: bool = True) -> BaseChatModel:
        pc = self.cfg.for_purpose(purpose)
        if self.cfg.provider == "stub":
            return StubChatModel(purpose=purpose)
        from langchain_openai import ChatOpenAI

        extra_body = {
            **({"max_tokens": pc.max_tokens} if token_limit and pc.max_tokens else {}),
            **(self.cfg.extra_body or {}),
            **(pc.extra_body or {}),
        }
        # 混合思考模型默认先深度思考，对练会被拖慢，思考还会占满 max_tokens 导致正文为空；未显式配置时关闭。
        if _QWEN_HYBRID.search(self.model_name(purpose).lower()) and "enable_thinking" not in extra_body:
            extra_body["enable_thinking"] = False
        return ChatOpenAI(
            model=self.model_name(purpose),
            base_url=self.cfg.base_url or None,
            api_key=self.cfg.api_key or None,
            temperature=pc.temperature,
            timeout=pc.timeout_seconds or self.cfg.timeout_seconds,
            max_retries=self.cfg.max_retries,
            stream_usage=True,
            # 国内厂商普遍只识别 max_tokens（不识别 max_completion_tokens），经 extra_body 直传
            extra_body=extra_body,
        )

    def _prepare(self, messages: Sequence[BaseMessage]) -> list[BaseMessage]:
        if not self.settings.mask_pii:
            return list(messages)
        return [
            m.model_copy(update={"content": mask_pii(m.content)}) if isinstance(m.content, str) else m
            for m in messages
        ]

    def _record(self, purpose: Purpose, msg: AIMessage | AIMessageChunk | None, started: float) -> None:
        usage = (msg.usage_metadata if msg is not None else None) or {}
        model = self.model_name(purpose)
        pt, ct = usage.get("input_tokens", 0), usage.get("output_tokens", 0)
        record_usage(
            UsageRecord(
                purpose=purpose,
                model=model,
                prompt_tokens=pt,
                completion_tokens=ct,
                cost_yuan=token_cost(self.cfg.pricing.get(model), pt, ct),
                latency_ms=int((time.perf_counter() - started) * 1000),
            )
        )

    async def stream_text(self, purpose: Purpose, messages: Sequence[BaseMessage]) -> AsyncIterator[str]:
        started = time.perf_counter()
        full: AIMessageChunk | None = None
        try:
            async for chunk in self.chat_model(purpose).astream(self._prepare(messages)):
                full = chunk if full is None else full + chunk
                if piece := reply_text(chunk.content):
                    yield piece
        except Exception as exc:
            logger.exception("模型流式调用失败 purpose=%s", purpose)
            raise UpstreamError("AI 服务暂时不可用，请稍后重试") from exc
        finally:
            self._record(purpose, full, started)
        # 客户回复节点会在没有正文时改用兜底话术
        if full is None or not reply_text(full.content).strip():
            self._log_empty(purpose, full)

    async def text(self, purpose: Purpose, messages: Sequence[BaseMessage]) -> str:
        return await self._invoke(purpose, self._prepare(messages))

    async def _invoke(
        self, purpose: Purpose, messages: list[BaseMessage], *, token_limit: bool = True, **bind
    ) -> str:
        started = time.perf_counter()
        model = self.chat_model(purpose, token_limit=token_limit)
        msg = None
        try:
            msg = await (model.bind(**bind) if bind else model).ainvoke(messages)
        except Exception as exc:
            logger.exception("模型调用失败 purpose=%s", purpose)
            raise UpstreamError("AI 服务暂时不可用，请稍后重试") from exc
        finally:
            self._record(purpose, msg, started)
        text = reply_text(msg.content)
        if not text.strip():
            meta = self._log_empty(purpose, msg)
            if meta.get("finish_reason") == "length":
                raise UpstreamError("AI 输出达到长度上限，请重试")
            raise UpstreamError("AI 没有返回内容，请重试")
        return text

    def _log_empty(self, purpose: Purpose, msg: AIMessage | AIMessageChunk | None) -> dict:
        meta = msg.response_metadata if msg is not None else {}
        reasoning = msg.additional_kwargs.get("reasoning_content") if msg is not None else ""
        logger.warning(
            "模型未返回正文 purpose=%s model=%s finish_reason=%s reasoning_chars=%s",
            purpose,
            self.model_name(purpose),
            meta.get("finish_reason"),
            len(str(reasoning or "")),
        )
        return meta

    def _structured_formats(self, purpose: Purpose, schema: type[BaseModel]) -> list[dict]:
        if self.cfg.provider == "stub":
            return [{}]
        json_object = {"response_format": {"type": "json_object"}}
        if not _JSON_SCHEMA_MODEL.search(self.model_name(purpose).lower()):
            return [json_object]
        return [
            {
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": schema.__name__,
                        "strict": True,
                        "schema": schema.model_json_schema(),
                    },
                }
            },
            json_object,
        ]

    async def structured[T: BaseModel](
        self, purpose: Purpose, messages: Sequence[BaseMessage], schema: type[T], retries: int = 1
    ) -> T:
        schema_text = json.dumps(schema.model_json_schema(), ensure_ascii=False)
        instruction = SystemMessage(
            content=f"只输出一个 JSON 对象，不要输出任何解释或 Markdown 代码块。JSON 必须符合以下 JSON Schema：\n{schema_text}"
        )
        base = [*self._prepare(messages), instruction]
        formats = self._structured_formats(purpose, schema)
        last_err: Exception | None = None
        for index, bind in enumerate(formats):
            convo = list(base)
            for _ in range(retries + 1):
                try:
                    # 结构化输出不能设 max_tokens，截断后的 JSON 无法解析
                    raw = await self._invoke(purpose, convo, token_limit=False, **bind)
                except UpstreamError as exc:
                    last_err = exc
                    if index + 1 < len(formats):
                        logger.warning("JSON Schema 调用失败，改用 JSON Object purpose=%s", purpose)
                        break
                    raise
                try:
                    return schema.model_validate_json(_extract_json(raw))
                except (ValueError, ValidationError) as exc:
                    last_err = exc
                    logger.warning("结构化输出解析失败 purpose=%s: %s", purpose, str(exc)[:200])
                    convo = [
                        *convo,
                        AIMessage(content=raw),
                        HumanMessage(
                            content=f"上次输出不符合要求：{str(exc)[:300]}。请重新只输出合法 JSON。"
                        ),
                    ]
            else:
                if index + 1 < len(formats):
                    logger.warning("JSON Schema 结果不符合结构，改用 JSON Object purpose=%s", purpose)
        raise UpstreamError("AI 输出格式异常，请重试") from last_err
