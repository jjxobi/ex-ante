"""A scoring failure has to be loud, because for four months it was silent.

Every guard this project had was green while the published record reported
"scoring failed" for 436 of 652 windows. The freshness check watched how old
the newest forecast was. The audit verified timestamps and hashes. CI checked
the code. Nothing anywhere asserted that the scoreboard contained scores, so
the one failure that mattered was the one nothing was looking for.

737 workflow runs, zero open issues, 436 owed evaluations.

D7.2 already required this in prose: "The forecast stands; the evaluation is
owed. This must be visible, not blank." These tests make it visible to a
machine rather than to a reader who happens to scroll far enough.
"""

import json
from datetime import datetime, timedelta, timezone

from eq import health, scores

from test_scores import _result  # the same shaped ScoreResult the score tests use


def _manifest(tmp_path, model, horizon, stratum, window_start, *, lead_hours=22.0):
    """One published manifest on disk, with only the fields a health check
    reads. Deliberately not built through eq.anchor: this is about what the
    check does with a record, not about how a manifest is produced.
    """
    window_end = window_start + (timedelta(days=7) if horizon == "weekly" else timedelta(days=1))
    directory = tmp_path / "forecasts" / model / horizon / stratum
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "model": model,
        "horizon": horizon,
        "stratum": stratum,
        "window_start_utc": window_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window_end_utc": window_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "published_at_utc": (
            window_start - timedelta(hours=lead_hours)
        ).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sha256": "f" * 64,
        "anchors": {"commit": {"sha": "a" * 40}, "ci_run": {"present": False}},
    }
    path = directory / f"{window_start.date().isoformat()}.manifest.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _record_score(tmp_path, model, horizon, stratum, window_start):
    result = _result()
    object.__setattr__(result, "window_start", window_start)
    object.__setattr__(
        result,
        "window_end",
        window_start + (timedelta(days=7) if horizon == "weekly" else timedelta(days=1)),
    )
    scores.write_score(
        result,
        model=model, horizon=horizon, stratum=stratum, n_events=3,
        target_snapshot_date=(window_start + timedelta(days=46)).date(),
        provenance=scores.PROVENANCE_SCORED,
        base_dir=tmp_path / "scores",
    )


# --------------------------------------------------------------------------
# What the check owes
# --------------------------------------------------------------------------

def test_a_due_window_with_a_recorded_score_is_healthy(tmp_path):
    window = datetime(2026, 8, 7, tzinfo=timezone.utc)
    _manifest(tmp_path, "baseline", "daily", "shallow", window)
    _record_score(tmp_path, "baseline", "daily", "shallow", window)

    check = health.check_scoring(
        forecasts_dir=tmp_path / "forecasts",
        scores_dir=tmp_path / "scores",
        now=datetime(2026, 12, 27, tzinfo=timezone.utc),
    )
    assert check.healthy is True
    assert check.owed == []
    assert check.due == 1
    assert check.recorded == 1


def test_a_due_window_with_no_recorded_score_is_unhealthy(tmp_path):
    """The exact defect. The window closed on 2026-08-08, its T+45 date was
    2026-09-22, and by December there is still no score for it.
    """
    window = datetime(2026, 8, 7, tzinfo=timezone.utc)
    _manifest(tmp_path, "baseline", "daily", "shallow", window)

    check = health.check_scoring(
        forecasts_dir=tmp_path / "forecasts",
        scores_dir=tmp_path / "scores",
        now=datetime(2026, 12, 27, tzinfo=timezone.utc),
    )
    assert check.healthy is False
    assert check.due == 1
    assert check.recorded == 0
    assert len(check.owed) == 1
    assert check.owed[0]["window_start_utc"] == "2026-08-07T00:00:00Z"
    assert check.owed[0]["model"] == "baseline"


