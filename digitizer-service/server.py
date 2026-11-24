"""Local HTTP service wrapping Open-ECG-Digitizer.

Run from inside Open-ECG-Digitizer/ (the config's weight paths are relative to it):

    PYTORCH_ENABLE_MPS_FALLBACK=1 .venv/bin/python -m uvicorn server:app \
        --app-dir ../digitizer-service --host 127.0.0.1 --port 8000
"""

import re
import os
import sys
import math
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

# Upstream emits Unicode arrows inside its rhythm-assignment try block. On a
# Windows cp1252 stdout, UnicodeEncodeError is caught as ValueError and silently
# skips assignment. Keep numerical behavior independent of console encoding.
if sys.platform == "win32":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

import matplotlib

matplotlib.use("Agg")  # draw plots to files only; must be set before pyplot is imported

import cv2
import numpy as np
import torch
from fastapi import FastAPI, Form, HTTPException, UploadFile
from torchvision.io import decode_image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "preprocessing"))
from lead_ocr import read_labels
from lead_verification import source_regions, compare_labels, review
from tracked_identifier import TrackedLeadIdentifier
from tracked_extractor import TrackedSignalExtractor

from signal_result import NUM_SAMPLES, strip_duration_s, to_result
from src.config.default import get_cfg
from src.digitize import save_png_plot
from src.utils import import_class_from_path

CONFIG_PATH = "src/config/inference_wrapper.yml"
LAYOUTS_PATH = "src/config/lead_layouts_all.yml"

#NOTE: If testing with a NVIDIA GPU, change resampling to 3000
RESAMPLE_SIZE = int(os.environ.get("ECG_RESAMPLE_SIZE", "2000"))
if not 512 <= RESAMPLE_SIZE <= 3000:
    raise ValueError("ECG_RESAMPLE_SIZE must be between 512 and 3000")

# The digitizer measures the grid (mm per pixel) and the strip's width in pixels, but not
# how fast the paper ran. 25 mm/s is the standard speed; some printouts use 50 mm/s, which
# can be passed in the request's paper_speed field. The strip's duration, and so the
# sampling rate, follows from width in mm / paper speed.
DEFAULT_PAPER_SPEED_MM_S = 25.0

# Trace plots: one PNG per digitized image, to compare the digitized traces with the original,
# plus a second PNG showing the T wave found in each lead's median beat.
# Saved on every request so results can be examined afterwards. The trace plot contains
# the uploaded image's pixels, so set ECG_SAVE_TRACE_PLOTS=0 when handling real patient scans.
SAVE_TRACE_PLOTS = os.environ.get("ECG_SAVE_TRACE_PLOTS", "1") != "0"
TRACE_PLOTS_DIR = Path(__file__).resolve().parent / "trace-plots"


# --- Startup: load the model once -------------------------------------------

if torch.cuda.is_available():
    device = "cuda"  # NVIDIA GPU
elif torch.backends.mps.is_available():
    device = "mps"  # Apple Silicon GPU
else:
    device = "cpu" #Any other CPU

if device == "cpu":
    cpu_threads = int(os.environ.get("ECG_CPU_THREADS", "2"))
    if not 1 <= cpu_threads <= 8:
        raise ValueError("ECG_CPU_THREADS must be between 1 and 8")
    torch.set_num_threads(cpu_threads)

cfg = get_cfg(CONFIG_PATH)
cfg.merge_from_list(
    [
        "MODEL.KWARGS.device", device,
        "MODEL.KWARGS.config.LAYOUT_IDENTIFIER.KWARGS.device", device,
        "MODEL.KWARGS.config.LAYOUT_IDENTIFIER.config_path", LAYOUTS_PATH,
        "MODEL.KWARGS.resample_size", RESAMPLE_SIZE,
    ]
)

wrapper = import_class_from_path(cfg.MODEL.class_path)(**cfg.MODEL.KWARGS)
wrapper.identifier = TrackedLeadIdentifier.wrap(wrapper.identifier)
wrapper.signal_extractor = TrackedSignalExtractor.wrap(wrapper.signal_extractor)

# mutual exclusion for the model wrapper
model_lock = threading.Lock()
# matplotlib's pyplot is not safe to use from several threads at once
plot_lock = threading.Lock()
app = FastAPI()
print(f"Digitizer loaded on {device}")


@app.get("/health")
def health():
    # This module completes model loading before uvicorn serves requests.
    return {"status": "ready", "device": device, "resample_size": RESAMPLE_SIZE}


# --- Helpers ----------------------------------------------------------------
def decode_upload(data: bytes) -> torch.Tensor:
    """Turns uploaded image bytes into a 1x3xHxW uint8 tensor."""
    tensor = torch.frombuffer(bytearray(data), dtype=torch.uint8) # create a tensor from the uploaded image bytes 
    tensor = decode_image(tensor, mode="RGB") 
    return tensor.unsqueeze(0)


def run_t_wave_finder(
    leads: dict[str, list[float | None]], sampling_rate: float
) -> dict[str, dict[str, Any]] | None:
    """Finds the T wave in each lead for the analysis step.

    Returns None if the finder could not run (for example neurokit2 is not installed),
    so a T-wave failure never fails the digitization request.
    """
    try:
        from t_wave import find_t_waves  # imported here so the service starts without neurokit2
        t_waves = find_t_waves(leads, sampling_rate)
    except Exception as e:
        print(f"T-wave finder failed: {e}")
        return None
    print(f"T waves found in {len(t_waves)} of {len(leads)} leads")
    return t_waves


