"""Behavior checks for image editing without downloading model weights."""

from io import BytesIO
import sqlite3
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from zimage import db, edit_validation, engine, migrations, server


def png_bytes(color: str = "black") -> bytes:
    """Create a small source or mask image for endpoint requests."""
    buffer = BytesIO()
    Image.new("RGB", (32, 32), color).save(buffer, format="PNG")
    return buffer.getvalue()


def test_edit_engine_uses_mask_aware_pipeline():
    """Pass the source and mask to the official inpainting pipeline."""
    base = MagicMock()
    base.components = {"transformer": object()}
    base.device = "cpu"
    task = MagicMock()
    task.return_value.images = [Image.new("RGB", (32, 32))]
    with patch.object(engine, "load_pipeline", return_value=base), \
            patch.object(engine, "ZImageInpaintPipeline", return_value=task) as pipeline, \
            patch.object(engine, "cleanup_memory"):
        result = engine.edit_image(
            prompt="replace center", init_image=Image.new("RGB", (32, 32)),
            mask_image=Image.new("L", (32, 32), 255), strength=0.8,
            steps=9, width=32, height=32, seed=42,
        )
    pipeline.assert_called_once_with(**base.components)
    assert task.call_args.kwargs["mask_image"].mode == "L"
    assert result.size == (32, 32)


def test_edit_engine_remaps_lora_keys_for_transformer():
    """Edit LoRAs convert checkpoint keys before loading adapters."""
    base = MagicMock()
    base.components = {"transformer": object()}
    base.device = "cpu"
    task = MagicMock()
    task.return_value.images = [Image.new("RGB", (32, 32))]
    with patch.object(engine, "load_pipeline", return_value=base), \
            patch.object(engine, "ZImageImg2ImgPipeline", return_value=task), \
            patch.object(engine, "load_file", return_value={"diffusion_model.block.weight": object()}), \
            patch.object(engine, "cleanup_memory"):
        engine.edit_image(
            prompt="new style", init_image=Image.new("RGB", (32, 32)),
            mask_image=None, strength=0.6, steps=9, width=32, height=32,
            seed=42, loras=[("style.safetensors", 0.8)],
        )
    keys = task.transformer.load_lora_adapter.call_args.args[0]
    assert set(keys) == {"transformer.block.weight"}


def test_edit_engine_recovers_from_compile_shape_error():
    """Editing retries with the uncompiled transformer after a known compile failure."""
    base = MagicMock()
    base.components = {"transformer": object()}
    base.device = "cpu"
    first = MagicMock(side_effect=RuntimeError("shape of the mask does not match"))
    second = MagicMock()
    second.return_value.images = [Image.new("RGB", (32, 32))]
    original = object()
    with patch.object(engine, "load_pipeline", return_value=base), \
            patch.object(engine, "ZImageImg2ImgPipeline", side_effect=[first, second]) as pipeline, \
            patch.object(engine, "_cached_original_transformer", original), \
            patch.object(engine, "_is_using_compiled_transformer", True), \
            patch.object(engine, "cleanup_memory"):
        result = engine.edit_image(
            prompt="new style", init_image=Image.new("RGB", (32, 32)),
            mask_image=None, strength=0.6, steps=9, width=32, height=32, seed=42,
        )
        assert engine._is_using_compiled_transformer is False
    assert pipeline.call_count == 2
    assert base.transformer is original
    assert result.size == (32, 32)


def test_edit_endpoint_rejects_missing_mask_before_inference():
    """An inpainting request cannot silently become an img2img request."""
    client = TestClient(server.app)
    with patch.object(server, "run_in_worker") as worker:
        response = client.post("/edit", data={
            "prompt": "replace center", "mode": "inpaint", "strength": "0.8",
        }, files={"source_image": ("source.png", png_bytes(), "image/png")})
    assert response.status_code == 400
    worker.assert_not_called()


