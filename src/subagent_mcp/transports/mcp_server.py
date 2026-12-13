"""MCP server surface (SP-04, spec sections 3.1 and 3.2) on the official SDK.

Built on the **low-level** ``mcp.server.lowlevel.Server`` so the kernel
pydantic models are the wire contract verbatim:

* ``query_subagent``  - input ``QuerySubagentRequest`` schema, output
  ``QuerySubagentResponse`` schema (spec 3.1);
* ``list_profiles``   - output ``ListProfilesResponse`` schema;
* ``list_models``     - optional ``profile`` argument, output
  ``ListModelsResponse`` schema;
* resource template ``subagent://outputs/{request_id}/{filename}`` - the
  artifacts saved by SP-03's :class:`~subagent_mcp.core.artifacts.ArtifactSink`
  (spec 3.2), read back as text or base64 blob contents.

Result shaping (spec 3.1)
-------------------------
``query_subagent`` returns MCP content blocks rendered from the kernel
response - ``TextContent`` for text/thinking, ``ImageContent`` for inline
``image/*`` media, ``EmbeddedResource`` (base64 blob) for other inline media
and ``ResourceLink`` for artifacts too large to inline - plus the full kernel
dump as ``structured_content`` (matching the declared output schema).

Error policy
------------
Expected, caller-actionable failures (argument validation, unknown profile,
unsupported MIME, provider errors) come back as ``is_error=True`` results with
a readable message so the calling model can adjust and retry. Unexpected
exceptions propagate to the SDK and surface as JSON-RPC errors.

Cancellation (spec 6.1)
-----------------------
The orchestrator runs the query pipeline in a tracked *work* task. Two paths
settle it differently (SP-08):

* A client that abandons a request sends ``notifications/cancelled``; the SDK
dispatcher cancels the handler task, the ``CancelledError`` propagates through
``QueryOrchestrator.query`` (registry marks the request ``cancelled``) and
aborts the upstream HTTP call. Cancelled requests are never answered, per the
SDK contract.
* An operator cancel (Admin API / GUI) cancels only the work task.
``QueryOrchestrator.query`` raises ``QueryCancelledError`` - an
``OrchestrationError`` - which the handler below renders as an ``is_error``
tool result, so a real MCP client sees *query cancelled* instead of a 500
from the SDK's streamable-HTTP writer (it cannot represent a request that
settles without a response).
"""

from __future__ import annotations

import asyncio
import base64 as b64
import json
import mimetypes
import re
from typing import Any

from mcp.server.lowlevel import Server
from mcp.shared.exceptions import MCPError
from mcp.types import (
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    ListResourcesResult,
    ListResourceTemplatesResult,
    ListToolsResult,
    ReadResourceResult,
    ResourceLink,
    ResourceTemplate,
    TextContent,
    TextResourceContents,
    Tool,
)
from pydantic import ValidationError

from .. import __version__
from ..core.artifacts import ArtifactSink, is_safe_filename, is_safe_request_id
from ..core.errors import SubAgentMCPError
from ..core.orchestrator import QueryOrchestrator
from ..providers.errors import ProviderError
from ..schema import (
    ListModelsResponse,
    ListProfilesResponse,
    QuerySubagentRequest,
    QuerySubagentResponse,
    TransportKind,
)

SERVER_NAME = "subagent-mcp"

#: The one resource template of spec 3.2.
OUTPUTS_URI_TEMPLATE = "subagent://outputs/{request_id}/{filename}"

_OUTPUTS_URI_PATTERN = re.compile(r"^subagent://outputs/([^/]+)/([^/]+)$")

#: MIMEs served as ``TextResourceContents`` (everything else is a blob).
_TEXT_MIME_PREFIXES = ("text/",)
_TEXT_MIMES = frozenset(
    {"application/json", "application/xml", "application/javascript", "image/svg+xml"}
)

_LIST_PROFILES_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
    "title": "ListProfilesArguments",
}

_LIST_MODELS_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "profile": {
            "type": "string",
            "description": "Profile id to query; defaults to the active profile.",
        }
    },
    "additionalProperties": False,
    "title": "ListModelsArguments",
}