def plot_basepath(upload_name: str | None) -> Path:
    """Returns the path (without extension) the plots for one request are saved under."""
    TRACE_PLOTS_DIR.mkdir(exist_ok=True)

    # File name: time of the request plus the upload's name, limited to safe characters.
    stem = re.sub(r"[^A-Za-z0-9_-]", "_", Path(upload_name or "ecg").stem)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    return TRACE_PLOTS_DIR / f"{timestamp}_{stem}"


def save_trace_plot(got: dict[str, Any], basepath: Path) -> Path:
    """Saves the digitizer's four-panel comparison plot for one image and returns its path."""
    # save_png_plot shifts the lines it is given so the leads do not overlap in the
    # picture. Hand it a copy so the real signal values are left untouched.
    canonical = got["signal"]["canonical_lines"]
    canonical_copy = canonical.clone() if canonical is not None else None

    with plot_lock:
        save_png_plot(got, canonical_copy, str(basepath))  # writes <basepath>.png
    return basepath.with_suffix(".png")


# --- Endpoint ---------------------------------------------------------------
@app.post("/digitize")
def digitize(image: UploadFile, paper_speed: float = Form(DEFAULT_PAPER_SPEED_MM_S)) -> dict[str, Any]:
    data = image.file.read(10 * 1024 * 1024 + 1)
    if not data or len(data) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Send an image up to 10 MB.")
    if not math.isfinite(paper_speed) or paper_speed <= 0:
        raise HTTPException(status_code=422, detail="paper_speed must be positive (mm/s).")

    try:
        tensor = decode_upload(data)
        with model_lock:
            wrapper.identifier.reset()
            wrapper.signal_extractor.source_offset = None
            got = wrapper(tensor, layout_should_include_substring=None)
            provenance = wrapper.identifier.provenance
            source_offset = wrapper.signal_extractor.source_offset
            duration = strip_duration_s(got, paper_speed, wrapper.identifier)
        canonical = got["signal"]["canonical_lines"]
        sampling_rate = round(NUM_SAMPLES / duration, 1)
        print(f"Strip: {duration:.2f} s at {paper_speed:g} mm/s -> {sampling_rate} Hz")
        result = to_result(canonical, sampling_rate)
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"Digitization failed: {e}") from e

    if not result["leads"]:
        raise HTTPException(status_code=422, detail="No leads were found.")

    names = list(result["leads"])
    verification = review("source_geometry_unavailable", names)
    try:
        if wrapper.apply_dewarping:
            verification = review("dewarped_coordinates_unsupported", names)
        elif provenance and provenance["matched"]:
            # OCR and source traces must share the exact perspective-corrected
            # image frame; do not compare with the separately processed preview.
            aligned = got["aligned"]["image"][0].permute(1, 2, 0).numpy()
            aligned = np.clip(aligned * 255, 0, 255).astype(np.uint8)
            aligned = cv2.cvtColor(aligned, cv2.COLOR_RGB2BGR)
            if provenance["flipped"]:
                aligned = np.ascontiguousarray(aligned[::-1, ::-1])
            regions = source_regions(
                **{k: provenance[k] for k in ("raw", "normalized", "canonical", "columns", "crop", "flipped")},
                shape=aligned.shape[:2], source_offset=source_offset,
            )
            verification = compare_labels(regions, read_labels(aligned, regions=regions), names)
        else:
            verification = review("layout_not_matched", names)
    except Exception:
        # Missing OCR, unsupported provenance or malformed coordinates must not
        # turn an unchecked assignment into a verified result.
        verification = review("verification_unavailable", names)
    # A successful extraction is not sufficient: the built-in recognizer must
    # have matched a layout rather than returned its default fallback.
    result["modelRecognition"] = {
        "status": "success" if provenance and provenance["matched"] else "failed",
        "leads": names if provenance and provenance["matched"] else [],
    }
    result["leadVerification"] = verification
    result["requiresReview"] = verification["status"] != "verified"

    # T waves are found on every request. They stay inside the service; only the values
    # calculated from them (below) are added to the response.
    t_waves = run_t_wave_finder(result["leads"], result["samplingRateHz"])

    # The plots are only a visual check, so a failure to draw them must not fail the request.
    if SAVE_TRACE_PLOTS:
        basepath = plot_basepath(image.filename)
        try:
            plot_path = save_trace_plot(got, basepath)
            print(f"Saved trace plot: {plot_path}")
        except Exception as e:
            print(f"Could not save trace plot: {e}")

        if t_waves is not None:
            try:
                from t_wave import save_t_wave_plot
                t_wave_path = basepath.with_name(basepath.name + "_t-waves.png")
                with plot_lock:
                    save_t_wave_plot(t_waves, result["samplingRateHz"], t_wave_path)
                print(f"Saved T-wave plot: {t_wave_path}")
            except Exception as e:
                print(f"Could not save T-wave plot: {e}")

    # Measurements (T-wave area, J-point to T end, QT, QTc), returned as tWaveMetrics.
    # Every digitized lead gets an entry, with null where a measurement could not be
    # calculated, even if the T-wave finder failed. If the measurements themselves fail,
    # tWaveMetrics is null and the rest of the response is unaffected.
    result["tWaveMetrics"] = None
    try:
        from t_wave_metrics import compute_t_wave_metrics, to_response
        t_wave_metrics = compute_t_wave_metrics(t_waves, list(result["leads"]), result["samplingRateHz"])
        result["tWaveMetrics"] = to_response(t_wave_metrics)
        # TODO: pass t_wave_metrics to the analysis step once it exists.
    except Exception as e:
        print(f"T-wave metrics failed: {e}")

    return result