@pytest.mark.parametrize("change,expected", [
    ({"prompt": " "}, "Prompt is required"),
    ({"mode": "unknown"}, "Mode must"),
    ({"strength": "0"}, "Strength must"),
    ({"strength": "0.05"}, "Strength must"),
    ({"steps": "0"}, "Steps exceed"),
    ({"width": "33"}, "Dimensions must"),
    ({"precision": "invalid"}, "Invalid precision"),
])
def test_edit_endpoint_rejects_invalid_settings_before_inference(change, expected):
    """Bad edit settings fail before a model worker is called."""
    data = {"prompt": "new style", "mode": "img2img", "strength": "0.6",
            "steps": "9", "width": "32", "height": "32"}
    data.update(change)
    with patch.object(server, "run_in_worker") as worker:
        response = TestClient(server.app).post(
            "/edit", data=data,
            files={"source_image": ("source.png", png_bytes(), "image/png")},
        )
    assert response.status_code == 400
    assert expected in response.json()["detail"]
    worker.assert_not_called()


@pytest.mark.parametrize("payload,limit,expected", [
    (b"", None, "nonempty"),
    (b"not an image", None, "Invalid"),
    (b"x" * 100, 50, "under 20 MB"),
])
def test_edit_endpoint_rejects_bad_uploads_before_inference(monkeypatch, payload, limit, expected):
    """Empty, oversized, and undecodable uploads never reach inference."""
    if limit is not None:
        monkeypatch.setattr(edit_validation, "MAX_EDIT_BYTES", limit)
        monkeypatch.setattr(server, "MAX_EDIT_BYTES", limit)
    with patch.object(server, "run_in_worker") as worker:
        response = TestClient(server.app).post(
            "/edit", data={"prompt": "new style", "mode": "img2img", "strength": "0.6",
                           "width": "32", "height": "32"},
            files={"source_image": ("source.png", payload, "application/octet-stream")},
        )
    assert response.status_code == 400
    assert expected in response.json()["detail"]
    worker.assert_not_called()


def test_edit_image_rejects_format_pixel_limit_and_decompression_bomb(monkeypatch):
    """Shared decoder enforces format and pixel limits and catches Pillow bombs."""
    buffer = BytesIO()
    Image.new("RGB", (32, 32)).save(buffer, format="BMP")
    with pytest.raises(ValueError, match="PNG, JPEG, or WebP"):
        edit_validation.decode_edit_image(buffer.getvalue(), "source")
    monkeypatch.setattr(edit_validation, "MAX_EDIT_PIXELS", 500)
    with pytest.raises(ValueError, match="16 megapixels"):
        edit_validation.decode_edit_image(png_bytes(), "source")
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    with pytest.raises(ValueError, match="Invalid source"):
        edit_validation.decode_edit_image(png_bytes(), "source")


@pytest.mark.parametrize("kind,expected", [
    ("format", "PNG, JPEG, or WebP"),
    ("pixels", "16 megapixels"),
    ("bomb", "Invalid source image"),
])
def test_edit_endpoint_rejects_unsafe_images_before_inference(monkeypatch, kind, expected):
    """The public upload path applies format, pixel, and bomb guards."""
    payload = png_bytes()
    if kind == "format":
        buffer = BytesIO()
        Image.new("RGB", (32, 32)).save(buffer, format="BMP")
        payload = buffer.getvalue()
    elif kind == "pixels":
        monkeypatch.setattr(edit_validation, "MAX_EDIT_PIXELS", 500)
    else:
        monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    with patch.object(server, "run_in_worker") as worker:
        response = TestClient(server.app).post(
            "/edit", data={"prompt": "new style", "mode": "img2img", "strength": "0.6",
                           "width": "32", "height": "32"},
            files={"source_image": ("source.png", payload, "application/octet-stream")},
        )
    assert response.status_code == 400
    assert expected in response.json()["detail"]
    worker.assert_not_called()


def test_generation_insert_round_trips_on_real_database(tmp_path):
    """The full INSERT persists edit lineage and preserves a text generation."""
    database = tmp_path / "history.db"
    with patch.object(db, "DB_PATH", database), patch.object(migrations, "DB_PATH", database):
        migrations.init_db()
        parent = db.add_generation("original", 9, 32, 32, "original.png", 1.0, 1.0)
        child = db.add_generation("edited", 9, 32, 32, "edited.png", 1.0, 1.0,
                                  parent_id=parent, source_filename="source.png",
                                  mode="img2img", strength=0.6)
        assert db.get_generation(parent)["mode"] == "txt2img"
        edited = db.get_generation(child)
        assert (edited["parent_id"], edited["source_filename"], edited["mode"], edited["strength"]) == (
            parent, "source.png", "img2img", 0.6)
        with db._get_db_connection() as connection:
            connection.execute("DELETE FROM generations WHERE id = ?", (parent,))
        assert db.get_generation(child)["parent_id"] is None


