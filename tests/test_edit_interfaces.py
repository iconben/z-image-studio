"""CLI and MCP edit entry points without downloading model weights."""

import base64
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image
import mcp.types as types

from zimage import cli, engine, mcp_server, server


def png(color: str = "black") -> bytes:
    """Create a small source or mask image."""
    buffer = BytesIO()
    Image.new("RGB", (32, 32), color).save(buffer, format="PNG")
    return buffer.getvalue()


def test_cli_inpaint_uses_shared_engine(tmp_path):
    """The command line passes a decoded white mask to the editing engine."""
    source = tmp_path / "source.png"
    mask = tmp_path / "mask.png"
    output = tmp_path / "result.png"
    source.write_bytes(png())
    mask.write_bytes(png("white"))
    args = SimpleNamespace(
        command="inpaint", mode="inpaint", prompt="replace center", source=source, source_id=None,
        mask=mask, strength=1.0, steps=9, width=None, height=None, seed=42,
        precision="q8", lora=[], output=output, no_history=True,
    )
    with patch.object(engine, "edit_image", return_value=Image.new("RGB", (32, 32))) as edit:
        cli.run_edit(args)
    assert output.is_file()
    assert edit.call_args.kwargs["mask_image"].getbbox()
    assert edit.call_args.kwargs["width"] == 32


def test_mcp_transport_ignores_non_http_context():
    """A stdio MCP request object must not be mistaken for an HTTP request."""
    context = SimpleNamespace(request_context=SimpleNamespace(request=object()))
    assert mcp_server._infer_transport(context) == "stdio"


def test_mcp_http_origin_without_base_url():
    """SSE request headers suffice to construct edit links before inference."""
    request = SimpleNamespace(headers={"host": "studio.example", "x-forwarded-proto": "https"})
    context = SimpleNamespace(request_context=SimpleNamespace(request=request))
    with patch.dict("os.environ", {"ZIMAGE_BASE_URL": ""}):
        assert mcp_server._infer_transport(context) == "sse"
        assert mcp_server._edit_remote_base_url(context) == "https://studio.example"


@pytest.mark.asyncio
async def test_mcp_inpaint_accepts_base64_and_returns_image(tmp_path):
    """An MCP client can edit an uploaded source without a local file path."""
    output = tmp_path / "result.png"
    output.write_bytes(png("white"))

    async def worker(function, **kwargs):
        assert kwargs["mask_image"].getbbox()
        return Image.new("RGB", (32, 32), "white")

    with patch.object(mcp_server, "_get_edit_engine", return_value=(MagicMock(), MagicMock())), \
            patch.object(mcp_server, "_get_worker", return_value=(worker, MagicMock())), \
            patch.object(mcp_server, "save_image", return_value=output), \
            patch.object(mcp_server, "record_generation") as record, \
            patch.object(mcp_server, "history_disabled", return_value=True):
        result = await mcp_server._edit_impl(
            mode="inpaint", prompt="replace center", source_id=None,
            source_image_base64=base64.b64encode(png()).decode(), source_path=None,
            mask_image_base64=base64.b64encode(png("white")).decode(), mask_path=None,
            strength=1.0, steps=9, width=None, height=None, seed=42,
            precision="q8", transport="stdio", ctx=None,
        )
    assert isinstance(result[0], types.TextContent)
    assert isinstance(result[1], types.ResourceLink)
    assert isinstance(result[2], types.ImageContent)
    assert record.call_args.kwargs["mode"] == "inpaint"


@pytest.mark.asyncio
async def test_streamable_http_lists_and_routes_edit_tools():
    """The custom HTTP MCP endpoint exposes both edits as callable tools."""
    request = MagicMock()
    listed = [chunk async for chunk in server._process_mcp_streamable_request(
        {"method": "tools/list", "id": 1}, request
    )]
    names = {tool["name"] for tool in listed[0]["result"]["tools"]}
    assert {"img2img", "inpaint"} <= names

    with patch.object(server, "_handle_edit_tool_streamable") as handler:
        async def response(*args):
            yield {"jsonrpc": "2.0", "id": 2, "result": {"content": []}}
        handler.side_effect = response
        called = [chunk async for chunk in server._process_mcp_streamable_request(
            {"method": "tools/call", "id": 2,
             "params": {"name": "img2img", "arguments": {"prompt": "test"}}}, request
        )]
    assert called[0]["result"]["content"] == []
    assert handler.call_args.args[0] == "img2img"
