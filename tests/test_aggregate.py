"""The record stated as a total, because one window says almost nothing.

DECISIONS.md D13.4b: "One extreme quantile is unremarkable; the calibration
only means anything in aggregate. The first scored week returned 0.0020 and
that alone justified nothing." D6 measured that 30 percent of daily windows
hold no in-region shallow events at all, so a per-window scoreboard is mostly
a list of windows with nothing in them.

Nothing in production ever aggregated anything. The page published 652 rows of
per-window quantiles and no total, which is why four months of operation read
as having produced no evidence.

These tests pin the aggregate, and in particular pin the two ways it could be
quietly dishonest: counting a test that was not applicable, and summing counts
taken over different regions.
"""

import pytest

from eq import render


def _window(state, **extra):
    base = {
        "model": "baseline",
        "horizon": "daily",
        "stratum": "shallow",
        "window_start_utc": "2026-08-07T00:00:00Z",
        "window_end_utc": "2026-08-08T00:00:00Z",
        "state": state,
        "state_label": state.lower().replace("_", " "),
    }
    base.update(extra)
    return base


def _scored(predicted, observed, *, n_events=None, s=0.5, m=0.5, l=0.5, mask="g" * 64,
            n_quantile=(0.5, 0.5), gain=None):
    """One scored window. An observed count of zero makes S, M and L
    inapplicable, exactly as eq.score produces them.
    """
    events = int(observed) if n_events is None else n_events
    applicable = events > 0
    window = _window(
        "SCORED",
        n_events=events,
        counts={
            "predicted": predicted,
            "actual": observed,
            "difference": observed - predicted,
            "mask_id": mask,
        },
        tests={
            "N": {"name": "N", "status": "APPLICABLE", "label": None,
                  "quantile": list(n_quantile), "observed_statistic": observed},
            "S": {"name": "S", "status": "APPLICABLE" if applicable else "NOT_APPLICABLE",
                  "label": None if applicable else "no seismicity in window",
                  "quantile": s if applicable else None, "observed_statistic": -1.0},
            "M": {"name": "M", "status": "APPLICABLE" if applicable else "NOT_APPLICABLE",
                  "label": None if applicable else "no seismicity in window",
                  "quantile": m if applicable else None, "observed_statistic": -1.0},
            "L": {"name": "L", "status": "APPLICABLE" if applicable else "NOT_APPLICABLE",
                  "label": None if applicable else "no seismicity in window",
                  "quantile": l if applicable else None, "observed_statistic": -1.0},
        },
    )
    if gain is not None:
        window["skill"] = render.skill_block(gain)
    return window


# --------------------------------------------------------------------------
# The headline: predicted against observed
# --------------------------------------------------------------------------

def test_predicted_and_observed_are_summed_across_scored_windows():
    got = render.aggregate([_scored(2.0, 1.0), _scored(2.0, 3.0), _scored(2.0, 0.0)])
    assert got["windows_scored"] == 3
    assert got["counts"]["predicted"] == pytest.approx(6.0)
    assert got["counts"]["observed"] == pytest.approx(4.0)
    assert got["counts"]["difference"] == pytest.approx(-2.0)


def test_the_over_prediction_percentage_is_the_headline_figure():
    """205.1 predicted against 143 observed is +43 percent, the real figure
    the live record carried for four months without publishing it.
    """
    got = render.aggregate([_scored(205.1, 143.0)])
    assert got["counts"]["pct_over_prediction"] == pytest.approx(43.4, abs=0.1)


def test_only_scored_windows_contribute_to_the_counts():
    windows = [
        _scored(2.0, 1.0),
        _window("PUBLISHED_NOT_YET_SCOREABLE", reason="not yet"),
        _window("SCORING_FAILED", reason="no snapshot"),
        _window("NEVER_PUBLISHED", reason="gap"),
    ]
    got = render.aggregate(windows)
    assert got["windows_total"] == 4
    assert got["windows_scored"] == 1
    assert got["windows_awaiting_score"] == 1
    assert got["windows_scoring_failed"] == 1
    assert got["windows_never_published"] == 1
    assert got["counts"]["predicted"] == pytest.approx(2.0)


def test_an_empty_record_aggregates_to_no_counts_rather_than_zero():
    """Zero predicted against zero observed is a perfect forecast. An empty
    record has to say it has nothing, not report a flawless one.
    """
    got = render.aggregate([_window("PUBLISHED_NOT_YET_SCOREABLE", reason="not yet")])
    assert got["windows_scored"] == 0
    assert got["counts"] is None


# --------------------------------------------------------------------------
# The mask, which is how the sign of this finding got reversed once before
# --------------------------------------------------------------------------

def test_counts_taken_over_different_regions_are_refused_rather_than_summed():
    """eq.masked exists because a region-masked expectation was once compared
    against an unmasked observation, reversing the sign of the D14 finding.
    Summing across a grid change would do the same thing more quietly.
    """
    with pytest.raises(render.MaskDisagreementError, match="mask"):
        render.aggregate([_scored(2.0, 1.0, mask="a" * 64), _scored(2.0, 1.0, mask="b" * 64)])


