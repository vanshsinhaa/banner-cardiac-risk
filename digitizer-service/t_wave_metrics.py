"""Measurements built on the T waves found by t_wave.find_t_waves.

Per lead: T-wave area, J-point to T end, QT and QTc (Bazett). Per ECG: one QTc,
the median of the leads' QTc values.
Each lead's T-wave result (see t_wave.analyze_lead) has:
    median_beat   one averaged beat in mV
    r_index       index of the R peak in median_beat
    qrs_onset_ms, qrs_end_ms, t_onset_ms, t_peak_ms, t_offset_ms, t_end_ms
                  times in ms relative to the R peak (qrs_end_ms is the J-point,
                  t_end_ms the tangent-method T end, None if not found)
    t_peak_mv, baseline_mv, beats_used
    rr_ms         the RR interval in ms, the same for every lead (None if not measured)
"""

from typing import Any

import numpy as np


# --- Per-lead measurements --------------------------------------------------
def j_point_to_t_end_ms(t_wave: dict[str, Any]) -> float | None:
    """Time from the J-point (end of the QRS) to the end of the T wave, in ms.

    The T end is the tangent-method end (t_end_ms, see t_wave.find_t_end).
    Returns None if no T end was found, or if it does not come after the J-point.
    """
    t_end = t_wave["t_end_ms"]
    if t_end is None:
        return None
    duration = t_end - t_wave["qrs_end_ms"]
    return float(duration) if duration > 0 else None


def qt_ms(t_wave: dict[str, Any]) -> float | None:
    """QT interval for one lead: QRS onset to the tangent-method T end, in ms.

    Returns None if no T end was found, or if it does not come after the QRS onset.
    """
    t_end = t_wave["t_end_ms"]
    if t_end is None:
        return None
    duration = t_end - t_wave["qrs_onset_ms"]
    return float(duration) if duration > 0 else None


def qtc_ms(qt: float | None, rr_ms: float | None) -> float | None:
    """Heart-rate corrected QT with Bazett's formula, in ms: QT / sqrt(RR in seconds).

    Returns None if QT or the RR interval is missing.
    """
    if qt is None or rr_ms is None or rr_ms <= 0:
        return None
    return float(qt / np.sqrt(rr_ms / 1000))


def ms_to_index(t_wave: dict[str, Any], ms: float, sampling_rate: float) -> int:
    """Converts a time relative to the R peak back to an index in the median beat."""
    return t_wave["r_index"] + round(ms * sampling_rate / 1000)


def t_wave_area(t_wave: dict[str, Any], sampling_rate: float) -> float | None:
    """Signed area of the T wave above the baseline, in mV*ms.

    - Runs from T onset to T offset as found by t_wave.delineate_t_wave.
    - Measured from the baseline (the flat stretch just before the QRS), not raw zero.
    - Signed: an upright T wave gives a positive area, an inverted one a negative area.

    Returns None if the T-wave boundaries fall outside the median beat.
    """
    beat = np.asarray(t_wave["median_beat"], dtype=float)
    start = ms_to_index(t_wave, t_wave["t_onset_ms"], sampling_rate)
    end = ms_to_index(t_wave, t_wave["t_offset_ms"], sampling_rate)
    if not 0 <= start < end < len(beat):
        return None

    above_baseline = beat[start : end + 1] - t_wave["baseline_mv"]
    return float(np.trapezoid(above_baseline, dx=1000 / sampling_rate))


# --- Whole-ECG measurements -------------------------------------------------
def summary_qtc_ms(per_lead: dict[str, dict[str, Any]]) -> float | None:
    """One QTc for the whole ECG: the median of the leads' QTc values.

    The median is used because one badly digitized lead barely moves it. Clinically the
    longest QT is often used instead; switch to max() once the T-wave detection issues
    on noisy leads are fixed. Returns None if no lead has a QTc.
    """
    values = [lead["qtc_ms"] for lead in per_lead.values() if lead["qtc_ms"] is not None]
    return float(np.median(values)) if values else None


# Reasons a measurement is None, listed per lead under "missing".
T_WAVE_FINDER_FAILED = "t_wave_finder_failed"  # the finder did not run for this ECG
NO_T_WAVE_FOUND = "no_t_wave_found"            # the lead was digitized but had no T wave
COULD_NOT_CALCULATE = "could_not_calculate"    # the measurement returned None
CALCULATION_ERROR = "calculation_error"        # the measurement raised an error


