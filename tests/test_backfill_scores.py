"""Recovering the scores the renderer published and then overwrote.

95 daily windows per forecast type scored correctly between 2026-08-07 and
2026-11-11. Each was published as SCORED for exactly one day and then
re-rendered as SCORING_FAILED, because the T+45 snapshot it was computed
against is gitignored and exists only on the runner that pulled it.

The numbers were never lost. Every one of them is still in the git history of
site/, in the payload published on the day it scored. This recovers them.

What it must not do is pretend they are live scores. A recovered score carries
the number that was published, the commit it came from, and an explicit
statement that eq.score's event accounting was never published and is
therefore absent rather than zero.
"""

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from eq import scores

import backfill_scores as backfill


def _payload(window_start, *, state="SCORED", predicted=2.1647, actual=0.0,
             n_events=3, mask="g" * 64, s_status="NOT_APPLICABLE", s_quantile=None):
    window_end = window_start.replace(day=window_start.day + 1)
    applicable = actual > 0
    if s_status == "NOT_APPLICABLE" and applicable:
        s_status, s_quantile = "APPLICABLE", 0.5
    row = {
        "model": "baseline",
        "horizon": "daily",
        "stratum": "shallow",
        "window_start_utc": window_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window_end_utc": window_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "state": state,
        "state_label": state.lower().replace("_", " "),
    }
    if state == "SCORED":
        row["n_events"] = n_events
        row["counts"] = {
            "predicted": predicted,
            "actual": actual,
            "difference": actual - predicted,
            "mask_id": mask,
        }
        row["tests"] = {
            "N": {"name": "N", "status": "APPLICABLE", "label": None,
                  "quantile": [1.0, 0.1147788], "observed_statistic": actual},
            "S": {"name": "S", "status": s_status,
                  "label": None if applicable else "no seismicity in window",
                  "quantile": s_quantile, "observed_statistic": -1.0},
            "M": {"name": "M", "status": s_status,
                  "label": None if applicable else "no seismicity in window",
                  "quantile": s_quantile, "observed_statistic": -2.0},
            "L": {"name": "L", "status": s_status,
                  "label": None if applicable else "no seismicity in window",
                  "quantile": s_quantile, "observed_statistic": -3.0},
        }
    else:
        row["reason"] = "no snapshot for 2026-09-22"
    return {
        "generated_at_utc": "2026-09-22T10:00:00Z",
        "scoreboards": {"baseline/daily/shallow": [row]},
    }


# --------------------------------------------------------------------------
# Pulling the scored rows out of a payload
# --------------------------------------------------------------------------

def test_only_scored_rows_are_recovered():
    scored = _payload(datetime(2026, 8, 7, tzinfo=timezone.utc))
    failed = _payload(datetime(2026, 8, 7, tzinfo=timezone.utc), state="SCORING_FAILED")
    assert len(backfill.scored_rows(scored)) == 1
    assert backfill.scored_rows(failed) == []


def test_a_payload_with_no_scoreboards_recovers_nothing():
    assert backfill.scored_rows({"generated_at_utc": "x"}) == []
    assert backfill.scored_rows({}) == []


# --------------------------------------------------------------------------
# Turning a published row back into a score of record
# --------------------------------------------------------------------------

def test_a_recovered_row_keeps_the_numbers_that_were_published(tmp_path):
    row = backfill.scored_rows(_payload(datetime(2026, 8, 7, tzinfo=timezone.utc)))[0]
    backfill.record(row, commit="9c9b985", scores_dir=tmp_path)

    got = scores.read_score(
        "baseline", "daily", "shallow", datetime(2026, 8, 7, tzinfo=timezone.utc),
        base_dir=tmp_path,
    )
    assert got.provenance == scores.PROVENANCE_RECONSTRUCTED
    assert "9c9b985" in got.provenance_detail
    assert got.n_events == 3
    assert got.score.n_test_comparison().expected == pytest.approx(2.1647)
    assert got.score.n_test_comparison().observed == pytest.approx(0.0)
    assert got.score.n_test.quantile == (1.0, 0.1147788)


def test_a_recovered_score_declares_its_accounting_unpublished(tmp_path):
    """The renderer never published n_out_of_region, n_above_mmax or
    n_below_mmin, so a recovered score cannot state them. Three zeros would
    read as three measurements.
    """
    row = backfill.scored_rows(_payload(datetime(2026, 8, 7, tzinfo=timezone.utc)))[0]
    backfill.record(row, commit="9c9b985", scores_dir=tmp_path)

    got = scores.read_score(
        "baseline", "daily", "shallow", datetime(2026, 8, 7, tzinfo=timezone.utc),
        base_dir=tmp_path,
    )
    assert got.accounting_published is False

    on_disk = json.loads(
        scores.feed_path("baseline", "daily", "shallow", base_dir=tmp_path)
        .read_text(encoding="utf-8")
    )
    assert on_disk["windows"]["2026-08-07"]["accounting"] is None


def test_the_empty_window_rule_is_enforced_on_recovered_data(tmp_path):
    """A historical payload that claims an applicable spatial test on a window
    with no observed events is internally inconsistent, and D7.1a says so.
    Recovery must refuse it rather than import it.
    """
    bad = _payload(datetime(2026, 8, 7, tzinfo=timezone.utc), actual=0.0)
    bad["scoreboards"]["baseline/daily/shallow"][0]["tests"]["S"]["status"] = "APPLICABLE"
    row = backfill.scored_rows(bad)[0]
    with pytest.raises(ValueError, match="D7.1a"):
        backfill.record(row, commit="9c9b985", scores_dir=tmp_path)


