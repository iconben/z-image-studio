from __future__ import annotations

from pathlib import Path
import time
import uuid
from typing import Optional, List, Dict, Any

try:
    from .paths import get_outputs_dir, history_disabled
    from .logger import get_logger
    from . import db
except ImportError:  # pragma: no cover
    from paths import get_outputs_dir, history_disabled  # type: ignore
    from logger import get_logger  # type: ignore
    import db  # type: ignore

logger = get_logger("zimage.storage")

def sanitize_prompt(prompt: str, max_len: int = 30) -> str:
    safe = "".join(c for c in prompt[:max_len] if c.isalnum() or c in "-_")
    return safe or "image"

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}


def save_image(image, prompt: str, outputs_dir: Optional[str | Path] = None, ext: str = "png") -> Path:
    """
    Save a PIL image to the outputs directory with a prompt-based filename.

    Returns the full Path to the saved file.
    """
    ext_normalized = ext.lower()
    if ext_normalized not in ALLOWED_EXTENSIONS:
        raise ValueError(f"Invalid extension '{ext}'. Allowed: {sorted(ALLOWED_EXTENSIONS)}")

    base_dir = Path(outputs_dir) if outputs_dir else Path(get_outputs_dir())
    base_dir.mkdir(parents=True, exist_ok=True)

    safe_prompt = sanitize_prompt(prompt)
    timestamp = int(time.time())
    filename = f"{safe_prompt}_{timestamp}_{uuid.uuid4().hex[:8]}.{ext_normalized}"
    output_path = base_dir / filename

    # Defensive: Ensure output_path is within base_dir
    try:
        base_dir_resolved = base_dir.resolve()
        output_path_resolved = output_path.resolve()
        if not str(output_path_resolved).startswith(str(base_dir_resolved)):
            raise ValueError("Attempt to save image outside of output directory")
    except Exception as e:
        logger.error(f"Path safety check failed: {e}")
        raise

    logger.info(f"Saving image to {output_path}")
    image.save(output_path)
    return output_path

def record_generation(
    prompt: str,
    steps: int,
    width: int,
    height: int,
    filename: str,
    generation_time: float,
    file_size_kb: float,
    model: str,
    precision: str,
    seed: Optional[int],
    cfg_scale: float = 0.0,
    loras: Optional[List[Dict[str, Any]]] = None,
    parent_id: Optional[int] = None,
    source_filename: Optional[str] = None,
    mode: str = "txt2img",
    strength: Optional[float] = None,
):
    """
    Persist a generation record to the DB. Best-effort with logging.
    Returns the new record ID or None on failure.
    No-op returning None when history is disabled via config or
    ZIMAGE_DISABLE_HISTORY.
    """
    if history_disabled():
        return None
    try:
        return db.add_generation(
            prompt=prompt,
            steps=steps,
            width=width,
            height=height,
            filename=filename,
            generation_time=generation_time,
            file_size_kb=file_size_kb,
            model=model,
            cfg_scale=cfg_scale,
            seed=seed,
            status="succeeded",
            precision=precision,
            loras=loras,
            parent_id=parent_id,
            source_filename=source_filename,
            mode=mode,
            strength=strength,
        )
    except Exception as e:  # pragma: no cover
        logger.error(f"Failed to record generation to DB: {e}")
        return None
