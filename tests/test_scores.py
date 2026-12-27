"""A score, once produced, must survive the run that produced it.

D7 says the score of record is not recomputed. Until this module existed the
codebase said so in three docstrings and did the opposite: every render
rebuilt every window from the T+45 snapshot, and since snapshots are
gitignored and the CI runner holds only the one it pulled that morning, every
window older than a day re-rendered as SCORING_FAILED. 436 of 652 published
rows said "scoring failed" about windows that had scored correctly months
earlier. These tests pin the persistence that makes D7 true rather than
aspirational.
"""

import json
from datetime import date, datetime, timezone

import pytest

from eq import paths, score, scores
from eq.masked import MaskedCount


def _test(name, statistic, quantile, *, applicable=True, conditional=True):
    return score.ConsistencyTestResult(
        name,
        statistic,
        quantile,
        applicable=applicable,
        conditions_on_observations=conditional,
    )


def _result(*, n_events=3, mask="m" * 64):
    """A ScoreResult shaped like one real window, for round-tripping."""
    empty = n_events == 0
    return score.ScoreResult(
        window_start=datetime(2026, 8, 7, tzinfo=timezone.utc),
        window_end=datetime(2026, 8, 8, tzinfo=timezone.utc),
        n_test=_test("N", 0.0, (1.0, 0.1147788), conditional=False),
        s_test=_test("S", -1.5, 0.42, applicable=not empty),
        m_test=_test("M", -2.5, 0.31, applicable=not empty),
        l_test=_test("L", -3.5, 0.22, applicable=not empty),
        expected_count=MaskedCount(2.1647484485771846, mask),
        observed_count=MaskedCount(float(n_events), mask),
        n_events_used=n_events,
        n_out_of_region=4,
        n_above_mmax=0,
        n_below_mmin=1,
    )


# --------------------------------------------------------------------------
# Where a score lives
# --------------------------------------------------------------------------

def test_one_file_per_forecast_type_not_one_per_window(tmp_path):
    """Eight files, matching the eight rendered site payloads one to one.

    The first version of this module wrote one file per window, copying
    eq.publish's layout. A forecast is one file per window because the file IS
    the commitment and its commit timestamp is the per-window evidence. A
    score carries no such property: every one is produced 45 days late, in a
    batch, by one run, in one commit. The granularity bought nothing a reader
    could check and cost 432 files.
    """
    got = scores.feed_path("baseline", "daily", "shallow", base_dir=tmp_path)
    assert got == tmp_path / "baseline" / "daily" / "shallow.json"


def test_the_default_scores_dir_is_committed_not_under_gitignored_data():
    """A score that lives under data/ is a score that does not survive CI.

    This is the whole defect in one assertion: data/ is gitignored, so the
    scores directory has to sit beside forecasts/ and evaluation/ to be
    committed with the run that produced it.
    """
    assert paths.SCORES_DIR == paths.REPO_ROOT / "scores"
    assert paths.DATA_DIR not in paths.SCORES_DIR.parents


# --------------------------------------------------------------------------
# Round trip
# --------------------------------------------------------------------------

def test_a_written_score_reads_back_with_every_number_intact(tmp_path):
    written = scores.write_score(
        _result(),
        model="baseline",
        horizon="daily",
        stratum="shallow",
        n_events=3,
        target_snapshot_date=date(2026, 9, 22),
        provenance=scores.PROVENANCE_SCORED,
        base_dir=tmp_path,
    )
    assert written.exists()

    got = scores.read_score(
        "baseline", "daily", "shallow", datetime(2026, 8, 7, tzinfo=timezone.utc),
        base_dir=tmp_path,
    )
    assert got is not None
    assert got.model == "baseline"
    assert got.horizon == "daily"
    assert got.stratum == "shallow"
    assert got.n_events == 3
    assert got.provenance == scores.PROVENANCE_SCORED
    assert got.target_snapshot_date == date(2026, 9, 22)
    assert got.window_start == datetime(2026, 8, 7, tzinfo=timezone.utc)
    assert got.window_end == datetime(2026, 8, 8, tzinfo=timezone.utc)

    assert got.score.n_test.quantile == (1.0, 0.1147788)
    assert got.score.n_test.applicable is True
    assert got.score.n_test.conditions_on_observations is False
    assert got.score.s_test.quantile == pytest.approx(0.42)
    assert got.score.expected_count.value == pytest.approx(2.1647484485771846)
    assert got.score.observed_count.value == pytest.approx(3.0)
    assert got.score.n_out_of_region == 4
    assert got.score.n_below_mmin == 1


