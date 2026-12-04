import json
import unittest
import numpy as np
from t_wave_metrics import (
    CALCULATION_ERROR, COULD_NOT_CALCULATE, NO_T_WAVE_FOUND, T_WAVE_FINDER_FAILED,
    compute_t_wave_metrics, j_point_to_t_end_ms, qt_ms, qtc_ms, t_wave_area, to_response,
)

SAMPLING_RATE = 500  # Hz, so one sample = 2 ms


def make_t_wave(amplitude_mv, baseline_mv=0.0, onset_ms=150, offset_ms=350):
    """A median beat whose T wave is a half sine from onset_ms to offset_ms after the R peak.

    A half sine of height A over D ms has an exact area of 2 * A * D / pi.
    """
    r_index = 100
    beat = np.full(400, baseline_mv)
    start = r_index + onset_ms * SAMPLING_RATE // 1000
    end = r_index + offset_ms * SAMPLING_RATE // 1000
    beat[start : end + 1] += amplitude_mv * np.sin(np.linspace(0, np.pi, end - start + 1))
    return {
        "median_beat": beat.tolist(), "r_index": r_index, "baseline_mv": baseline_mv,
        "qrs_onset_ms": -40, "qrs_end_ms": 50, "t_onset_ms": onset_ms, "t_offset_ms": offset_ms,
        "t_end_ms": offset_ms, "rr_ms": 1000.0,
    }


class TWaveAreaTests(unittest.TestCase):
    def test_upright_t_wave_matches_the_exact_area(self):
        expected = 2 * 0.4 * 200 / np.pi  # 0.4 mV over 200 ms, about 50.9 mV*ms
        self.assertAlmostEqual(t_wave_area(make_t_wave(0.4), SAMPLING_RATE), expected, places=1)

    def test_inverted_t_wave_gives_negative_area(self):
        upright = t_wave_area(make_t_wave(0.4), SAMPLING_RATE)
        inverted = t_wave_area(make_t_wave(-0.4), SAMPLING_RATE)
        self.assertAlmostEqual(inverted, -upright)

    def test_area_is_measured_from_the_baseline_not_zero(self):
        on_zero = t_wave_area(make_t_wave(0.4), SAMPLING_RATE)
        shifted = t_wave_area(make_t_wave(0.4, baseline_mv=0.15), SAMPLING_RATE)
        self.assertAlmostEqual(shifted, on_zero)

    def test_area_does_not_depend_on_sampling_rate_units(self):
        # The same T wave sampled at 1000 Hz must give the same area in mV*ms.
        wave = make_t_wave(0.4)
        beat = np.asarray(wave["median_beat"])
        upsampled = dict(wave, median_beat=np.interp(np.arange(0, 400, 0.5), np.arange(400), beat).tolist(),
                         r_index=wave["r_index"] * 2)
        self.assertAlmostEqual(t_wave_area(upsampled, 1000), t_wave_area(wave, SAMPLING_RATE), places=1)

    def test_boundaries_outside_the_beat_give_none(self):
        past_the_end = dict(make_t_wave(0.4), t_offset_ms=900)  # beat only runs to 598 ms
        self.assertIsNone(t_wave_area(past_the_end, SAMPLING_RATE))


class JPointToTEndTests(unittest.TestCase):
    def test_measures_from_the_j_point_to_the_tangent_t_end(self):
        wave = dict(make_t_wave(0.4), qrs_end_ms=48, t_end_ms=372.5)
        self.assertAlmostEqual(j_point_to_t_end_ms(wave), 324.5)

    def test_no_t_end_gives_none(self):
        self.assertIsNone(j_point_to_t_end_ms(dict(make_t_wave(0.4), t_end_ms=None)))

    def test_t_end_before_the_j_point_gives_none(self):
        self.assertIsNone(j_point_to_t_end_ms(dict(make_t_wave(0.4), qrs_end_ms=60, t_end_ms=40)))

    def test_missing_t_end_is_marked_could_not_calculate(self):
        wave = dict(make_t_wave(0.4), t_end_ms=None)
        lead = compute_t_wave_metrics({"I": wave}, ["I"], SAMPLING_RATE)["leads"]["I"]
        self.assertIsNone(lead["j_point_to_t_end_ms"])
        self.assertEqual(lead["missing"]["j_point_to_t_end_ms"], COULD_NOT_CALCULATE)
        self.assertIsNotNone(lead["t_wave_area_mv_ms"])  # the area does not need the T end


