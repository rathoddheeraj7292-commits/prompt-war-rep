"""Pydantic schemas for API payloads and structured Gemini agent outputs."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ItemCreateJSON(BaseModel):
    """Payload for submitting a Lost or Found item report."""

    item_type: Literal["lost", "found"]
    title: str = Field(min_length=2, max_length=120)
    description: str = Field(min_length=5, max_length=1000)
    zone_id: str = Field(min_length=2, max_length=60)
    event_timestamp: str | None = None
    hidden_clue: str = Field(default="", max_length=300)
    bounty_coins: int = Field(default=0, ge=0, le=500)
    bounty_tag: str = Field(default="", max_length=60)
    image_base64: str | None = None


class InterrogationStartRequest(BaseModel):
    """Payload to initiate or resume an ownership verification session."""

    match_id: str = Field(min_length=4, max_length=64)


class InterrogationAnswerRequest(BaseModel):
    """Payload containing a claimant's verification response."""

    answer: str = Field(min_length=2, max_length=600)


class RedeemRewardRequest(BaseModel):
    """Payload to redeem a partner perk using Detective Coins."""

    reward_id: str = Field(min_length=2, max_length=64)


class AdminVerifyPinRequest(BaseModel):
    """Custodian Admin payload to verify a 6-digit pickup PIN."""

    recovery_id: str = Field(min_length=4, max_length=64)
    pin: str = Field(pattern=r"^\d{6}$")


class AdminResolveLockedRequest(BaseModel):
    """Custodian Admin payload to approve or reject a locked claim."""

    match_id: str = Field(min_length=4, max_length=64)
    action: Literal["approve", "reject"]


class IntakeForensicOutput(BaseModel):
    """Structured metadata extracted by the Intake & Vision Agent."""

    category: str = Field(description="Normalized item category")
    brand: str = Field(default="Generic", description="Detected brand or maker")
    primary_color: str = Field(default="Neutral", description="Primary color")
    secondary_color: str = Field(default="None", description="Secondary accent color")
    ocr_text: str = Field(default="", description="Visible text, serial, or ID string")
    condition: str = Field(default="Good", description="Physical condition assessment")
    public_traits: list[str] = Field(
        default_factory=list,
        description="Up to 3 generic non-identifying traits for public listing",
    )
    hidden_traits: list[str] = Field(
        default_factory=list,
        description="2-4 private forensic traits withheld for ownership verification",
    )
    has_sensitive_pii: bool = Field(
        default=False,
        description="True if sensitive ID numbers, faces, or personal cards are present",
    )


class DetectiveEvalOutput(BaseModel):
    """Structured verification result from the Ownership Verification Agent."""

    confidence_score: float = Field(
        ge=0.0,
        le=100.0,
        description="Ownership verification confidence from 0 to 100",
    )
    matched_traits_count: int = Field(
        ge=0,
        description="Number of hidden traits accurately confirmed by claimant",
    )
    reasoning: str = Field(description="Concise internal assessment")
    reply_message: str = Field(
        description="Verification response or follow-up question that NEVER reveals hidden traits"
    )
