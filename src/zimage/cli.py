import argparse
import sys
import os
import json
import platform
import shutil
from pathlib import Path
import traceback
import random
import time
import uuid
from importlib.metadata import PackageNotFoundError, version as package_version

# ANSI escape codes for colors (kept for stdout output in run_models)
GREEN = "\033[92m"
YELLOW = "\033[93m"
RED = "\033[91m"
RESET = "\033[0m"

try:
    if getattr(sys, "frozen", False):
        # Running in PyInstaller bundle. Import light modules eagerly.
        try:
            from zimage import db
            from zimage import migrations
            from zimage.paths import (
                ensure_initial_setup,
                get_data_dir,
                get_loras_dir,
                get_outputs_dir,
                get_db_path,
                get_config_path,
                load_config,
                history_disabled,
            )
            from zimage.logger import get_logger, setup_logging
        except ImportError:
            # Fallback if zimage package is not found (e.g. flattened)
            import db
            import migrations
            from paths import (
                ensure_initial_setup,
                get_data_dir,
                get_loras_dir,
                get_outputs_dir,
                get_db_path,
                get_config_path,
                load_config,
                history_disabled,
            )
            from logger import get_logger, setup_logging
    elif __package__:
        from . import db
        from . import migrations
        from .paths import (
            ensure_initial_setup,
            get_data_dir,
            get_loras_dir,
            get_outputs_dir,
            get_db_path,
            get_config_path,
            load_config,
            history_disabled,
        )
        from .logger import get_logger, setup_logging
    else:
        # Allow running as a script directly (e.g. python src/zimage/cli.py)
        sys.path.append(str(Path(__file__).parent))
        import db
        import migrations
        from paths import (
            ensure_initial_setup,
            get_data_dir,
            get_loras_dir,
            get_outputs_dir,
            get_db_path,
            get_config_path,
            load_config,
            history_disabled,
        )
        from logger import get_logger, setup_logging
except ImportError:
    # Fallback for direct execution and flattened layouts.
    sys.path.append(str(Path(__file__).parent))
    import db
    import migrations
    from paths import (
        ensure_initial_setup,
        get_data_dir,
        get_loras_dir,
        get_outputs_dir,
        get_db_path,
        get_config_path,
        load_config,
        history_disabled,
    )
    from logger import get_logger, setup_logging

# Directory Configuration
ensure_initial_setup()
OUTPUTS_DIR = get_outputs_dir()
LORAS_DIR = get_loras_dir()

logger = get_logger("zimage.cli")

def log_info(message: str):
    logger.info(message)

def log_warn(message: str):
    logger.warning(message)

def log_error(message: str):
    logger.error(message)


def _load_generation_modules():
    """Lazily load heavy generation dependencies."""
    try:
        if getattr(sys, "frozen", False):
            try:
                from zimage.engine import generate_image
                from zimage.storage import save_image, record_generation
            except ImportError:
                from engine import generate_image
                from storage import save_image, record_generation
        elif __package__:
            from .engine import generate_image
            from .storage import save_image, record_generation
        else:
            sys.path.append(str(Path(__file__).parent))
            from engine import generate_image
            from storage import save_image, record_generation
    except ImportError:
        sys.path.append(str(Path(__file__).parent))
        from engine import generate_image
        from storage import save_image, record_generation
    return generate_image, save_image, record_generation


def _load_get_available_models():
    """Lazily load hardware detection dependency."""
    try:
        if getattr(sys, "frozen", False):
            try:
                from zimage.hardware import get_available_models
            except ImportError:
                from hardware import get_available_models
        elif __package__:
            from .hardware import get_available_models
        else:
            sys.path.append(str(Path(__file__).parent))
            from hardware import get_available_models
    except ImportError:
        sys.path.append(str(Path(__file__).parent))
        from hardware import get_available_models
    return get_available_models


def _load_model_id_map():
    """Lazily load model precision to Hugging Face model ID mapping."""
    try:
        if getattr(sys, "frozen", False):
            try:
                from zimage.hardware import MODEL_ID_MAP
            except ImportError:
                from hardware import MODEL_ID_MAP
        elif __package__:
            from .hardware import MODEL_ID_MAP
        else:
            sys.path.append(str(Path(__file__).parent))
            from hardware import MODEL_ID_MAP
    except ImportError:
        sys.path.append(str(Path(__file__).parent))
        from hardware import MODEL_ID_MAP
    return MODEL_ID_MAP