def test_a_window_whose_freeze_date_has_not_arrived_is_not_owed_a_score(tmp_path):
    """Waiting 45 days is the design, not a failure. A window still inside its
    freeze window must not count against the record.
    """
    window = datetime(2026, 12, 20, tzinfo=timezone.utc)
    _manifest(tmp_path, "baseline", "daily", "shallow", window)

    check = health.check_scoring(
        forecasts_dir=tmp_path / "forecasts",
        scores_dir=tmp_path / "scores",
        now=datetime(2026, 12, 27, tzinfo=timezone.utc),
    )
    assert check.healthy is True
    assert check.due == 0
    assert check.owed == []
    assert check.awaiting_freeze == 1


def test_the_freeze_boundary_is_the_day_the_snapshot_is_due(tmp_path):
    """Window closes 2026-08-08, so T+45 is 2026-09-22. On 2026-09-21 nothing
    is owed; on 2026-09-22 a score is.
    """
    window = datetime(2026, 8, 7, tzinfo=timezone.utc)
    _manifest(tmp_path, "baseline", "daily", "shallow", window)

    day_before = health.check_scoring(
        forecasts_dir=tmp_path / "forecasts", scores_dir=tmp_path / "scores",
        now=datetime(2026, 9, 21, tzinfo=timezone.utc),
    )
    assert day_before.due == 0

    on_the_day = health.check_scoring(
        forecasts_dir=tmp_path / "forecasts", scores_dir=tmp_path / "scores",
        now=datetime(2026, 9, 22, tzinfo=timezone.utc),
    )
    assert on_the_day.due == 1
    assert on_the_day.healthy is False


def test_every_forecast_type_is_checked_not_just_one(tmp_path):
    """A scheduler that silently stopped scoring one of the eight forecast
    types while the other seven kept working is a partial failure, and the
    freshness check above already takes this position about publication.
    """
    window = datetime(2026, 8, 7, tzinfo=timezone.utc)
    for model in ("baseline", "adaptive"):
        for stratum in ("shallow", "deep"):
            _manifest(tmp_path, model, "daily", stratum, window)
            if not (model == "adaptive" and stratum == "deep"):
                _record_score(tmp_path, model, "daily", stratum, window)

    check = health.check_scoring(
        forecasts_dir=tmp_path / "forecasts", scores_dir=tmp_path / "scores",
        now=datetime(2026, 12, 27, tzinfo=timezone.utc),
    )
    assert check.due == 4
    assert check.recorded == 3
    assert len(check.owed) == 1
    assert check.owed[0]["model"] == "adaptive"
    assert check.owed[0]["stratum"] == "deep"


def test_an_empty_record_owes_nothing(tmp_path):
    (tmp_path / "forecasts").mkdir()
    check = health.check_scoring(
        forecasts_dir=tmp_path / "forecasts", scores_dir=tmp_path / "scores",
        now=datetime(2026, 12, 27, tzinfo=timezone.utc),
    )
    assert check.healthy is True
    assert check.due == 0


def test_the_owed_list_is_capped_but_says_how_many_it_is_hiding(tmp_path):
    """436 owed windows must not produce a 436 line issue body. The count is
    the alarming part; the list is a sample.
    """
    for day in range(1, 40):
        window = datetime(2026, 8, day % 28 + 1, tzinfo=timezone.utc) + timedelta(days=day)
        _manifest(tmp_path, "baseline", "daily", "shallow", window)

    check = health.check_scoring(
        forecasts_dir=tmp_path / "forecasts", scores_dir=tmp_path / "scores",
        now=datetime(2027, 6, 1, tzinfo=timezone.utc),
    )
    assert check.due > health.OWED_SAMPLE_LIMIT
    assert len(check.owed) == health.OWED_SAMPLE_LIMIT
    assert check.owed_total == check.due


# --------------------------------------------------------------------------
# The combined report the workflow actually consumes
# --------------------------------------------------------------------------

