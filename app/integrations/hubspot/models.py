"""Pydantic models for HubSpot CRM API (2026-09)."""

from typing import Any

from pydantic import BaseModel, Field


class HubSpotCompany(BaseModel):
    id: str
    properties: dict[str, Any] = Field(default_factory=dict)


class HubSpotCompanyPage(BaseModel):
    results: list[HubSpotCompany] = Field(default_factory=list)
    paging: dict[str, Any] | None = None


class CompanyWrite(BaseModel):
    properties: dict[str, Any]
