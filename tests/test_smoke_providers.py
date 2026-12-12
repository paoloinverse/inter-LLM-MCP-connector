"""Opt-in smoke tests against the real provider APIs (SP-08 scope 2).

These tests never run by default and never touch the network in CI:

* ``SUBAGENT_MCP_SMOKE=1`` enables the module;
* each provider needs its own key in the standard environment variable:
  ``OPENAI_API_KEY``, ``DEEPSEEK_API_KEY``, ``ANTHROPIC_API_KEY`` and
  ``GOOGLE_API_KEY`` (``GEMINI_API_KEY`` is accepted as a fallback);
* ``SUBAGENT_MCP_SMOKE_MODEL_<PROVIDER>`` pins a model; without it the test
  lists the account's models and picks a cheap one by name;
* ``SUBAGENT_MCP_SMOKE_MULTIMODAL=1`` also sends a 1x1 PNG to providers whose
  adapter advertises vision.

Each test performs one model listing and one short completion (a few tokens).
Keys are only passed to the adapter; nothing is printed or written to disk.
"""

from __future__ import annotations

import base64 as b64
import os
import re
from dataclasses import dataclass

import pytest

from provider_fixtures import make_profile
from subagent_mcp.providers.registry import get_adapter
from subagent_mcp.schema import (
    Attachment,
    NormalizedRequest,
    QueryParameters,
    SourceType,
    TextBlock,
)

SMOKE = os.environ.get("SUBAGENT_MCP_SMOKE") == "1"
MULTIMODAL = os.environ.get("SUBAGENT_MCP_SMOKE_MULTIMODAL") == "1"

pytestmark = pytest.mark.skipif(
    not SMOKE,
    reason="real-provider smoke tests: set SUBAGENT_MCP_SMOKE=1 and provider keys",
)

#: 1x1 transparent PNG.
PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c6300010000050001"
    "0d0a2db40000000049454e44ae426082"
)


@dataclass(frozen=True)
class ProviderCase:
    name: str
    env_vars: tuple[str, ...]
    model_hint: re.Pattern[str]


CASES = [
    ProviderCase("openai", ("OPENAI_API_KEY",), re.compile(r"(mini|nano)", re.I)),
    ProviderCase("deepseek", ("DEEPSEEK_API_KEY",), re.compile(r"deepseek-chat", re.I)),
    ProviderCase("anthropic", ("ANTHROPIC_API_KEY",), re.compile(r"haiku", re.I)),
    ProviderCase(
        "gemini",
        ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
        re.compile(r"flash", re.I),
    ),
]


def _api_key(case: ProviderCase) -> str:
    for name in case.env_vars:
        value = os.environ.get(name)
        if value:
            return value
    pytest.skip(f"{case.name}: none of {', '.join(case.env_vars)} is set")


def _pick_model(case: ProviderCase, available: list[str]) -> str:
    pinned = os.environ.get(f"SUBAGENT_MCP_SMOKE_MODEL_{case.name.upper()}")
    if pinned:
        return pinned
    for model_id in available:
        if case.model_hint.search(model_id):
            return model_id
    assert available, f"{case.name}: the provider returned no models"
    return available[0]


@pytest.mark.parametrize("case", CASES, ids=[case.name for case in CASES])
async def test_provider_text_completion(case: ProviderCase):
    key = _api_key(case)
    listing_profile = make_profile(case.name, profile_id=f"smoke-{case.name}")
    listing_adapter = get_adapter(listing_profile, api_key=key)
    try:
        models = await listing_adapter.list_models()
    finally:
        await listing_adapter.aclose()

    model_id = _pick_model(case, [model.id for model in models])
    profile = make_profile(
        case.name, profile_id=f"smoke-{case.name}", model=model_id
    )
    adapter = get_adapter(profile, api_key=key)
    try:
        response = await adapter.complete(
            NormalizedRequest(
                request_id=f"smoke-{case.name}",
                model=model_id,
                prompt="Reply with the single word: pong",
                parameters=QueryParameters(max_tokens=32),
                include_thinking=False,
                profile_id=profile.id,
            )
        )
    finally:
        await adapter.aclose()

    text = "\n".join(
        block.text for block in response.content if isinstance(block, TextBlock)
    )
    assert text.strip(), f"{case.name} returned no text content"
    assert response.usage.input_tokens >= 0
    print(f"\n[{case.name}] model={model_id} reply={text.strip()[:80]!r}")


@pytest.mark.parametrize("case", CASES, ids=[case.name for case in CASES])
async def test_provider_multimodal_completion(case: ProviderCase):
    if not MULTIMODAL:
        pytest.skip("set SUBAGENT_MCP_SMOKE_MULTIMODAL=1 to send an image")
    key = _api_key(case)
    profile = make_profile(case.name, profile_id=f"smoke-{case.name}")
    adapter = get_adapter(profile, api_key=key)
    try:
        if not adapter.capabilities.vision:
            pytest.skip(f"{case.name}: adapter does not advertise vision")
        model_id = _pick_model(case, [model.id for model in await adapter.list_models()])
        response = await adapter.complete(
            NormalizedRequest(
                request_id=f"smoke-{case.name}-image",
                model=model_id,
                prompt="Describe this image in one short sentence.",
                attachments=[
                    Attachment(
                        source_type=SourceType.BASE64,
                        data=b64.b64encode(PNG_BYTES).decode("ascii"),
                        mime_type="image/png",
                        filename="pixel.png",
                    )
                ],
                parameters=QueryParameters(max_tokens=64),
                include_thinking=False,
                profile_id=profile.id,
            )
        )
    finally:
        await adapter.aclose()

    text = "\n".join(
        block.text for block in response.content if isinstance(block, TextBlock)
    )
    assert text.strip(), f"{case.name} returned no text for the image prompt"
    print(f"\n[{case.name}] image reply={text.strip()[:80]!r}")