def test_the_expected_versus_observed_comparison_survives_the_round_trip(tmp_path):
    """The two numbers a reader can actually read have to come back masked.

    A round trip that lost the mask would let a region-masked expectation be
    compared against an unmasked observation, which is the error eq.masked
    exists to prevent and which reversed the sign of the D14 finding once.
    """
    scores.write_score(
        _result(), model="baseline", horizon="daily", stratum="shallow",
        n_events=3, target_snapshot_date=date(2026, 9, 22),
        provenance=scores.PROVENANCE_SCORED, base_dir=tmp_path,
    )
    got = scores.read_score(
        "baseline", "daily", "shallow", datetime(2026, 8, 7, tzinfo=timezone.utc),
        base_dir=tmp_path,
    )
    comparison = got.score.n_test_comparison()
    assert comparison.expected == pytest.approx(2.1647484485771846)
    assert comparison.observed == pytest.approx(3.0)
    assert comparison.mask_id == "m" * 64


def test_an_empty_window_round_trips_with_its_tests_still_inapplicable(tmp_path):
    scores.write_score(
        _result(n_events=0), model="baseline", horizon="daily", stratum="shallow",
        n_events=0, target_snapshot_date=date(2026, 9, 22),
        provenance=scores.PROVENANCE_SCORED, base_dir=tmp_path,
    )
    got = scores.read_score(
        "baseline", "daily", "shallow", datetime(2026, 8, 7, tzinfo=timezone.utc),
        base_dir=tmp_path,
    )
    assert got.score.n_test.applicable is True
    assert got.score.s_test.applicable is False
    assert got.score.m_test.applicable is False
    assert got.score.l_test.applicable is False


def test_reading_a_window_that_was_never_scored_returns_none(tmp_path):
    assert scores.read_score(
        "baseline", "daily", "shallow", datetime(2026, 8, 7, tzinfo=timezone.utc),
        base_dir=tmp_path,
    ) is None


# --------------------------------------------------------------------------
# The invariant is re-checked on the way in, not trusted
# --------------------------------------------------------------------------

def test_a_tampered_file_claiming_a_pass_on_an_empty_window_is_refused(tmp_path):
    """D7.1a has to hold for a score read from disk, not just one just computed.

    pyCSEP returns quantile 1.0, the most passing value there is, for a
    conditional test on a window with no events. A stored score asserting that
    1.0 is applicable would publish a perfect result on no evidence, which is
    exactly what D7.1a exists to stop. ScoreResult.__post_init__ already
    refuses to be constructed that way; reading has to go through it.
    """
    scores.write_score(
        _result(n_events=0), model="baseline", horizon="daily", stratum="shallow",
        n_events=0, target_snapshot_date=date(2026, 9, 22),
        provenance=scores.PROVENANCE_SCORED, base_dir=tmp_path,
    )
    path = scores.feed_path("baseline", "daily", "shallow", base_dir=tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["windows"]["2026-08-07"]["tests"]["S"]["applicable"] = True
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="D7.1a"):
        scores.read_score(
            "baseline", "daily", "shallow", datetime(2026, 8, 7, tzinfo=timezone.utc),
            base_dir=tmp_path,
        )


