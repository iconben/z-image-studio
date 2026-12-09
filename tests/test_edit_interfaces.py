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


@pytest.mark.parametrize("change", [
    {"strength": 0.05}, {"steps": 0}, {"width": 33}, {"mode": "inpaint"},
])
def test_cli_rejects_invalid_edit_before_inference(tmp_path, change):
    """CLI validation errors exit cleanly without loading the editing pipeline."""
    source = tmp_path / "source.png"
    source.write_bytes(png())
    args = SimpleNamespace(
        mode="img2img", prompt="new style", source=source, source_id=None,
        mask=None, strength=0.6, steps=9, width=32, height=32, seed=42,
        precision="q8", lora=[], output=None, no_history=True,
    )
    for key, value in change.items():
        setattr(args, key, value)
    with patch.object(engine, "edit_image") as edit, pytest.raises(SystemExit) as exited:
        cli.run_edit(args)
    assert exited.value.code == 1
    edit.assert_not_called()


def test_cli_decompression_bomb_exits_cleanly(tmp_path, monkeypatch):
    """A Pillow decompression bomb must not escape as a CLI traceback."""
    source = tmp_path / "source.png"
    source.write_bytes(png())
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    args = SimpleNamespace(
        mode="img2img", prompt="new style", source=source, source_id=None,
        mask=None, strength=0.6, steps=9, width=32, height=32, seed=42,
        precision="q8", lora=[], output=None, no_history=True,
    )
    with patch.object(engine, "edit_image") as edit, pytest.raises(SystemExit) as exited:
        cli.run_edit(args)
    assert exited.value.code == 1
    edit.assert_not_called()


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
@pytest.mark.parametrize("change,match", [
    ({"prompt": " "}, "Prompt is required"),
    ({"source_image_base64": "!!!"}, "base64"),
    ({"strength": 0.05}, "Strength must"),
    ({"width": 33}, "Dimensions must"),
    ({"mode": "inpaint"}, "mask"),
])
async def test_mcp_rejects_invalid_edit_before_inference(change, match):
    """MCP rejects invalid requests without loading the editing pipeline."""
    params = dict(
        mode="img2img", prompt="new style", source_id=None,
        source_image_base64=base64.b64encode(png()).decode(), source_path=None,
        mask_image_base64=None, mask_path=None, strength=0.6, steps=9,
        width=32, height=32, seed=42, precision="q8", transport="stdio", ctx=None,
    )
    params.update(change)
    with patch.object(mcp_server, "_get_edit_engine") as engine_loader, pytest.raises(ValueError, match=match):
        await mcp_server._edit_impl(**params)
    engine_loader.assert_not_called()


@pytest.mark.asyncio
async def test_mcp_decompression_bomb_returns_validation_error(monkeypatch):
    """A bomb in a base64 input becomes a client validation error."""
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    with patch.object(mcp_server, "_get_edit_engine") as engine_loader, pytest.raises(ValueError, match="Invalid source image"):
        await mcp_server._edit_impl(
            mode="img2img", prompt="new style", source_id=None,
            source_image_base64=base64.b64encode(png()).decode(), source_path=None,
            mask_image_base64=None, mask_path=None, strength=0.6, steps=9,
            width=32, height=32, seed=42, precision="q8", transport="stdio", ctx=None,
        )
    engine_loader.assert_not_called()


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


@pytest.mark.asyncio
@pytest.mark.parametrize("error,code", [(ValueError("bad input"), -32602),
                                         (RuntimeError("worker crashed"), -32603)])
async def test_streamable_edit_distinguishes_client_and_worker_errors(error, code):
    """Custom HTTP MCP reports validation and server failures separately."""
    with patch.object(mcp_server, "_edit_impl", side_effect=error):
        responses = [item async for item in server._handle_edit_tool_streamable(
            "img2img", {"prompt": "new style"}, None, 1,
        )]
    assert responses[0]["error"]["code"] == code