def _resolve_hf_hub_cache_dir() -> Path:
    """
    Resolve Hugging Face Hub cache directory based on environment variables.
    """
    if os.environ.get("HF_HUB_CACHE"):
        return Path(os.environ["HF_HUB_CACHE"]).expanduser()
    if os.environ.get("HUGGINGFACE_HUB_CACHE"):
        return Path(os.environ["HUGGINGFACE_HUB_CACHE"]).expanduser()
    if os.environ.get("HF_HOME"):
        return Path(os.environ["HF_HOME"]).expanduser() / "hub"
    if os.environ.get("XDG_CACHE_HOME"):
        return Path(os.environ["XDG_CACHE_HOME"]).expanduser() / "huggingface" / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def _repo_cache_dir_for_model_id(model_id: str) -> Path:
    """
    Return repository cache folder for a model ID in Hugging Face cache layout.
    """
    normalized = model_id.replace("/", "--")
    return _resolve_hf_hub_cache_dir() / f"models--{normalized}"


def _remove_cached_model_for_precision(precision: str) -> tuple[bool, Path]:
    """
    Remove locally cached model files for a given precision.
    """
    model_id_map = _load_model_id_map()
    model_id = model_id_map[precision]
    cache_dir = _repo_cache_dir_for_model_id(model_id)
    if not cache_dir.exists():
        return False, cache_dir
    shutil.rmtree(cache_dir)
    return True, cache_dir


def _dir_size_bytes(path: Path) -> int:
    total = 0
    for entry in path.rglob("*"):
        if entry.is_file():
            try:
                total += entry.stat().st_size
            except OSError:
                continue
    return total


def _format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    units = ["B", "KB", "MB", "GB", "TB"]
    unit_index = 0
    while size >= 1024 and unit_index < len(units) - 1:
        size /= 1024
        unit_index += 1
    if unit_index == 0:
        return f"{int(size)} {units[unit_index]}"
    return f"{size:.1f} {units[unit_index]}"


def _get_model_cache_info(model_id: str) -> dict:
    cache_dir = _repo_cache_dir_for_model_id(model_id)
    if not cache_dir.exists():
        return {
            "cached": False,
            "cache_path": str(cache_dir.resolve()),
            "cache_size_bytes": None,
            "cache_size_human": "-",
        }

    size_bytes = _dir_size_bytes(cache_dir)
    return {
        "cached": True,
        "cache_path": str(cache_dir.resolve()),
        "cache_size_bytes": size_bytes,
        "cache_size_human": _format_size(size_bytes),
    }


def _round_gb(value):
    if value is None:
        return None
    return round(float(value), 1)


def _collect_hardware_info():
    try:
        get_available_models = _load_get_available_models()
        models_response = get_available_models()
        return {
            "device": str(models_response.get("device", "unknown")).upper(),
            "ram_gb": _round_gb(models_response.get("ram_gb")),
            "vram_gb": _round_gb(models_response.get("vram_gb")),
            "default_precision": models_response.get("default_precision"),
            "error": None,
        }
    except Exception as exc:
        return {
            "device": "UNKNOWN",
            "ram_gb": None,
            "vram_gb": None,
            "default_precision": None,
            "error": f"{type(exc).__name__}: {exc}",
        }


def _get_app_version() -> str:
    try:
        return package_version("z-image-studio")
    except PackageNotFoundError:
        pass
    except Exception:
        pass

    try:
        import tomllib
        pyproject_path = Path(__file__).resolve().parents[2] / "pyproject.toml"
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        return str(data.get("project", {}).get("version", "unknown"))
    except Exception:
        return "unknown"