def test_an_unknown_provenance_is_refused_on_write(tmp_path):
    """Provenance is the difference between a score and a recovered score.

    The backfill recovers scores from previously published payloads rather
    than re-scoring them, and a reader is entitled to know which they are
    looking at. A free-text field would drift; the allowed set is closed.
    """
    with pytest.raises(ValueError, match="provenance"):
        scores.write_score(
            _result(), model="baseline", horizon="daily", stratum="shallow",
            n_events=3, target_snapshot_date=date(2026, 9, 22),
            provenance="looks-about-right", base_dir=tmp_path,
        )


# --------------------------------------------------------------------------
# Information gain travels with the score it belongs to
# --------------------------------------------------------------------------

def test_information_gain_is_optional_and_absent_for_the_benchmark(tmp_path):
    """The baseline is the benchmark, so it has nothing to gain over.

    None here means "not applicable to this model", which is different from
    zero: zero would be a real measured tie against itself.
    """
    scores.write_score(
        _result(), model="baseline", horizon="daily", stratum="shallow",
        n_events=3, target_snapshot_date=date(2026, 9, 22),
        provenance=scores.PROVENANCE_SCORED, base_dir=tmp_path,
    )
    got = scores.read_score(
        "baseline", "daily", "shallow", datetime(2026, 8, 7, tzinfo=timezone.utc),
        base_dir=tmp_path,
    )
    assert got.information_gain is None


def test_information_gain_round_trips_when_it_was_measured(tmp_path):
    scores.write_score(
        _result(), model="adaptive", horizon="daily", stratum="shallow",
        n_events=3, target_snapshot_date=date(2026, 9, 22),
        provenance=scores.PROVENANCE_SCORED, information_gain=-0.0314,
        base_dir=tmp_path,
    )
    got = scores.read_score(
        "adaptive", "daily", "shallow", datetime(2026, 8, 7, tzinfo=timezone.utc),
        base_dir=tmp_path,
    )
    assert got.information_gain == pytest.approx(-0.0314)


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------

def test_a_write_leaves_no_temp_file_behind(tmp_path):
    """Matching eq.anchor.write_manifest and eq.render.write_site: a crashed
    write must never leave a partial score where a reader might load it.
    """
    scores.write_score(
        _result(), model="baseline", horizon="daily", stratum="shallow",
        n_events=3, target_snapshot_date=date(2026, 9, 22),
        provenance=scores.PROVENANCE_SCORED, base_dir=tmp_path,
    )
    assert list(tmp_path.rglob("*.tmp")) == []


def test_rewriting_the_same_window_is_refused_by_default(tmp_path):
    """D7: the score of record does not move once published.

    Overwriting is how the current defect would come back: a second render
    computing a different number for an already-scored window and quietly
    replacing it. The only way past this is an explicit flag, used by the
    backfill when it upgrades a recovered score to a re-scored one.
    """
    kwargs = dict(
        model="baseline", horizon="daily", stratum="shallow", n_events=3,
        target_snapshot_date=date(2026, 9, 22),
        provenance=scores.PROVENANCE_SCORED, base_dir=tmp_path,
    )
    scores.write_score(_result(), **kwargs)
    with pytest.raises(scores.ScoreAlreadyRecordedError):
        scores.write_score(_result(), **kwargs)


def test_an_explicit_replace_is_allowed_so_the_backfill_can_be_corrected(tmp_path):
    kwargs = dict(
        model="baseline", horizon="daily", stratum="shallow", n_events=3,
        target_snapshot_date=date(2026, 9, 22), base_dir=tmp_path,
    )
    scores.write_score(_result(), provenance=scores.PROVENANCE_RECONSTRUCTED, **kwargs)
    scores.write_score(
        _result(), provenance=scores.PROVENANCE_SCORED, replace=True, **kwargs
    )
    got = scores.read_score(
        "baseline", "daily", "shallow", datetime(2026, 8, 7, tzinfo=timezone.utc),
        base_dir=tmp_path,
    )
    assert got.provenance == scores.PROVENANCE_SCORED


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------