def test_the_freeze_date_is_derived_from_the_window_close(tmp_path):
    row = backfill.scored_rows(_payload(datetime(2026, 8, 7, tzinfo=timezone.utc)))[0]
    backfill.record(row, commit="9c9b985", scores_dir=tmp_path)
    got = scores.read_score(
        "baseline", "daily", "shallow", datetime(2026, 8, 7, tzinfo=timezone.utc),
        base_dir=tmp_path,
    )
    assert got.target_snapshot_date.isoformat() == "2026-09-22"


def test_recording_a_window_that_already_has_a_score_is_skipped(tmp_path):
    """Idempotent, and never overwrites a real score with a recovered one.

    A live score produced from its own T+45 snapshot is a stronger claim than
    a number read back out of a published payload, so the backfill must not be
    able to downgrade one by being run twice.
    """
    row = backfill.scored_rows(_payload(datetime(2026, 8, 7, tzinfo=timezone.utc)))[0]
    assert backfill.record(row, commit="aaa", scores_dir=tmp_path) is True
    assert backfill.record(row, commit="bbb", scores_dir=tmp_path) is False

    got = scores.read_score(
        "baseline", "daily", "shallow", datetime(2026, 8, 7, tzinfo=timezone.utc),
        base_dir=tmp_path,
    )
    assert "aaa" in got.provenance_detail


# --------------------------------------------------------------------------
# Walking a real repository
# --------------------------------------------------------------------------

@pytest.fixture
def repo(tmp_path):
    """A throwaway git repo shaped like this one: a site payload that reports
    a window SCORED in one commit and SCORING_FAILED in the next.
    """
    root = tmp_path / "repo"
    (root / "site" / "baseline" / "daily" / "shallow").mkdir(parents=True)
    run = lambda *args: subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    )
    run("init", "-q")
    run("config", "user.email", "t@example.com")
    run("config", "user.name", "T")

    target = root / "site" / "baseline" / "daily" / "shallow.json"

    target.write_text(
        json.dumps(_payload(datetime(2026, 8, 7, tzinfo=timezone.utc))), encoding="utf-8"
    )
    run("add", "-A")
    run("commit", "-q", "-m", "scored")

    # The next day's render loses it, exactly as production did.
    target.write_text(
        json.dumps(
            _payload(datetime(2026, 8, 7, tzinfo=timezone.utc), state="SCORING_FAILED")
        ),
        encoding="utf-8",
    )
    run("add", "-A")
    run("commit", "-q", "-m", "lost it")
    return root


def test_backfill_recovers_a_score_the_latest_commit_no_longer_reports(repo, tmp_path):
    """The whole point. HEAD says SCORING_FAILED; the score is one commit back."""
    scores_dir = tmp_path / "recovered"
    summary = backfill.backfill(repo, scores_dir=scores_dir)

    assert summary.recovered == 1
    got = scores.read_score(
        "baseline", "daily", "shallow", datetime(2026, 8, 7, tzinfo=timezone.utc),
        base_dir=scores_dir,
    )
    assert got is not None
    assert got.score.n_test_comparison().expected == pytest.approx(2.1647)


def test_backfill_attributes_a_score_to_the_commit_that_first_published_it(repo, tmp_path):
    """Provenance has to point at the run that scored the window, not at
    whichever later commit happens to be reachable.
    """
    scores_dir = tmp_path / "recovered"
    backfill.backfill(repo, scores_dir=scores_dir)

    first = subprocess.run(
        ["git", "rev-list", "--max-parents=0", "HEAD"],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()

    got = scores.read_score(
        "baseline", "daily", "shallow", datetime(2026, 8, 7, tzinfo=timezone.utc),
        base_dir=scores_dir,
    )
    assert first[:12] in got.provenance_detail


def test_a_dry_run_writes_nothing(repo, tmp_path):
    scores_dir = tmp_path / "recovered"
    summary = backfill.backfill(repo, scores_dir=scores_dir, dry_run=True)
    assert summary.recovered == 1
    assert not scores_dir.exists() or list(scores_dir.rglob("*.json")) == []


def test_backfill_is_idempotent(repo, tmp_path):
    scores_dir = tmp_path / "recovered"
    first = backfill.backfill(repo, scores_dir=scores_dir)
    second = backfill.backfill(repo, scores_dir=scores_dir)
    assert first.recovered == 1
    assert second.recovered == 0
    assert second.already_present == 1


def test_backfill_refuses_a_shallow_clone(tmp_path):
    """The audit refuses a shallow clone rather than report a clean result it
    did not earn. A backfill reading partial history would silently recover
    part of the record and call it done, which is worse.
    """
    root = tmp_path / "shallow"
    root.mkdir()
    (root / ".git").mkdir()
    (root / ".git" / "shallow").write_text("x", encoding="utf-8")
    with pytest.raises(backfill.ShallowCloneError):
        backfill.backfill(root, scores_dir=tmp_path / "out")


def test_the_backfills_freeze_constant_matches_the_pipelines():
    """The docstring says this constant is asserted against eq.freeze rather
    than imported. This is that assertion.
    """
    from eq import freeze

    assert backfill.T_PLUS_DAYS == freeze.T_PLUS_DAYS


def test_the_backfill_covers_every_registered_forecast_type():
    """A feed missing from this list is a feed whose scores are never
    recovered, silently.
    """
    from eq import publish

    assert set(backfill.MODELS) == set(publish.MODELS)
    assert set(backfill.HORIZONS) == set(publish.HORIZONS)
    assert set(backfill.STRATA) == set(publish.STRATA)
    assert len(backfill.site_payload_paths()) == 8