def test_the_aggregate_carries_the_mask_it_was_taken_over():
    got = render.aggregate([_scored(2.0, 1.0, mask="c" * 64)])
    assert got["counts"]["mask_id"] == "c" * 64


# --------------------------------------------------------------------------
# D6's obligation: never count a test that was not applicable
# --------------------------------------------------------------------------

def test_an_inapplicable_test_is_excluded_from_its_denominator():
    """A window with no events makes S, M and L undefined, and pyCSEP hands
    back 1.0 for them, the most passing value there is. Counting those as
    passes would flatter the record by roughly the 30 percent of daily windows
    D6 measured as empty.
    """
    got = render.aggregate([_scored(2.0, 3.0, s=0.5), _scored(2.0, 0.0)])
    assert got["tests"]["S"]["applicable"] == 1
    assert got["tests"]["S"]["rejected"] == 0


def test_a_rejected_spatial_test_is_counted_against_its_applicable_windows():
    """D13.4b's exact statistic: the proportion of windows whose spatial
    quantile is below 0.05.
    """
    got = render.aggregate([
        _scored(2.0, 3.0, s=0.01),
        _scored(2.0, 3.0, s=0.04),
        _scored(2.0, 3.0, s=0.90),
        _scored(2.0, 0.0),
    ])
    assert got["tests"]["S"]["applicable"] == 3
    assert got["tests"]["S"]["rejected"] == 2
    assert got["tests"]["S"]["rejection_rate"] == pytest.approx(2 / 3)
    assert got["rejection_reference"] == 0.05


def test_the_rejection_boundary_is_strictly_below_five_percent():
    """D13.4b says "below 0.05". Exactly 0.05 is not below it."""
    got = render.aggregate([_scored(2.0, 3.0, s=0.05)])
    assert got["tests"]["S"]["rejected"] == 0


def test_no_rejection_rate_is_claimed_for_the_two_sided_count_test():
    """The N test's quantile is a (lower, upper) pair and D13.4b defines the
    0.05 rule only for the spatial test. Inventing a one-sided criterion for N
    would publish a number this project has not justified, so the aggregate
    says so instead, and points at the counts it does state.
    """
    got = render.aggregate([_scored(2.0, 3.0)])
    assert got["tests"]["N"]["rejected"] is None
    assert got["tests"]["N"]["rejection_rate"] is None
    assert "two-sided" in got["tests"]["N"]["criterion"]


def test_every_test_reports_how_many_windows_it_could_be_read_on():
    got = render.aggregate([_scored(2.0, 3.0), _scored(2.0, 0.0), _scored(2.0, 1.0)])
    assert got["tests"]["N"]["applicable"] == 3
    for name in ("S", "M", "L"):
        assert got["tests"][name]["applicable"] == 2


# --------------------------------------------------------------------------
# Empty windows, stated rather than hidden
# --------------------------------------------------------------------------

def test_empty_windows_are_counted_and_shared():
    got = render.aggregate([_scored(2.0, 0.0), _scored(2.0, 0.0), _scored(2.0, 4.0)])
    assert got["empty_windows"]["count"] == 2
    assert got["empty_windows"]["share"] == pytest.approx(2 / 3)


def test_empty_means_no_event_in_region_not_no_event_at_all():
    """The two counts are different numbers and the aggregate needs the
    in-region one.

    A window's `n_events` is every event GeoNet recorded in it. `counts.actual`
    is what survived the region, magnitude and stratum filters, and that is the
    number that decides whether the S, M and L tests mean anything (D7.1a) and
    the number D6 measured when it found 30 percent of daily windows empty.
    Window 2026-08-07 is the live example: 3 events in the window, 0 of them in
    region, S/M/L correctly inapplicable. Counting by `n_events` would call
    that window populated and report 0 empty windows across the whole record,
    which is what it did before this test existed.
    """
    got = render.aggregate([
        _scored(2.0, 0.0, n_events=3),
        _scored(2.0, 0.0, n_events=6),
        _scored(2.0, 4.0, n_events=9),
    ])
    assert got["empty_windows"]["count"] == 2
    assert got["empty_windows"]["share"] == pytest.approx(2 / 3)


# --------------------------------------------------------------------------
# Skill, with D10's caveat still attached
# --------------------------------------------------------------------------

def test_mean_information_gain_carries_the_baseline_caveat():
    got = render.aggregate([_scored(2.0, 3.0, gain=0.4), _scored(2.0, 1.0, gain=0.2)])
    assert got["skill"]["information_gain"] == pytest.approx(0.3)
    assert got["skill"]["windows"] == 2
    assert "known, documented deficiency" in got["skill"]["baseline_caveat"]


def test_skill_is_absent_entirely_when_no_window_measured_it():
    """The benchmark has nothing to gain over, so its aggregate carries no
    skill block at all rather than a zero that would read as a measured tie.
    """
    got = render.aggregate([_scored(2.0, 3.0)])
    assert "skill" not in got