def _tool_error(message: str) -> CallToolResult:
    return CallToolResult(is_error=True, content=[TextContent(type="text", text=message)])


def _format_validation_error(exc: ValidationError) -> str:
    parts = [
        f"{'.'.join(str(loc) for loc in err['loc']) or '<root>'}: {err['msg']}"
        for err in exc.errors(include_input=False, include_url=False)
    ]
    return "Invalid query_subagent arguments - " + "; ".join(parts)[:800]


def _render_content(blocks: list[Any]) -> list[Any]:
    """Kernel content blocks -> MCP tool-result content (spec 3.1)."""
    rendered: list[Any] = []
    for block in blocks:
        kind = getattr(block, "type", None)
        if kind in ("text", "thinking"):
            rendered.append(TextContent(type="text", text=block.text))
        elif kind == "media":
            mime = block.mime_type or "application/octet-stream"
            if block.data:
                if mime.startswith("image/"):
                    rendered.append(
                        ImageContent(type="image", data=block.data, mime_type=mime)
                    )
                else:
                    rendered.append(
                        EmbeddedResource(
                            type="resource",
                            resource=BlobResourceContents(
                                uri=block.url or "",
                                mime_type=mime,
                                blob=block.data,
                            ),
                        )
                    )
            else:
                rendered.append(
                    ResourceLink(
                        type="resource_link",
                        uri=block.url or "",
                        name=block.filename or "artifact",
                        mime_type=mime,
                    )
                )
    return rendered