def measure_lead(t_wave: dict[str, Any], sampling_rate: float) -> dict[str, Any]:
    """Runs every per-lead measurement. A failing measurement is None, never an error."""
    values: dict[str, Any] = {}
    # Run in this order: qtc_ms uses the qt_ms value calculated before it.
    measurements = {
        "j_point_to_t_end_ms": lambda: j_point_to_t_end_ms(t_wave),
        "qt_ms": lambda: qt_ms(t_wave),
        "qtc_ms": lambda: qtc_ms(values["qt_ms"], t_wave.get("rr_ms")),
        "t_wave_area_mv_ms": lambda: t_wave_area(t_wave, sampling_rate),
    }
    missing: dict[str, str] = {}
    for name, measure in measurements.items():
        try:
            values[name] = measure()
            if values[name] is None:
                missing[name] = COULD_NOT_CALCULATE
        except Exception as e:
            print(f"{name} failed: {e}")
            values[name] = None
            missing[name] = CALCULATION_ERROR
    return {**values, "missing": missing}


def compute_t_wave_metrics(
    t_waves: dict[str, dict[str, Any]] | None, lead_names: list[str], sampling_rate: float
) -> dict[str, Any]:
    """Runs every measurement on every digitized lead.

    Every lead in lead_names appears in the result. A measurement that could not be
    calculated is None (shown as N/A), and "missing" says why.
    t_waves is None when the T-wave finder could not run at all.

    Returns {"leads": per-lead measurements, "qtc_ms": one QTc for the ECG (see
    summary_qtc_ms), "rr_ms": the RR interval used for QTc}.
    """
    per_lead: dict[str, dict[str, Any]] = {}
    for name in lead_names:
        if t_waves is not None and name in t_waves:
            per_lead[name] = measure_lead(t_waves[name], sampling_rate)
            continue
        reason = T_WAVE_FINDER_FAILED if t_waves is None else NO_T_WAVE_FOUND
        empty = {"j_point_to_t_end_ms": None, "qt_ms": None, "qtc_ms": None, "t_wave_area_mv_ms": None}
        per_lead[name] = {**empty, "missing": {measurement: reason for measurement in empty}}

    rr_ms = next((t["rr_ms"] for t in (t_waves or {}).values() if t.get("rr_ms") is not None), None)
    return {"leads": per_lead, "qtc_ms": summary_qtc_ms(per_lead), "rr_ms": rr_ms}


# --- Response ---------------------------------------------------------------
# Names used in the service's JSON response, which uses camelCase like the rest of it.
RESPONSE_NAMES = {
    "t_wave_area_mv_ms": "tWaveAreaMvMs",
    "j_point_to_t_end_ms": "jPointToTEndMs",
    "qt_ms": "qtMs",
    "qtc_ms": "qtcMs",
}


# Decimal places in the response. The calculations keep full precision; the values are
# only accurate to a few ms (about 2 ms per sample, plus digitizing error), so more
# digits would suggest precision that is not there. Times are reported in whole ms, as
# QT and QTc are clinically.
RESPONSE_DECIMALS = {"t_wave_area_mv_ms": 1, "j_point_to_t_end_ms": 0, "qt_ms": 0, "qtc_ms": 0, "rr_ms": 0}


def rounded(key: str, value: float | None) -> float | int | None:
    """Rounds a value for the response; None stays None."""
    if value is None:
        return None
    decimals = RESPONSE_DECIMALS[key]
    return round(value) if decimals == 0 else round(value, decimals)


def to_response(metrics: dict[str, Any]) -> dict[str, Any]:
    """Converts compute_t_wave_metrics' result to the shape returned by /digitize.

    Only the calculated values (and why any are missing) are returned, not the median
    beats or other T-wave internals. Values are rounded (see RESPONSE_DECIMALS).
    """
    leads = {
        name: {
            **{RESPONSE_NAMES[key]: rounded(key, lead[key]) for key in RESPONSE_NAMES},
            "missing": {RESPONSE_NAMES[key]: reason for key, reason in lead["missing"].items()},
        }
        for name, lead in metrics["leads"].items()
    }
    return {
        "qtcMs": rounded("qtc_ms", metrics["qtc_ms"]),
        "rrMs": rounded("rr_ms", metrics["rr_ms"]),
        "qtcFormula": "bazett",
        "qtcSummary": "median_of_leads",
        "leads": leads,
    }
