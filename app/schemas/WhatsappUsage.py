from typing import Literal, Optional

from pydantic import BaseModel, Field

from app.services.whatsapp_usage_math import MIN_WINDOW_SECONDS


class TierIn(BaseModel):
    name: str = Field(min_length=1)
    solicitudes_per_window: int = Field(ge=1)
    window_seconds: int = Field(ge=MIN_WINDOW_SECONDS)
    token_ceiling_per_window: int = Field(ge=1)
    burst_messages_per_minute: int = Field(ge=1)
    warn_at_percent: int = Field(ge=1, le=100)
    per_seller_cap_percent: Optional[int] = Field(default=None, ge=1, le=100)
    enforcement: Literal["shadow", "enforce"]
    active: bool = True
    audio_seconds_per_window: Optional[int] = Field(default=None, ge=1)


class GrantIn(BaseModel):
    amount: int = Field(ge=1)
    reason: str


class CreditRequestIn(BaseModel):
    note: Optional[str] = None


class SettingsPatch(BaseModel):
    enforcement_enabled: Optional[bool] = None
    shadow_all: Optional[bool] = None
    price_per_1k_prompt_tokens: Optional[float] = Field(default=None, ge=0)
    price_per_1k_completion_tokens: Optional[float] = Field(default=None, ge=0)
    price_per_audio_minute: Optional[float] = Field(default=None, ge=0)
    error_alert_threshold: Optional[int] = Field(default=None, ge=0)
    daily_audio_seconds_cap: Optional[int] = Field(default=None, ge=1)
    daily_audio_cost_cap: Optional[float] = Field(default=None, gt=0)


class BotConfigPatch(BaseModel):
    transcription_mode: Optional[Literal["off", "shadow", "on"]] = None
    audio_max_seconds: Optional[int] = Field(default=None, ge=10, le=300)
    audio_max_bytes: Optional[int] = Field(default=None, ge=262_144, le=5_242_880)
    max_audio_per_burst: Optional[int] = Field(default=None, ge=1, le=10)
    max_audio_per_10min: Optional[int] = Field(default=None, ge=1, le=50)
    max_audio_per_day: Optional[int] = Field(default=None, ge=1, le=200)
    moderation_mode: Optional[Literal["off", "shadow", "enforce"]] = None
    reject_non_voice_audio: Optional[bool] = None
    mute_strike_threshold: Optional[int] = Field(default=None, ge=1, le=20)
    mute_first_seconds: Optional[int] = Field(default=None, ge=60, le=86400)
    mute_repeat_seconds: Optional[int] = Field(default=None, ge=300, le=604800)


class StoreBotConfigPut(BaseModel):
    transcription_mode: Optional[Literal["off", "shadow", "on"]] = None
    audio_max_seconds: Optional[int] = Field(default=None, ge=10, le=300)
    audio_max_bytes: Optional[int] = Field(default=None, ge=262_144, le=5_242_880)
    max_audio_per_burst: Optional[int] = Field(default=None, ge=1, le=10)
    max_audio_per_10min: Optional[int] = Field(default=None, ge=1, le=50)
    max_audio_per_day: Optional[int] = Field(default=None, ge=1, le=200)
    moderation_mode: Optional[Literal["off", "shadow", "enforce"]] = None
    reject_non_voice_audio: Optional[bool] = None
    mute_strike_threshold: Optional[int] = Field(default=None, ge=1, le=20)
    mute_first_seconds: Optional[int] = Field(default=None, ge=60, le=86400)
    mute_repeat_seconds: Optional[int] = Field(default=None, ge=300, le=604800)
