from typing import Self

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AnswerSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_")
    answer_recovery_margin: float = Field(default=60, ge=10)
    answer_progress_interval: float = Field(default=2, gt=0)
    answer_bilingual_preview: bool = False
    answer_first_turn_translate_only: bool = False
    answer_expansion_timeout: float = Field(default=8, gt=0)
    answer_concurrency: int = Field(default=2, ge=1, le=16)
    answer_context_tokens: int = Field(default=12000, ge=128)
    answer_full_threshold: int = Field(default=40000, ge=128)
    answer_full_max_tokens: int = Field(default=100000, ge=128)
    answer_history_tokens: int = Field(default=8000, ge=128)
    answer_max_output_tokens: int = Field(default=4096, ge=128)
    answer_search_k: int = Field(default=12, ge=1, le=100)

    @model_validator(mode="after")
    def validate_first_turn_translation(self) -> Self:
        if self.answer_first_turn_translate_only and not self.answer_bilingual_preview:
            raise ValueError(
                "GLM_ANSWER_FIRST_TURN_TRANSLATE_ONLY requires GLM_ANSWER_BILINGUAL_PREVIEW=true"
            )
        return self
