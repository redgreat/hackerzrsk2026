"""全局配置：唯一入口，全部来自环境变量 / backend/.env（嵌套字段用 `__` 分隔）。"""

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

BACKEND_DIR = Path(__file__).resolve().parents[2]
PROJECT_DIR = BACKEND_DIR.parent
DEFAULT_CONFIG_PATH = PROJECT_DIR / "config" / "config.yml"
DEV_JWT_SECRET = "dev-only-insecure-secret-change-me-in-prod"

Purpose = Literal["customer", "evaluator", "coach", "hint", "analyst", "cleanup"]


class ModelPrice(BaseModel):
    """模型单价：元 / 百万 token。"""

    input: float = 0.0
    output: float = 0.0


class PurposeModel(BaseModel):
    """按用途覆盖模型与温度；model 为空时使用 LLMSettings.model。"""

    model: str | None = None
    temperature: float = 0.3
    max_tokens: int | None = None
    timeout_seconds: float | None = Field(None, gt=0)
    extra_body: dict | None = None


class LLMSettings(BaseModel):
    provider: Literal["stub", "openai"] = "stub"
    base_url: str | None = None
    api_key: str | None = None
    model: str = "deepseek-chat"
    timeout_seconds: float = 60
    max_retries: int = 2
    # 部分厂商（如百炼）需要额外参数，例如 {"enable_thinking": false}
    extra_body: dict | None = None
    customer: PurposeModel = PurposeModel(temperature=0.8, max_tokens=300)
    evaluator: PurposeModel = PurposeModel(temperature=0.1, max_tokens=600)
    coach: PurposeModel = PurposeModel(temperature=0.2, max_tokens=3000)
    hint: PurposeModel = PurposeModel(temperature=0.4, max_tokens=300)
    # 优质录音分析（亮点话术、合规点评、听录音题目、从转写生成练习草稿）
    analyst: PurposeModel = PurposeModel(temperature=0.2, max_tokens=4000, timeout_seconds=180)
    cleanup: PurposeModel = PurposeModel(temperature=0.1, max_tokens=4000, timeout_seconds=180)
    pricing: dict[str, ModelPrice] = Field(
        default_factory=lambda: {"deepseek-chat": ModelPrice(input=2.0, output=8.0)}
    )

    def for_purpose(self, purpose: Purpose) -> PurposeModel:
        return getattr(self, purpose)


class EmbeddingSettings(BaseModel):
    enabled: bool = False
    base_url: str | None = None
    api_key: str | None = None
    model: str = "text-embedding-v3"
    # 需与迁移中 knowledge_chunks.embedding 的维度一致
    dimensions: int = 1024


class SpeechSettings(BaseModel):
    asr_provider: Literal["none", "openai", "stub"] = "none"
    tts_provider: Literal["none", "openai", "stub"] = "none"
    base_url: str | None = None
    api_key: str | None = None
    asr_model: str = "whisper-1"
    tts_model: str = "tts-1"
    tts_voice: str = "alloy"
    asr_price_per_minute: float = 0.0
    tts_price_per_10k_chars: float = 0.0


class WeComSettings(BaseModel):
    corp_id: str | None = None
    agent_id: str | None = None
    secret: str | None = None
    # 应用「接收消息」配置中的 Token 与 EncodingAESKey（用于回调验签与解密）
    token: str | None = None
    encoding_aes_key: str | None = None
    api_base: str = "https://qyapi.weixin.qq.com"
    # H5 对外地址（企微消息里的报告链接），如 https://coach.example.com
    public_base_url: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.corp_id and self.agent_id and self.secret)

    @property
    def chat_enabled(self) -> bool:
        return bool(self.enabled and self.token and self.encoding_aes_key)


class AuthSettings(BaseModel):
    # H5 账号密码登录（不依赖企业微信）
    password_enabled: bool = True
    # 开放注册；新账号需管理员审核后才能登录
    register_enabled: bool = True
    require_approval: bool = True


class SeedAdminSettings(BaseModel):
    """init-db 时若该工号不存在则创建为管理员（已存在则不改动，避免覆盖已修改的密码）。"""

    userid: str
    name: str = "管理员"
    password: str = Field(min_length=6, max_length=64)


class RecordingSettings(BaseModel):
    """优质录音来源及派生练习配置。"""

    dbmcp_url: str = "https://mcp.lunz.cn/mcp/sse"
    dbmcp_key: str | None = None
    connection_id: int = 51
    # 主库中的分表数量（sw_dhtcenter.recall_record_0..9；从库另有镜像不计）
    shard_count: int = 10
    # 录音地址为相对路径时拼接的前缀（如呼叫中心录音服务器地址）
    audio_base_url: str | None = None
    # AI 分析优质录音时使用的评分表
    rubric_id: str = "collection_default"
    practice_selection_timeout_seconds: float = Field(240, gt=0)
    practice_generation_timeout_seconds: float = Field(360, gt=0)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        explicit_path = os.getenv("CONFIG_PATH")
        path = Path(explicit_path) if explicit_path else DEFAULT_CONFIG_PATH
        if path.is_file():
            return init_settings, env_settings, YamlConfigSettingsSource(settings_cls, yaml_file=path)
        if explicit_path:
            raise FileNotFoundError(path)
        return init_settings, env_settings, dotenv_settings

    app_env: Literal["dev", "test", "prod"] = "dev"
    log_level: str = "INFO"
    database_url: str = "postgresql+psycopg://coach:coach@127.0.0.1:5432/ai_coach"
    db_pool_size: int = 10

    jwt_secret: str = DEV_JWT_SECRET
    jwt_expire_hours: int = 24 * 7
    dev_login_enabled: bool = True
    dev_auto_login: bool = False
    # 可查看全员统计的工号；为空时任何登录用户都可查看（仅聚合数据）
    admin_userids: list[str] = Field(default_factory=list)

    scenarios_dir: Path | None = None
    exams_dir: Path = PROJECT_DIR / "exams"
    frontend_dist: Path = PROJECT_DIR / "frontend" / "dist"
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])

    mask_pii: bool = True
    # 人工带教单次成本（元），用于成本对比统计
    manual_coaching_cost_yuan: float = 25.0

    llm: LLMSettings = LLMSettings()
    embedding: EmbeddingSettings = EmbeddingSettings()
    speech: SpeechSettings = SpeechSettings()
    wecom: WeComSettings = WeComSettings()
    auth: AuthSettings = AuthSettings()
    seed_admin: SeedAdminSettings | None = None
    recordings: RecordingSettings = RecordingSettings()

    @property
    def psycopg_conninfo(self) -> str:
        """LangGraph checkpointer 使用的原生 psycopg 连接串。"""
        return self.database_url.replace("postgresql+psycopg://", "postgresql://", 1)

    def validate_for_runtime(self) -> None:
        if self.app_env == "prod":
            if self.jwt_secret == DEV_JWT_SECRET or len(self.jwt_secret) < 32:
                raise RuntimeError("生产环境必须设置不少于 32 位的 JWT_SECRET")
            if self.llm.provider == "stub":
                raise RuntimeError("生产环境不能使用 stub 模型")


@lru_cache
def get_settings() -> Settings:
    return Settings()
