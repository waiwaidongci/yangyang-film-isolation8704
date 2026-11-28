from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class IdempotentRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    idempotency_key: str = Field(min_length=8, max_length=80)


class BridgeCreate(IdempotentRequest):
    change_id: str = Field(min_length=1, max_length=48)
    strip_id: str | None = Field(default=None, max_length=48)
    owner: str = Field(min_length=1, max_length=48)
    readings: dict[str, float] = Field(min_length=5, max_length=5)


class BridgeWithdraw(IdempotentRequest):
    change_id: str = Field(min_length=1, max_length=48)


class AcceptCreate(IdempotentRequest):
    pass


class ReceiptCreate(IdempotentRequest):
    change_id: str = Field(min_length=1, max_length=48)
    kind: Literal['primary', 'retest']
    note: str = Field(default='', max_length=500)
