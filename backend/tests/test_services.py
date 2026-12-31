import pytest
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel

from app.core.config import ModelPrice, Settings
from app.core.errors import UpstreamError
from app.services.guard import mask_pii
from app.services.llm import LLMGateway, usage_scope
from app.services.llm.gateway import reply_text
from app.services.llm.usage import token_cost
from app.services.scenarios import ScenarioRegistry


def test_all_scenarios_valid(registry: ScenarioRegistry):
    assert {"S01", "S02", "S03"} <= set(registry.scenarios)
    for s in registry.scenarios.values():
        assert registry.rubric_for(s).dimensions
        assert s.key_objection_ids, f"{s.id} 至少需要一个关键异议"


def test_mask_pii():
    text = "联系我 13812345678 或 a.b@corp.com，身份证 11010119900307123X，座机 021-12345678"
    masked = mask_pii(text)
    for raw in ["13812345678", "a.b@corp.com", "11010119900307123X", "021-12345678"]:
        assert raw not in masked


def test_token_cost():
    assert float(token_cost(ModelPrice(input=2, output=8), 1_000_000, 500_000)) == 6.0
    assert token_cost(None, 100, 100) == 0


async def test_gateway_masks_pii_and_records_usage(settings: Settings):
    gw = LLMGateway(settings)
    with usage_scope() as usage:
        await gw.text("hint", [HumanMessage(content="客户电话 13812345678")])
    assert usage.records[0].purpose == "hint"
    assert "13812345678" not in gw._prepare([HumanMessage(content="13812345678")])[0].content


class _Strict(BaseModel):
    must_exist: int


async def test_structured_output_failure_raises(settings: Settings):
    gw = LLMGateway(settings)
    with pytest.raises(UpstreamError):
        await gw.structured("hint", [SystemMessage(content="x")], _Strict)


def _openai_gateway(**llm) -> LLMGateway:
    return LLMGateway(Settings(_env_file=None, llm={"provider": "openai", "api_key": "x", **llm}))


@pytest.mark.parametrize(
    ("model", "thinking"),
    [
        ("qwen4-max", False),
        ("qwen3.8-flash", False),
        ("Qwen3-Max", False),
        ("qwen-plus", None),
        ("deepseek-chat", None),
    ],
)
def test_hybrid_qwen_thinking_off_unless_configured(model: str, thinking: bool | None):
    body = _openai_gateway(model=model).chat_model("coach").extra_body
    assert body.get("enable_thinking") is thinking


def test_explicit_thinking_setting_is_kept():
    gw = _openai_gateway(model="qwen4-max", coach={"extra_body": {"enable_thinking": True}})
    assert gw.chat_model("coach").extra_body["enable_thinking"] is True
    assert gw.chat_model("hint").extra_body["enable_thinking"] is False


def test_reply_text_ignores_reasoning_blocks():
    assert reply_text("下一句") == "下一句"
    assert reply_text([{"type": "reasoning", "text": "先想想"}, {"type": "text", "text": "您好"}]) == "您好"
    assert reply_text(None) == ""


class _FixedModel:
    def __init__(self, message):
        self.message = message

    async def ainvoke(self, messages):
        return self.message

    async def astream(self, messages):
        yield self.message


@pytest.mark.parametrize("finish_reason", ["stop", "length"])
async def test_reasoning_only_reply_raises(monkeypatch: pytest.MonkeyPatch, finish_reason: str):
    from langchain_core.messages import AIMessage

    gw = _openai_gateway(model="qwen4-max")
    message = AIMessage(
        content="",
        additional_kwargs={"reasoning_content": "先分析客户的诉求……"},
        response_metadata={"finish_reason": finish_reason},
    )
    monkeypatch.setattr(gw, "chat_model", lambda purpose, **_: _FixedModel(message))
    with usage_scope() as usage, pytest.raises(UpstreamError, match="长度上限|没有返回内容"):
        await gw.text("hint", [HumanMessage(content="下一句怎么说")])
    assert usage.records[0].purpose == "hint"
    assert [piece async for piece in gw.stream_text("customer", [HumanMessage(content="你好")])] == []


def test_structured_call_drops_token_limit_and_uses_schema():
    gw = _openai_gateway(model="qwen4-max", coach={"max_tokens": 3000})
    assert gw.chat_model("coach").extra_body["max_tokens"] == 3000
    assert "max_tokens" not in gw.chat_model("coach", token_limit=False).extra_body
    schema_bind, json_bind = gw._structured_formats("coach", _Strict)
    assert schema_bind["response_format"]["type"] == "json_schema"
    assert schema_bind["response_format"]["json_schema"]["name"] == "_Strict"
    assert json_bind["response_format"]["type"] == "json_object"
    assert _openai_gateway(model="deepseek-chat")._structured_formats("coach", _Strict) == [
        {"response_format": {"type": "json_object"}}
    ]