def test_a_scoring_failure_makes_the_whole_report_unhealthy(tmp_path):
    window = datetime(2026, 8, 7, tzinfo=timezone.utc)
    _manifest(tmp_path, "baseline", "daily", "shallow", window, lead_hours=22.0)

    report = health.check_all(
        forecasts_dir=tmp_path / "forecasts",
        scores_dir=tmp_path / "scores",
        # T+45 runs from window CLOSE (2026-08-08), per D7.1, so the freeze
        # date is 2026-09-22 and not 45 days after the window opened.
        now=datetime(2026, 8, 7, tzinfo=timezone.utc) + timedelta(days=46),
    )
    assert report.healthy is False
    assert report.freshness.healthy is False or report.scoring.healthy is False
    assert report.scoring.healthy is False


def test_the_report_json_keeps_every_field_the_workflow_reads(tmp_path):
    """health.yml unpacks exactly these four and exits on a missing one.

    Changing the shape of this payload breaks the alarm silently, which is the
    same class of failure the alarm exists to catch.
    """
    window = datetime(2026, 8, 7, tzinfo=timezone.utc)
    _manifest(tmp_path, "baseline", "daily", "shallow", window)
    _record_score(tmp_path, "baseline", "daily", "shallow", window)

    report = health.check_all(
        forecasts_dir=tmp_path / "forecasts",
        scores_dir=tmp_path / "scores",
        now=datetime(2026, 12, 27, tzinfo=timezone.utc),
    )
    payload = health.report_to_json(report)
    for field in ("issue_title", "issue_body", "issue_marker", "reason", "healthy"):
        assert field in payload
    assert payload["issue_marker"] == health.ISSUE_MARKER
    assert "freshness" in payload
    assert "scoring" in payload


def test_the_issue_body_names_the_owed_windows(tmp_path):
    window = datetime(2026, 8, 7, tzinfo=timezone.utc)
    _manifest(tmp_path, "baseline", "daily", "shallow", window)

    report = health.check_all(
        forecasts_dir=tmp_path / "forecasts",
        scores_dir=tmp_path / "scores",
        now=datetime(2026, 12, 27, tzinfo=timezone.utc),
    )
    body = health.report_to_json(report)["issue_body"]
    assert "2026-08-07" in body
    assert health.ISSUE_MARKER in body


def test_a_healthy_record_still_produces_a_usable_marker_and_reason(tmp_path):
    """The workflow reads issue_marker and reason on the HEALTHY path too, to
    find and close a previously open issue.
    """
    window = datetime(2026, 12, 26, tzinfo=timezone.utc)
    _manifest(tmp_path, "baseline", "daily", "shallow", window)

    report = health.check_all(
        forecasts_dir=tmp_path / "forecasts",
        scores_dir=tmp_path / "scores",
        now=datetime(2026, 12, 27, tzinfo=timezone.utc),
    )
    payload = health.report_to_json(report)
    assert payload["healthy"] is True
    assert payload["issue_marker"] == health.ISSUE_MARKER
    assert payload["reason"]


# --------------------------------------------------------------------------
# Acknowledged permanent failures
#
# Two windows, 2026-09-03 and 2026-09-10, can never be scored. Their T+45
# snapshot dates were 2026-10-19 and 2026-10-26, and on both of those calendar
# dates no forecast run happened at all: cron jitter put the surrounding runs
# at 23:58 and 23:55 the evening before, so no snapshot carrying either date
# was ever taken. The catalogue as it stood at T+45 for those two windows does
# not exist anywhere and cannot be reconstructed.
#
# An alarm that can never be cleared is an alarm nobody reads. This repository
# already solved this exact shape of problem once, in tests/expected_skips.txt:
# pin the known set, and fail if the actual set differs in EITHER direction.
# --------------------------------------------------------------------------

def _acknowledge(tmp_path, model, horizon, stratum, window_start, target):
    path = tmp_path / "scores" / "unscoreable.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"windows": []}
    existing["windows"].append(
        {
            "model": model,
            "horizon": horizon,
            "stratum": stratum,
            "window_start_utc": window_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "target_snapshot_date": target,
            "reason": "no forecast run occurred on the T+45 date, so no snapshot carries it",
        }
    )
    path.write_text(json.dumps(existing), encoding="utf-8")
    return path