class QtAndQtcTests(unittest.TestCase):
    def test_qt_runs_from_qrs_onset_to_the_tangent_t_end(self):
        self.assertAlmostEqual(qt_ms(dict(make_t_wave(0.4), qrs_onset_ms=-40, t_end_ms=360)), 400)

    def test_qt_without_a_t_end_gives_none(self):
        self.assertIsNone(qt_ms(dict(make_t_wave(0.4), t_end_ms=None)))

    def test_bazett_formula(self):
        self.assertAlmostEqual(qtc_ms(400, 1000), 400)  # 60 bpm: no correction
        self.assertAlmostEqual(qtc_ms(400, 640), 500)   # ~94 bpm: 400 / sqrt(0.64)
        self.assertAlmostEqual(qtc_ms(400, 1440), 400 / 1.2)  # ~42 bpm

    def test_missing_qt_or_rr_gives_none(self):
        self.assertIsNone(qtc_ms(None, 1000))
        self.assertIsNone(qtc_ms(400, None))
        self.assertIsNone(qtc_ms(400, 0))

    def test_every_lead_gets_its_own_qtc_and_the_ecg_gets_the_median(self):
        waves = {name: dict(make_t_wave(0.4), t_end_ms=end, rr_ms=640.0)
                 for name, end in [("I", 360), ("II", 400), ("V1", 600)]}  # V1 is an outlier
        metrics = compute_t_wave_metrics(waves, ["I", "II", "V1"], SAMPLING_RATE)
        self.assertAlmostEqual(metrics["leads"]["I"]["qtc_ms"], 400 / 0.8)
        self.assertAlmostEqual(metrics["leads"]["II"]["qtc_ms"], 440 / 0.8)
        self.assertAlmostEqual(metrics["qtc_ms"], 440 / 0.8)  # the median ignores the V1 outlier
        self.assertEqual(metrics["rr_ms"], 640.0)

    def test_no_rr_interval_leaves_qtc_missing_but_keeps_qt(self):
        lead = compute_t_wave_metrics({"I": dict(make_t_wave(0.4), rr_ms=None)}, ["I"], SAMPLING_RATE)
        self.assertIsNotNone(lead["leads"]["I"]["qt_ms"])
        self.assertEqual(lead["leads"]["I"]["missing"]["qtc_ms"], COULD_NOT_CALCULATE)
        self.assertIsNone(lead["qtc_ms"])

    def test_finder_failure_gives_no_qtc(self):
        metrics = compute_t_wave_metrics(None, ["I"], SAMPLING_RATE)
        self.assertIsNone(metrics["qtc_ms"])
        self.assertEqual(metrics["leads"]["I"]["missing"]["qtc_ms"], T_WAVE_FINDER_FAILED)


class ResponseTests(unittest.TestCase):
    def test_response_uses_camel_case_and_only_the_calculated_values(self):
        waves = {"II": dict(make_t_wave(0.4), rr_ms=640.0)}
        response = to_response(compute_t_wave_metrics(waves, ["I", "II"], SAMPLING_RATE))
        self.assertEqual(set(response), {"qtcMs", "rrMs", "qtcFormula", "qtcSummary", "leads"})
        self.assertEqual(response["qtcFormula"], "bazett")
        self.assertEqual(set(response["leads"]["II"]),
                         {"tWaveAreaMvMs", "jPointToTEndMs", "qtMs", "qtcMs", "missing"})
        self.assertNotIn("median_beat", json.dumps(response))
        self.assertIsNone(response["leads"]["I"]["qtcMs"])
        self.assertEqual(response["leads"]["I"]["missing"]["qtcMs"], NO_T_WAVE_FOUND)

    def test_response_rounds_times_to_whole_ms_and_area_to_one_decimal(self):
        waves = {"II": dict(make_t_wave(0.4), t_end_ms=372.6, rr_ms=722.4)}
        metrics = compute_t_wave_metrics(waves, ["II"], SAMPLING_RATE)
        lead = to_response(metrics)["leads"]["II"]
        self.assertEqual(lead["qtMs"], 413)               # 372.6 - (-40) = 412.6
        self.assertEqual(lead["jPointToTEndMs"], 323)     # 372.6 - 50 = 322.6
        self.assertEqual(to_response(metrics)["rrMs"], 722)
        self.assertEqual(lead["tWaveAreaMvMs"], round(metrics["leads"]["II"]["t_wave_area_mv_ms"], 1))
        self.assertAlmostEqual(metrics["leads"]["II"]["qt_ms"], 412.6)  # full precision internally

    def test_response_is_valid_json(self):
        response = to_response(compute_t_wave_metrics(None, ["I"], SAMPLING_RATE))
        self.assertEqual(json.loads(json.dumps(response, allow_nan=False)), response)


class MissingMeasurementTests(unittest.TestCase):
    def test_every_digitized_lead_appears_with_a_reason_when_missing(self):
        metrics = compute_t_wave_metrics({"II": make_t_wave(0.4)}, ["I", "II"], SAMPLING_RATE)
        self.assertEqual(set(metrics["leads"]), {"I", "II"})
        self.assertIsNotNone(metrics["leads"]["II"]["t_wave_area_mv_ms"])
        self.assertNotIn("t_wave_area_mv_ms", metrics["leads"]["II"]["missing"])
        self.assertIsNone(metrics["leads"]["I"]["t_wave_area_mv_ms"])
        self.assertEqual(metrics["leads"]["I"]["missing"]["t_wave_area_mv_ms"], NO_T_WAVE_FOUND)

    def test_finder_failure_still_lists_every_lead(self):
        metrics = compute_t_wave_metrics(None, ["I", "II"], SAMPLING_RATE)
        for lead in metrics["leads"].values():
            self.assertIsNone(lead["t_wave_area_mv_ms"])
            self.assertEqual(lead["missing"]["t_wave_area_mv_ms"], T_WAVE_FINDER_FAILED)

    def test_area_out_of_range_is_marked_could_not_calculate(self):
        past_the_end = dict(make_t_wave(0.4), t_offset_ms=900)
        lead = compute_t_wave_metrics({"I": past_the_end}, ["I"], SAMPLING_RATE)["leads"]["I"]
        self.assertIsNone(lead["t_wave_area_mv_ms"])
        self.assertEqual(lead["missing"]["t_wave_area_mv_ms"], COULD_NOT_CALCULATE)

    def test_one_broken_lead_does_not_stop_the_others(self):
        broken = {"median_beat": [], "r_index": 0}  # missing fields make the area raise
        metrics = compute_t_wave_metrics({"I": broken, "II": make_t_wave(0.4)}, ["I", "II"], SAMPLING_RATE)
        self.assertEqual(metrics["leads"]["I"]["missing"]["t_wave_area_mv_ms"], CALCULATION_ERROR)
        self.assertIsNotNone(metrics["leads"]["II"]["t_wave_area_mv_ms"])


if __name__ == "__main__": unittest.main()