def collect_info():
    hardware = _collect_hardware_info()
    return {
        "app_name": "Z-Image Studio",
        "package_name": "z-image-studio",
        "version": _get_app_version(),
        "python_version": sys.version.split()[0],
        "platform": platform.platform(),
        "is_frozen": bool(getattr(sys, "frozen", False)),
        "executable": str(Path(sys.executable).resolve()),
        "argv0": sys.argv[0],
        "cwd": str(Path.cwd().resolve()),
        "paths": {
            "module_file": str(Path(__file__).resolve()),
            "config_path": str(get_config_path().resolve()),
            "data_dir": str(get_data_dir().resolve()),
            "outputs_dir": str(get_outputs_dir().resolve()),
            "loras_dir": str(get_loras_dir().resolve()),
            "db_path": str(get_db_path().resolve()),
        },
        "constraints": {
            "max_steps": load_config().get("max_steps", 50),
            "max_width": load_config().get("max_width", 4096),
            "max_height": load_config().get("max_height", 4096),
        },
        "env_overrides": {
            "Z_IMAGE_STUDIO_DATA_DIR": os.environ.get("Z_IMAGE_STUDIO_DATA_DIR"),
            "Z_IMAGE_STUDIO_OUTPUT_DIR": os.environ.get("Z_IMAGE_STUDIO_OUTPUT_DIR"),
            "ZIMAGE_ENABLE_TORCH_COMPILE": os.environ.get("ZIMAGE_ENABLE_TORCH_COMPILE"),
            "ZIMAGE_DISABLE_MCP": os.environ.get("ZIMAGE_DISABLE_MCP"),
            "ZIMAGE_DISABLE_HISTORY": os.environ.get("ZIMAGE_DISABLE_HISTORY"),
        },
        "hardware": hardware,
    }


def format_info_text(info: dict) -> str:
    lines = [
        f"Application: {info['app_name']}",
        f"Version: {info['version']}",
        f"Package: {info['package_name']}",
        "",
        "Runtime:",
        f"  Python: {info['python_version']}",
        f"  Platform: {info['platform']}",
        f"  Frozen Build: {'yes' if info['is_frozen'] else 'no'}",
        f"  Executable: {info['executable']}",
        f"  argv0: {info['argv0']}",
        f"  CWD: {info['cwd']}",
        "",
        "Paths:",
        f"  Module File: {info['paths']['module_file']}",
        f"  Config Path: {info['paths']['config_path']}",
        f"  Data Dir: {info['paths']['data_dir']}",
        f"  Outputs Dir: {info['paths']['outputs_dir']}",
        f"  LoRAs Dir: {info['paths']['loras_dir']}",
        f"  DB Path: {info['paths']['db_path']}",
        "",
        "Constraints:",
        f"  Max Steps: {info['constraints']['max_steps']}",
        f"  Max Width: {info['constraints']['max_width']}",
        f"  Max Height: {info['constraints']['max_height']}",
        "",
        "Environment Overrides:",
        f"  Z_IMAGE_STUDIO_DATA_DIR: {info['env_overrides']['Z_IMAGE_STUDIO_DATA_DIR']}",
        f"  Z_IMAGE_STUDIO_OUTPUT_DIR: {info['env_overrides']['Z_IMAGE_STUDIO_OUTPUT_DIR']}",
        f"  ZIMAGE_ENABLE_TORCH_COMPILE: {info['env_overrides']['ZIMAGE_ENABLE_TORCH_COMPILE']}",
        f"  ZIMAGE_DISABLE_MCP: {info['env_overrides']['ZIMAGE_DISABLE_MCP']}",
        f"  ZIMAGE_DISABLE_HISTORY: {info['env_overrides'].get('ZIMAGE_DISABLE_HISTORY')}",
        "",
        "Hardware:",
        f"  Device: {info['hardware']['device']}",
        f"  RAM (GB): {info['hardware']['ram_gb']}",
        f"  VRAM (GB): {info['hardware']['vram_gb']}",
        f"  Default Precision: {info['hardware']['default_precision']}",
    ]
    if info["hardware"]["error"]:
        lines.append(f"  Error: {info['hardware']['error']}")
    return "\n".join(lines)


def run_info(args):
    info = collect_info()
    if args.json:
        print(json.dumps(info, indent=2))
        return
    print(format_info_text(info))


def run_models(args):
    get_available_models = _load_get_available_models()
    models_response = get_available_models()
    
    # Print device info to stdout (CLI output)
    print(f"Device: {models_response['device'].upper()}")
    if models_response['ram_gb'] is not None:
        print(f"RAM: {models_response['ram_gb']:.1f} GB")
    if models_response['vram_gb'] is not None:
        print(f"VRAM: {models_response['vram_gb']:.1f} GB")

    print("\nAvailable Models:")
    if not models_response['models']:
        log_warn("No models available for this hardware configuration.")
        return

    print(f"{'Precision':<10} {'Recommended':<12} {'Cached':<8} {'Size':<10} {'Model ID'}")
    for m in models_response['models']:
        cache_info = _get_model_cache_info(m["hf_model_id"])
        recommended = "yes" if m.get("recommended") else "no"
        cached = "yes" if cache_info["cached"] else "no"
        print(
            f"{m['id']:<10} {recommended:<12} {cached:<8} {cache_info['cache_size_human']:<10} {m['hf_model_id']}"
        )
        print(f"  cache_path: {cache_info['cache_path']}")


