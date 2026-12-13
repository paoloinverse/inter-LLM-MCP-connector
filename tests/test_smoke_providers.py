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
from subagent_mcp.providers.errors import ProviderRequestError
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
    #: Models that match the hint but cannot answer a chat completion
    #: (TTS, image generation, embeddings, realtime/live, ...). The listing
    #: order is the provider's, so "gemini-2.5-flash-preview-tts" can come
    #: before "gemini-2.5-flash".
    model_exclude: re.Pattern[str] = re.compile(
        r"(tts|image|imagen|embed|audio|live|realtime|native|robotics|"
        r"computer-use|guard|aqa|learnlm)",
        re.I,
    )


CASES = [
    ProviderCase("openai", ("OPENAI_API_KEY",), re.compile(r"(mini|nano)", re.I)),
    ProviderCase(
        "deepseek", ("DEEPSEEK_API_KEY",), re.compile(r"deepseek-(flash|chat)", re.I)
    ),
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


def _ranked_models(case: ProviderCase, available: list[str]) -> list[str]:
    """Rank the provider's chat-capable models, best candidate first.

    Order: provider-maintained ``*-latest`` aliases that match the hint (they
    are not retired for new accounts), then hint matches, then any alias, then
    listing order. Models that cannot answer a chat completion are dropped
    first: Gemini lists TTS and image models before the chat ones.
    """
    pinned = os.environ.get(f"SUBAGENT_MCP_SMOKE_MODEL_{case.name.upper()}")
    if pinned:
        return [pinned]
    chat = [m for m in available if not case.model_exclude.search(m)]
    assert chat, f"{case.name}: the provider returned no chat-capable models"
    ranked = sorted(
        enumerate(chat),
        key=lambda pair: (
            0 if pair[1].endswith("-latest") and case.model_hint.search(pair[1]) else 1,
            0 if case.model_hint.search(pair[1]) else 1,
            0 if pair[1].endswith("-latest") else 1,
            pair[0],
        ),
    )
    return [model_id for _, model_id in ranked]


def _model_is_gone(exc: Exception) -> bool:
    """True for a model-retired 404 (Gemini keeps dead ids in its listing)."""
    text = str(exc).lower()
    return any(
        marker in text
        for marker in ("404", "not_found", "no longer available", "not found")
    )


async def _complete_first_working(
    case: ProviderCase,
    key: str,
    *,
    request_id: str,
    prompt: str,
    max_tokens: int,
    attachments: list[Attachment] | None = None,
    attempts: int = 4,
) -> tuple[str, object]:
    """List models, then try the ranked candidates until one answers.

    Catalogs drift: Gemini still lists ``gemini-2.5-flash`` but answers 404
    "no longer available to new users". A 404 is free, so the smoke test walks
    the ranked list instead of pinning a model that may already be retired.
    """
    listing_profile = make_profile(case.name, profile_id=f"smoke-{case.name}")
    listing_adapter = get_adapter(listing_profile, api_key=key)
    try:
        models = await listing_adapter.list_models()
    finally:
        await listing_adapter.aclose()

    candidates = _ranked_models(case, [model.id for model in models])[:attempts]
    retired: list[str] = []
    for model_id in candidates:
        profile = make_profile(
            case.name, profile_id=f"smoke-{case.name}", model=model_id
        )
        adapter = get_adapter(profile, api_key=key)
        try:
            response = await adapter.complete(
                NormalizedRequest(
                    request_id=request_id,
                    model=model_id,
                    prompt=prompt,
                    attachments=attachments or [],
                    parameters=QueryParameters(max_tokens=max_tokens),
                    include_thinking=False,
                    profile_id=profile.id,
                )
            )
        except ProviderRequestError as exc:
            if not _model_is_gone(exc):
                raise
            retired.append(f"{model_id}: {exc}")
            continue
        finally:
            await adapter.aclose()
        return model_id, response
    raise AssertionError(
        f"{case.name}: every candidate model failed as retired/unavailable: {retired}"
    )


@pytest.mark.parametrize("case", CASES, ids=[case.name for case in CASES])
async def test_provider_text_completion(case: ProviderCase):
    key = _api_key(case)
    model_id, response = await _complete_first_working(
        case,
        key,
        request_id=f"smoke-{case.name}",
        prompt="Reply with the single word: pong",
        # Reasoning models (deepseek-flash, gemini-3.x) spend part of the budget
        # on thinking tokens; 32 can leave nothing for the answer.
        max_tokens=128,
    )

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
    probe = get_adapter(make_profile(case.name, profile_id=f"smoke-{case.name}"), api_key=key)
    try:
        if not probe.capabilities.vision:
            pytest.skip(f"{case.name}: adapter does not advertise vision")
    finally:
        await probe.aclose()

    model_id, response = await _complete_first_working(
        case,
        key,
        request_id=f"smoke-{case.name}-image",
        prompt="Describe this image in one short sentence.",
        max_tokens=64,
        attachments=[
            Attachment(
                source_type=SourceType.BASE64,
                data=b64.b64encode(PNG_BYTES).decode("ascii"),
                mime_type="image/png",
                filename="pixel.png",
            )
        ],
    )

    text = "\n".join(
        block.text for block in response.content if isinstance(block, TextBlock)
    )
    assert text.strip(), f"{case.name} returned no text for the image prompt"
    print(f"\n[{case.name}] model={model_id} image reply={text.strip()[:80]!r}")