def build_mcp_server(
    orchestrator: QueryOrchestrator,
    *,
    sink: ArtifactSink | None = None,
    name: str = SERVER_NAME,
    version: str = __version__,
    transport: TransportKind | None = None,
) -> Server:
    """Wire the orchestrator + artifact sink into an SDK ``Server``.

    ``transport`` only tags registry records (SP-05 sets ``STDIO``/``HTTP``
    when it binds the actual transports); ``sink`` overrides the orchestrator's
    lazily built artifact sink for resource reads.
    """

    async def resolve_sink() -> ArtifactSink:
        return sink if sink is not None else await orchestrator.get_sink()

    # -- tools -------------------------------------------------------------------

    async def on_list_tools(ctx: Any, params: Any) -> ListToolsResult:
        return ListToolsResult(
            tools=[
                Tool(
                    name="query_subagent",
                    title="Query Sub-Agent",
                    description=(
                        "Dispatch a prompt (with optional file attachments and "
                        "generation parameters) to the configured sub-agent "
                        "profile and return its answer, usage metadata and any "
                        "saved artifacts."
                    ),
                    input_schema=QuerySubagentRequest.model_json_schema(),
                    output_schema=QuerySubagentResponse.model_json_schema(),
                ),
                Tool(
                    name="list_profiles",
                    title="List Profiles",
                    description=(
                        "List configured sub-agent profiles with provider/model "
                        "assignments and multimodal capabilities, and mark the "
                        "active profile."
                    ),
                    input_schema=_LIST_PROFILES_INPUT_SCHEMA,
                    output_schema=ListProfilesResponse.model_json_schema(),
                ),
                Tool(
                    name="list_models",
                    title="List Models",
                    description=(
                        "Query the active (or specified) profile's provider for "
                        "available model ids."
                    ),
                    input_schema=_LIST_MODELS_INPUT_SCHEMA,
                    output_schema=ListModelsResponse.model_json_schema(),
                ),
            ]
        )

    async def on_call_tool(ctx: Any, params: Any) -> CallToolResult:
        tool_name = params.name
        arguments: dict[str, Any] = dict(params.arguments or {})

        if tool_name == "query_subagent":
            try:
                request = QuerySubagentRequest.model_validate(arguments)
            except ValidationError as exc:
                return _tool_error(_format_validation_error(exc))
            try:
                response = await orchestrator.query(request, transport=transport)
            except (SubAgentMCPError, ProviderError) as exc:
                return _tool_error(str(exc))
            dump = response.model_dump(mode="json")
            return CallToolResult(
                content=_render_content(response.content),
                structured_content=dump,
            )

        if tool_name == "list_profiles":
            response = await orchestrator.list_profiles()
            dump = response.model_dump(mode="json")
            return CallToolResult(
                content=[
                    TextContent(
                        type="text", text=json.dumps(dump, ensure_ascii=False, indent=None)
                    )
                ],
                structured_content=dump,
            )

        if tool_name == "list_models":
            profile_arg = arguments.get("profile")
            if profile_arg is not None and not isinstance(profile_arg, str):
                return _tool_error("list_models: 'profile' must be a string or omitted.")
            try:
                response = await orchestrator.list_models(profile_arg)
            except (SubAgentMCPError, ProviderError) as exc:
                return _tool_error(str(exc))
            dump = response.model_dump(mode="json")
            return CallToolResult(
                content=[
                    TextContent(
                        type="text", text=json.dumps(dump, ensure_ascii=False, indent=None)
                    )
                ],
                structured_content=dump,
            )

        return _tool_error(f"Unknown tool {tool_name!r}.")

    # -- resources (spec 3.2) -------------------------------------------------------

    async def on_list_resource_templates(ctx: Any, params: Any) -> ListResourceTemplatesResult:
        return ListResourceTemplatesResult(
            resource_templates=[
                ResourceTemplate(
                    name="output-artifacts",
                    title="Query Output Artifacts",
                    uri_template=OUTPUTS_URI_TEMPLATE,
                    mime_type=None,
                    description=(
                        "Binary/text artifacts returned by query_subagent, saved "
                        "under the server output directory. Replace {request_id} "
                        "and {filename} with the values from a tool response's "
                        "saved_files or resource links."
                    ),
                )
            ]
        )

    async def on_list_resources(ctx: Any, params: Any) -> ListResourcesResult:
        # Artifacts are dynamic and addressed through the template only.
        return ListResourcesResult(resources=[])

    async def on_read_resource(ctx: Any, params: Any) -> ReadResourceResult:
        uri = params.uri
        match = _OUTPUTS_URI_PATTERN.match(uri)
        if match is None:
            raise MCPError(
                code=-32602,
                message=f"Unknown resource {uri!r}; expected {OUTPUTS_URI_TEMPLATE}.",
            )
        request_id, filename = match.group(1), match.group(2)
        if not is_safe_request_id(request_id) or not is_safe_filename(filename):
            raise MCPError(code=-32602, message=f"Unknown resource {uri!r}.")

        artifact_sink = await resolve_sink()
        base = artifact_sink.output_dir.resolve()
        path = (base / request_id / filename).resolve()
        if not path.is_relative_to(base):  # belt and braces; validators already bind it
            raise MCPError(code=-32602, message=f"Unknown resource {uri!r}.")

        data = await asyncio.to_thread(_read_artifact, path)
        if data is None:
            raise MCPError(code=-32602, message=f"No artifact {uri!r} on this server.")

        mime, _ = mimetypes.guess_type(filename)
        mime = mime or "application/octet-stream"
        if mime.startswith(_TEXT_MIME_PREFIXES) or mime in _TEXT_MIMES:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                text = None
            if text is not None:
                return ReadResourceResult(
                    contents=[
                        TextResourceContents(uri=uri, mime_type=mime, text=text)
                    ]
                )
        blob = await asyncio.to_thread(b64.b64encode, data)
        return ReadResourceResult(
            contents=[
                BlobResourceContents(uri=uri, mime_type=mime, blob=blob.decode("ascii"))
            ]
        )

    return Server(
        name,
        version=version,
        instructions=(
            "Sub-agent MCP server: dispatch prompts to configured LLM profiles "
            "via query_subagent, inspect profiles/models via list_profiles / "
            "list_models, and fetch returned artifacts via "
            "subagent://outputs/{request_id}/{filename} resources."
        ),
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
        on_list_resource_templates=on_list_resource_templates,
        on_list_resources=on_list_resources,
        on_read_resource=on_read_resource,
    )


def _read_artifact(path: Any) -> bytes | None:
    """Sync reader used inside ``asyncio.to_thread``; ``None`` when missing."""
    import os

    try:
        if not os.path.isfile(path):
            return None
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return None


__all__ = [
    "OUTPUTS_URI_TEMPLATE",
    "SERVER_NAME",
    "build_mcp_server",
]