def run_models_clear(args):
    """Clear cached local model files for the selected precision."""
    precision = args.precision.lower()
    try:
        removed, cache_dir = _remove_cached_model_for_precision(precision)
    except Exception as exc:
        log_error(f"Failed to clear cached model files for precision '{precision}': {exc}")
        return

    model_id = _load_model_id_map()[precision]
    if removed:
        print(f"Cleared cached files for '{precision}' ({model_id})")
        print(f"Cache directory deleted: {cache_dir.resolve()}")
    else:
        print(f"No cached files found for '{precision}' ({model_id})")
        print(f"Expected cache directory: {cache_dir.resolve()}")


def run_list_loras(args):
    loras = db.list_loras()
    if not loras:
        print("No LoRAs found in database.")
        print("Use the web UI to upload LoRAs or place .safetensors files in the 'loras' folder and upload via API.")
        return

    print("Available LoRAs:")
    for l in loras:
        print(f"  * {l['display_name']} (File: {l['filename']}, ID: {l['id']})")

def run_generation(args):
    generate_image, save_image, record_generation = _load_generation_modules()
    logger.info(f"DEBUG: cwd: {Path.cwd().resolve()}")

    # Check constraints
    config = load_config()
    max_steps = config.get("max_steps", 50)
    max_width = config.get("max_width", 4096)
    max_height = config.get("max_height", 4096)

    if args.steps > max_steps:
        log_error(f"Requested steps ({args.steps}) exceeds the maximum allowed ({max_steps}).")
        sys.exit(1)
    if args.width > max_width:
        log_error(f"Requested width ({args.width}) exceeds the maximum allowed ({max_width}).")
        sys.exit(1)
    if args.height > max_height:
        log_error(f"Requested height ({args.height}) exceeds the maximum allowed ({max_height}).")

    # Ensure width/height are multiples of 16
    for name in ["width", "height"]:
        v = getattr(args, name)
        if v % 16 != 0:
            fixed = (v // 16) * 16
            if fixed < 16: fixed = 16
            log_warn(f"{name}={v} is not a multiple of 16, adjust to {fixed}")
            setattr(args, name, fixed)

    # Determine output path (default via storage helper)
    output_path = Path(args.output) if args.output else None

    # Resolve LoRA Paths
    loras = []
    if args.lora:
        for filename, strength in args.lora:
            # Resolve file (loras_dir is global, if relative file paths are given)
            lora_path = None
            p = Path(filename)
            if p.exists() and p.is_file():
                 lora_path = str(p.resolve())
            else:
                p_local = LORAS_DIR / filename # Use global LORAS_DIR
                if p_local.exists() and p_local.is_file():
                    lora_path = str(p_local.resolve())
                else:
                     log_error(f"LoRA file not found: {filename}")
                     continue # Skip invalid ones
            
            loras.append((lora_path, strength))

    # Generate image with strong logging & error handling
    try:
        image = generate_image(
            prompt=args.prompt,
            steps=args.steps,
            width=args.width,
            height=args.height,
            seed=args.seed,
            precision=args.precision,
            loras=loras
        )
        if output_path is None:
            final_path = save_image(image, args.prompt)
        else:
            if not output_path.is_absolute():
                output_path = OUTPUTS_DIR / output_path
            output_path.parent.mkdir(parents=True, exist_ok=True)
            image.save(output_path)
            final_path = output_path
        log_info(f"image saved to: {final_path.resolve()}")

        # Record history unless opted out
        if not args.no_history:
            record_generation(
                prompt=args.prompt,
                steps=args.steps,
                width=args.width,
                height=args.height,
                filename=final_path.name,
                generation_time=0.0,  # CLI does not track duration currently
                file_size_kb=final_path.stat().st_size / 1024,
                model="unknown",
                cfg_scale=0.0,
                seed=args.seed,
                precision=args.precision,
            )

    except Exception as e:
        log_error("exception during generation or saving:")
        logger.error(str(e))
        traceback.print_exc()


def run_edit(args):
    """Run img2img or inpainting from a local image or a history ID."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        if __package__:
            from .engine import edit_image
            from .storage import save_image, record_generation
            from .hardware import MODEL_ID_MAP
        else:
            from engine import edit_image
            from storage import save_image, record_generation
            from hardware import MODEL_ID_MAP

        if (args.source is None) == (args.source_id is None):
            raise ValueError("Provide exactly one of --source or --source-id")
        mode = args.mode
        if mode == "img2img" and args.mask is not None:
            raise ValueError("--mask requires --mode inpaint")
        if args.strength is None:
            args.strength = 1.0 if mode == "inpaint" else 0.6
        if not 0 < args.strength <= 1 or int(args.steps * args.strength) < 1:
            raise ValueError("Strength must be in (0, 1] and allow at least one denoising step")
        config = load_config()
        if not 1 <= args.steps <= config.get("max_steps", 50):
            raise ValueError("Steps exceed configured limits")

        parent_id = args.source_id
        source_path = Path(args.source) if args.source else None
        if parent_id is not None:
            item = db.get_generation(parent_id)
            if not item or not item.get("filename"):
                raise ValueError(f"History item {parent_id} not found")
            source_path = OUTPUTS_DIR / Path(item["filename"]).name
        if not source_path.is_file():
            raise ValueError(f"Source image not found: {source_path}")
        if source_path.stat().st_size > 20 * 1024 * 1024:
            raise ValueError("Source image exceeds 20 MB")

        with Image.open(source_path) as opened:
            if opened.format not in {"PNG", "JPEG", "WEBP"} or opened.width * opened.height > 16_000_000:
                raise ValueError("Source must be PNG, JPEG, or WebP under 16 megapixels")
            init_image = ImageOps.exif_transpose(opened).convert("RGB")
        mask = None
        if mode == "inpaint":
            if not args.mask:
                raise ValueError("Inpainting requires --mask")
            if args.mask.stat().st_size > 20 * 1024 * 1024:
                raise ValueError("Mask image exceeds 20 MB")
            with Image.open(args.mask) as opened:
                if opened.format not in {"PNG", "JPEG", "WEBP"} or opened.width * opened.height > 16_000_000:
                    raise ValueError("Mask must be PNG, JPEG, or WebP under 16 megapixels")
                oriented_mask = ImageOps.exif_transpose(opened)
                if oriented_mask.size != init_image.size:
                    raise ValueError("Mask must be PNG, JPEG, or WebP and match source dimensions")
                mask = oriented_mask.convert("L")
            if not mask.getbbox():
                raise ValueError("Mask must contain a white area")

        width = args.width or max(16, round(init_image.width / 16) * 16)
        height = args.height or max(16, round(init_image.height / 16) * 16)
        if (width < 16 or height < 16 or width % 16 or height % 16 or
                width > config.get("max_width", 4096) or height > config.get("max_height", 4096)):
            raise ValueError("Dimensions must be multiples of 16 within configured limits")

        loras = []
        db_loras = []
        for filename, weight in args.lora:
            path = Path(filename)
            if not path.is_file():
                path = LORAS_DIR / filename
            if not path.is_file():
                raise ValueError(f"LoRA file not found: {filename}")
            loras.append((str(path.resolve()), weight))
            info = db.get_lora_by_filename(path.name)
            if info:
                db_loras.append({"id": info["id"], "strength": weight})

        seed = args.seed if args.seed is not None else random.randint(0, 2**31 - 1)
        started = time.time()
        result = edit_image(
            prompt=args.prompt, init_image=init_image, mask_image=mask,
            strength=args.strength, steps=args.steps, width=width, height=height,
            seed=seed, precision=args.precision, loras=loras,
        )
        keep_history = not args.no_history and not history_disabled()
        if args.output:
            final_path = Path(args.output).expanduser().resolve()
            final_path.parent.mkdir(parents=True, exist_ok=True)
            result.save(final_path)
            history_path = (final_path if final_path.parent == OUTPUTS_DIR.resolve()
                            else save_image(result, args.prompt)) if keep_history else None
        else:
            final_path = save_image(result, args.prompt)
            history_path = final_path

        if keep_history:
            source_filename = None
            if parent_id is None:
                inputs_dir = get_data_dir() / "inputs"
                inputs_dir.mkdir(parents=True, exist_ok=True)
                source_filename = f"{uuid.uuid4().hex}.png"
                init_image.save(inputs_dir / source_filename)
            record_generation(
                prompt=args.prompt, steps=args.steps, width=result.width, height=result.height,
                filename=history_path.name, generation_time=time.time() - started,
                file_size_kb=history_path.stat().st_size / 1024,
                model=MODEL_ID_MAP[args.precision], cfg_scale=0.0, seed=seed,
                precision=args.precision, loras=db_loras, parent_id=parent_id,
                source_filename=source_filename, mode=mode, strength=args.strength,
            )
        print(str(final_path))
    except (ValueError, OSError, UnidentifiedImageError) as exc:
        log_error(str(exc))
        raise SystemExit(1) from exc


def run_server(args):
    """Start the FastAPI server via uvicorn."""
    import uvicorn

    # Handle both module execution and direct execution scenarios
    if __package__:
        from .network_utils import format_server_urls
    else:
        # When running directly (e.g., uv run src/zimage/cli.py serve)
        # Add the zimage directory to sys.path
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        # Now network_utils.py should be directly importable
        import network_utils
        format_server_urls = network_utils.format_server_urls

    # Log paths first so they appear before MCP mount or uvicorn startup messages
    logger.info(f"Data Directory: {get_data_dir()}")
    logger.info(f"Outputs Directory: {get_outputs_dir()}")

    # Determine app string based on execution mode
    if not __package__:
        app_str = "server:app"
    else:
        app_str = "zimage.server:app"

    # Set environment variable to control MCP transport availability in web server
    if args.disable_mcp:
        os.environ["ZIMAGE_DISABLE_MCP"] = "1"
        log_info("    MCP: All web server endpoints disabled (/mcp and /mcp-sse)")

    # Display all accessible URLs
    server_urls = format_server_urls(args.host, args.port)
    log_info(f"Starting web server at:\n{server_urls}")

    uvicorn.run(
        app_str,
        host=args.host,
        port=args.port,
        reload=args.reload,
        timeout_graceful_shutdown=args.timeout_graceful_shutdown,
    )

def run_mcp(args):
    try:
        from .mcp_server import run_stdio
    except ImportError:
        from mcp_server import run_stdio
    run_stdio()

def main():
    setup_logging()
    parser = argparse.ArgumentParser(description="Z-Image Studio: local image toolkit (CLI + Web UI)")
    subparsers = parser.add_subparsers(dest="command", required=True, help="Available commands")

    # Subcommand: generate (aliases: gen)
    parser_gen = subparsers.add_parser("generate", aliases=["gen"], help="Generate an image from a prompt")
    parser_gen.add_argument("prompt", type=str, help="Prompt for image generation")
    parser_gen.add_argument("--output", "-o", type=str, default=None, help="Output image path (optional, default: outputs/<prompt>.png)")
    parser_gen.add_argument("--steps", type=int, default=9, help="Sampling steps (default 9, try 15–25 for better quality)")
    parser_gen.add_argument("--width", "-w", type=int, default=1280, help="Image width (must be multiple of 16), default 1280")
    parser_gen.add_argument("--height", "-H", type=int, default=720, help="Image height (must be multiple of 16), default 720")
    parser_gen.add_argument("--seed", type=int, default=None, help="Random seed for reproducibility")
    parser_gen.add_argument("--precision", type=str.lower, default="q8", choices=["full", "q8", "q4"], help="Model precision (full, q8, q4), default q8")
    parser_gen.add_argument("--no-history", action="store_true", help="Do not record this generation in history database")
    
    def lora_strength_type(value):
        fvalue = float(value)
        if fvalue < -1.0 or fvalue > 2.0:
            raise argparse.ArgumentTypeError(f"strength must be between -1.0 and 2.0 (inclusive), got {fvalue}")
        return fvalue

    class LoraAction(argparse.Action):
        def __call__(self, parser, namespace, value, option_string=None):
            parts = value.rsplit(':', 1)
            filename = parts[0]
            strength = 1.0
            
            if len(parts) == 2:
                try:
                    strength = lora_strength_type(parts[1])
                except argparse.ArgumentTypeError as e:
                    raise argparse.ArgumentTypeError(f"Invalid strength for LoRA '{filename}': {e}")
            
            # Get the list of loras, or initialize if not present
            loras = getattr(namespace, self.dest, [])
            loras.append((filename, strength))
            setattr(namespace, self.dest, loras)

    parser_gen.add_argument("--lora", action=LoraAction, default=[], help="LoRA filename or path, optionally with strength (e.g. 'pixel.safetensors:0.8'). Strength must be between -1.0 and 2.0. Can be used multiple times.")
    parser_gen.set_defaults(func=run_generation)

    # `edit` is the friendly command; specific forms remain for scripts.
    for command in ("edit", "img2img", "inpaint"):
        parser_edit = subparsers.add_parser(command, help="Edit or inpaint an existing image")
        parser_edit.add_argument("prompt", help="Prompt for the edited image")
        source_group = parser_edit.add_mutually_exclusive_group(required=True)
        source_group.add_argument("--source", type=Path, help="Local PNG, JPEG, or WebP source image")
        source_group.add_argument("--source-id", type=int, help="History item ID to edit")
        if command == "edit":
            parser_edit.add_argument("--mode", choices=["img2img", "inpaint"], default="img2img")
        else:
            parser_edit.set_defaults(mode=command)
        parser_edit.add_argument("--mask", type=Path, help="Mask image for inpainting (white edits, black preserves)")
        parser_edit.add_argument("--strength", type=float, default=None, help="Edit strength (default: 0.6 for img2img, 1.0 for inpaint)")
        parser_edit.add_argument("--steps", type=int, default=9)
        parser_edit.add_argument("--width", type=int, default=None, help="Output width (default: source width rounded to 16)")
        parser_edit.add_argument("--height", type=int, default=None, help="Output height (default: source height rounded to 16)")
        parser_edit.add_argument("--seed", type=int, default=None)
        parser_edit.add_argument("--precision", type=str.lower, choices=["full", "q8", "q4"], default="q8")
        parser_edit.add_argument("--lora", action=LoraAction, default=[])
        parser_edit.add_argument("--output", "-o", type=Path)
        parser_edit.add_argument("--no-history", action="store_true")
        parser_edit.set_defaults(func=run_edit)

    # Subcommand: serve
    parser_serve = subparsers.add_parser("serve", help="Start Z-Image Web Server")
    parser_serve.add_argument("--host", type=str, default="0.0.0.0", help="Host to bind the server to (default: 0.0.0.0 for all interfaces)")
    parser_serve.add_argument("--port", type=int, default=8000, help="Port to bind the server to (default: 8000)")
    parser_serve.add_argument("--reload", action="store_true", help="Enable auto-reload (dev mode)")
    parser_serve.add_argument(
        "--timeout-graceful-shutdown",
        type=int,
        default=5,
        help="Seconds to wait for graceful shutdown before forcing exit (default: 5)",
    )

    # MCP transport options
    mcp_group = parser_serve.add_argument_group("MCP Transport Options")
    mcp_group.add_argument("--disable-mcp", action="store_true", help="Disable all MCP endpoints (/mcp and /mcp-sse)")

    parser_serve.set_defaults(func=run_server)

    # Subcommand: models
    parser_models = subparsers.add_parser("models", help="List available models with local cache status")
    parser_models.set_defaults(func=run_models)
    models_subparsers = parser_models.add_subparsers(dest="models_subcommand")

    parser_models_list = models_subparsers.add_parser("list", help="List available models and recommendations")
    parser_models_list.set_defaults(func=run_models)

    parser_models_clear = models_subparsers.add_parser("clear", help="Clear local cached files for one precision")
    parser_models_clear.add_argument("precision", type=str.lower, choices=["full", "q8", "q4"], help="Model precision cache to clear")
    parser_models_clear.set_defaults(func=run_models_clear)

    # Subcommand: info
    parser_info = subparsers.add_parser("info", help="Show application and environment diagnostics")
    parser_info.add_argument("--json", action="store_true", help="Output diagnostics as JSON")
    parser_info.set_defaults(func=run_info)
    
    # Subcommand: loras
    parser_loras = subparsers.add_parser("loras", help="Manage LoRA models")
    loras_subparsers = parser_loras.add_subparsers(dest="subcommand", required=True)
    
    # loras list
    parser_loras_list = loras_subparsers.add_parser("list", help="List available LoRAs")
    parser_loras_list.set_defaults(func=run_list_loras)

    # Subcommand: mcp
    parser_mcp = subparsers.add_parser("mcp", help="Start Z-Image MCP Server (stdio only)")
    parser_mcp.set_defaults(func=run_mcp)

    args = parser.parse_args()
    if args.command != "info":
        # Ensure DB is initialized for commands that use app state.
        migrations.init_db()
    if hasattr(args, "func"):
        args.func(args)
    else:
        parser.print_help()

if __name__ == "__main__":
    main()