def test_recorded_windows_lists_every_scored_window_start(tmp_path):
    for day in (7, 9, 8):
        result = _result()
        object.__setattr__(result, "window_start", datetime(2026, 8, day, tzinfo=timezone.utc))
        object.__setattr__(result, "window_end", datetime(2026, 8, day + 1, tzinfo=timezone.utc))
        scores.write_score(
            result, model="baseline", horizon="daily", stratum="shallow",
            n_events=3, target_snapshot_date=date(2026, 9, 22),
            provenance=scores.PROVENANCE_SCORED, base_dir=tmp_path,
        )
    got = scores.recorded_windows("baseline", "daily", "shallow", base_dir=tmp_path)
    assert got == [
        datetime(2026, 8, 7, tzinfo=timezone.utc),
        datetime(2026, 8, 8, tzinfo=timezone.utc),
        datetime(2026, 8, 9, tzinfo=timezone.utc),
    ]


def test_recorded_windows_is_empty_when_nothing_has_scored(tmp_path):
    assert scores.recorded_windows("baseline", "daily", "shallow", base_dir=tmp_path) == []


# --------------------------------------------------------------------------
# What a recovered score cannot know
#
# A score recovered from a published site payload carries the numbers that
# were published: the four tests, the predicted and observed counts, and the
# event total. It does NOT carry eq.score's event accounting
# (n_out_of_region, n_above_mmax, n_below_mmin), because the renderer never
# published those. Writing zeros there would state three measurements that
# were never made, on a record whose whole claim is that its numbers are
# checkable. So the accounting is absent, and says it is absent.
# --------------------------------------------------------------------------

def test_a_score_written_without_accounting_declares_it_unpublished(tmp_path):
    scores.write_score(
        _result(), model="baseline", horizon="daily", stratum="shallow",
        n_events=3, target_snapshot_date=date(2026, 9, 22),
        provenance=scores.PROVENANCE_RECONSTRUCTED,
        provenance_detail="site/baseline/daily/shallow.json at 9c9b985",
        accounting_published=False,
        base_dir=tmp_path,
    )
    path = scores.feed_path("baseline", "daily", "shallow", base_dir=tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    entry = payload["windows"]["2026-08-07"]
    assert entry["accounting"] is None
    assert "n_out_of_region" not in entry

    got = scores.read_score(
        "baseline", "daily", "shallow", datetime(2026, 8, 7, tzinfo=timezone.utc),
        base_dir=tmp_path,
    )
    assert got.accounting_published is False
    assert got.provenance == scores.PROVENANCE_RECONSTRUCTED
    assert got.provenance_detail == "site/baseline/daily/shallow.json at 9c9b985"


def test_a_normally_scored_window_publishes_its_full_accounting(tmp_path):
    scores.write_score(
        _result(), model="baseline", horizon="daily", stratum="shallow",
        n_events=3, target_snapshot_date=date(2026, 9, 22),
        provenance=scores.PROVENANCE_SCORED, base_dir=tmp_path,
    )
    got = scores.read_score(
        "baseline", "daily", "shallow", datetime(2026, 8, 7, tzinfo=timezone.utc),
        base_dir=tmp_path,
    )
    assert got.accounting_published is True
    assert got.score.n_out_of_region == 4
    assert got.score.n_below_mmin == 1


def test_the_tests_and_counts_survive_a_score_with_no_accounting(tmp_path):
    """Everything the page actually reads has to come back, accounting or not."""
    scores.write_score(
        _result(), model="baseline", horizon="daily", stratum="shallow",
        n_events=3, target_snapshot_date=date(2026, 9, 22),
        provenance=scores.PROVENANCE_RECONSTRUCTED, accounting_published=False,
        base_dir=tmp_path,
    )
    got = scores.read_score(
        "baseline", "daily", "shallow", datetime(2026, 8, 7, tzinfo=timezone.utc),
        base_dir=tmp_path,
    )
    assert got.score.n_test.quantile == (1.0, 0.1147788)
    assert got.score.s_test.applicable is True
    assert got.score.n_test_comparison().observed == pytest.approx(3.0)