def test_an_acknowledged_unscoreable_window_does_not_raise_the_alarm(tmp_path):
    window = datetime(2026, 9, 3, tzinfo=timezone.utc)
    _manifest(tmp_path, "baseline", "daily", "shallow", window)
    _acknowledge(tmp_path, "baseline", "daily", "shallow", window, "2026-10-19")

    check = health.check_scoring(
        forecasts_dir=tmp_path / "forecasts", scores_dir=tmp_path / "scores",
        now=datetime(2026, 12, 27, tzinfo=timezone.utc),
    )
    assert check.healthy is True
    assert check.owed == []
    assert check.acknowledged_unscoreable == 1


def test_an_unacknowledged_failure_still_raises_the_alarm(tmp_path):
    """Acknowledging one window must not silence the next one."""
    acknowledged = datetime(2026, 9, 3, tzinfo=timezone.utc)
    surprise = datetime(2026, 9, 4, tzinfo=timezone.utc)
    _manifest(tmp_path, "baseline", "daily", "shallow", acknowledged)
    _manifest(tmp_path, "baseline", "daily", "shallow", surprise)
    _acknowledge(tmp_path, "baseline", "daily", "shallow", acknowledged, "2026-10-19")

    check = health.check_scoring(
        forecasts_dir=tmp_path / "forecasts", scores_dir=tmp_path / "scores",
        now=datetime(2026, 12, 27, tzinfo=timezone.utc),
    )
    assert check.healthy is False
    assert len(check.owed) == 1
    assert check.owed[0]["window_start_utc"].startswith("2026-09-04")


def test_an_acknowledged_window_that_turns_out_to_be_scoreable_is_also_a_failure(tmp_path):
    """The either-direction half, which is the useful one.

    If a window listed as permanently unscoreable acquires a score, the list is
    wrong and is claiming the record is less complete than it is. Left
    unchecked, the list becomes a place things get quietly filed.
    """
    window = datetime(2026, 9, 3, tzinfo=timezone.utc)
    _manifest(tmp_path, "baseline", "daily", "shallow", window)
    _acknowledge(tmp_path, "baseline", "daily", "shallow", window, "2026-10-19")
    _record_score(tmp_path, "baseline", "daily", "shallow", window)

    check = health.check_scoring(
        forecasts_dir=tmp_path / "forecasts", scores_dir=tmp_path / "scores",
        now=datetime(2026, 12, 27, tzinfo=timezone.utc),
    )
    assert check.healthy is False
    assert len(check.wrongly_acknowledged) == 1
    assert "2026-09-03" in check.wrongly_acknowledged[0]["window_start_utc"]


def test_no_acknowledgement_file_means_nothing_is_acknowledged(tmp_path):
    window = datetime(2026, 9, 3, tzinfo=timezone.utc)
    _manifest(tmp_path, "baseline", "daily", "shallow", window)

    check = health.check_scoring(
        forecasts_dir=tmp_path / "forecasts", scores_dir=tmp_path / "scores",
        now=datetime(2026, 12, 27, tzinfo=timezone.utc),
    )
    assert check.healthy is False
    assert check.acknowledged_unscoreable == 0


def test_the_repository_acknowledgement_file_is_valid_and_explains_itself():
    """The real file, checked. Every entry needs a reason a reader can audit,
    not just a window id.
    """
    path = health.unscoreable_path()
    if not path.exists():
        return
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(payload.get("windows"), list)
    for entry in payload["windows"]:
        for field in ("model", "horizon", "stratum", "window_start_utc",
                      "target_snapshot_date", "reason"):
            assert field in entry, f"{entry} is missing {field}"
        assert len(entry["reason"]) > 30, "a reason has to actually explain"