def test_edit_endpoint_records_source_and_mode(tmp_path):
    """A successful edit records an imported source and its edit settings."""
    client = TestClient(server.app)
    output = tmp_path / "result.png"
    Image.new("RGB", (32, 32)).save(output)

    async def run_worker(function, **kwargs):
        assert function is server.edit_image
        assert kwargs["mask_image"] is None
        return Image.new("RGB", (32, 32))

    with patch.object(server, "run_in_worker", side_effect=run_worker), \
            patch.object(server, "save_image", return_value=output), \
            patch.object(server, "record_generation", return_value=7) as record, \
            patch.object(server, "get_data_dir", return_value=tmp_path), \
            patch.object(server, "history_disabled", return_value=False), \
            patch.object(server, "run_in_worker_nowait"):
        response = client.post("/edit", data={
            "prompt": "a different style", "mode": "img2img", "strength": "0.6",
            "steps": "9", "width": "32", "height": "32", "seed": "42", "precision": "q8",
        }, files={"source_image": ("source.png", png_bytes(), "image/png")})
    assert response.status_code == 200, response.text
    assert response.json()["id"] == 7
    kwargs = record.call_args.kwargs
    assert kwargs["mode"] == "img2img"
    assert kwargs["strength"] == 0.6
    assert kwargs["parent_id"] is None
    assert (tmp_path / "inputs" / kwargs["source_filename"]).is_file()


def test_edit_endpoint_passes_mask_and_parent_id(tmp_path):
    """A history edit reaches the mask pipeline and records its parent."""
    source = tmp_path / "source.png"
    source.write_bytes(png_bytes())
    result = tmp_path / "result.png"
    result.write_bytes(png_bytes("white"))

    async def run_worker(function, **kwargs):
        assert kwargs["mask_image"].getbbox()
        assert kwargs["mask_image"].size == (32, 32)
        return Image.new("RGB", (32, 32))

    with patch.object(server, "OUTPUTS_DIR", tmp_path), \
            patch.object(server.db, "get_generation", return_value={"filename": source.name}), \
            patch.object(server, "run_in_worker", side_effect=run_worker), \
            patch.object(server, "save_image", return_value=result), \
            patch.object(server, "record_generation", return_value=8) as record, \
            patch.object(server, "run_in_worker_nowait"):
        response = TestClient(server.app).post("/edit", data={
            "prompt": "replace center", "mode": "inpaint", "strength": "1",
            "steps": "9", "width": "32", "height": "32", "source_id": "3",
        }, files={"mask_image": ("mask.png", png_bytes("white"), "image/png")})
    assert response.status_code == 200, response.text
    assert record.call_args.kwargs["parent_id"] == 3
    assert record.call_args.kwargs["mode"] == "inpaint"


def test_edit_migration_is_idempotent_and_preserves_history(tmp_path):
    """Existing records survive repeated schema upgrades with edit columns."""
    database = tmp_path / "history.db"
    with patch.object(migrations, "DB_PATH", database):
        migrations.init_db()
        with sqlite3.connect(database) as connection:
            connection.execute("INSERT INTO generations (prompt, mode) VALUES (?, ?)", ("old", "txt2img"))
        migrations.init_db()
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT prompt, mode, parent_id, source_filename, strength FROM generations"
        ).fetchone()
    assert row == ("old", "txt2img", None, None, None)


def test_deleting_edit_history_removes_imported_source(tmp_path):
    """Deleting an edit also removes its managed upload."""
    output = tmp_path / "result.png"
    output.write_bytes(png_bytes())
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    source = inputs / "source.png"
    source.write_bytes(png_bytes())
    connection = MagicMock()
    connection.cursor.return_value.fetchone.return_value = {
        "filename": output.name, "source_filename": source.name,
    }
    with patch.object(server.db, "_get_db_connection", return_value=connection), \
            patch.object(server.db, "delete_generation"), \
            patch.object(server, "OUTPUTS_DIR", tmp_path), \
            patch.object(server, "get_data_dir", return_value=tmp_path):
        response = TestClient(server.app).delete("/history/1")
    assert response.status_code == 200
    assert not output.exists()
    assert not source.exists()
