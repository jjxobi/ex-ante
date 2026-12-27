"""Notices when the daily scheduler has stopped, before a reader has to.

Design spec section 4.7: "Fails if the newest forecast is more than 48 hours
old, opening or updating a GitHub issue." The risk this guards against is
specific and stated there too: GitHub disables a scheduled workflow after
about 60 days of repository inactivity, and the failure mode is silent, which
is fatal for a project whose entire premise is uninterrupted daily operation.
A record that quietly stops accumulating is worse than one that visibly
fails, because nothing about a static site says "this stopped updating
11 months ago" unless something is watching for it.

WHY 48 HOURS, NOT 24. The daily cron publishes ahead of tomorrow's window
(D10, T-2h), so under normal operation the newest forecast is never much more
than a day old. 48 hours gives one full missed run of slack before this
raises an alarm, rather than firing on the first ordinary hiccup (a delayed
run, a transient GitHub Actions outage) the same day it happens.

WHAT THIS MODULE CHECKS. The newest `published_at_utc` across every manifest
this project has ever written, found by walking `eq.paths.FORECASTS_DIR`
rather than trusting any single model, horizon or stratum's own directory:
a scheduler that silently stopped touching one of the eight forecast types
while the other seven kept running is still a partial failure worth
surfacing, so the newest manifest across all of them is what is checked, not
the newest for some assumed-representative one.

WHAT THIS MODULE DOES NOT DO. It does not call the GitHub API itself, open an
issue, or know anything about `gh`. `HealthCheck` carries everything a
workflow step needs to do that (a title, a body, and the machine-readable
fields both are built from) so the GitHub-specific part stays in the
workflow YAML, where GITHUB_TOKEN and the `gh` CLI already live, rather than
being reimplemented against the API in Python.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from eq import freeze, paths, scores

# Design spec 4.7 / this module's docstring above: the alarm threshold.
STALE_AFTER = timedelta(hours=48)

# A stable marker embedded in every issue this module's output produces, so a
# workflow step can find and update its own previously opened issue (by
# searching for this string) instead of opening a new one on every failing
# run.
ISSUE_MARKER = "<!-- eq-health-check -->"

# How many owed windows an issue body lists before it stops. 436 of them was
# the real number on 2026-12-27, and a 436 line issue is read by nobody. The
# count is the alarming part; the list is a sample, with the total beside it.
OWED_SAMPLE_LIMIT = 20


@dataclass(frozen=True)
class HealthCheck:
    """The outcome of one health check.

    `healthy` is the single field a workflow step needs to decide whether to
    fail the job. Everything else is detail carried along so that decision
    is auditable rather than a bare boolean a reader has to trust.
    """

    healthy: bool
    checked_at: datetime
    newest_published_at: datetime | None
    age: timedelta | None
    newest_forecast: dict | None
    reason: str

    def age_hours(self) -> float | None:
        return None if self.age is None else self.age.total_seconds() / 3600.0


def _iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _iter_manifests(directory: Path):
    """Every manifest ever published, in no particular order.

    Walks the directory tree rather than assuming a fixed model/horizon/
    stratum layout, so a health check does not silently miss a forecast type
    that was added, renamed, or misconfigured after this function was
    written.
    """
    if not directory.exists():
        return
    for path in directory.rglob("*.manifest.json"):
        yield path


def newest_publication(directory: Path | None = None) -> tuple[datetime, dict, Path] | None:
    """The most recently published forecast's (published_at, manifest, path),
    across every model, horizon and stratum, or None if nothing has ever been
    published.
    """
    forecasts_dir = paths.FORECASTS_DIR if directory is None else Path(directory)
    best: tuple[datetime, dict, Path] | None = None
    for manifest_path in _iter_manifests(forecasts_dir):
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        published_at = _parse_utc(manifest["published_at_utc"])
        if best is None or published_at > best[0]:
            best = (published_at, manifest, manifest_path)
    return best


def check_health(
    *,
    directory: Path | None = None,
    now: datetime | None = None,
    stale_after: timedelta = STALE_AFTER,
) -> HealthCheck:
    """Fails (returns `healthy=False`) if the newest published forecast is
    older than `stale_after`, or if nothing has ever been published at all.

    An empty record is treated as unhealthy rather than vacuously healthy:
    "no forecasts exist yet" and "forecasts exist but stopped 90 days ago"
    are both states nothing is currently being published, which is exactly
    what this check exists to catch. The one case this deliberately does not
    cover is a brand new repository before its first-ever scheduled run;
    the health workflow is not expected to run until after that run has
    happened at least once.
    """
    reference = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    found = newest_publication(directory)

    if found is None:
        forecasts_dir = paths.FORECASTS_DIR if directory is None else Path(directory)
        return HealthCheck(
            healthy=False,
            checked_at=reference,
            newest_published_at=None,
            age=None,
            newest_forecast=None,
            reason=(
                f"no forecast manifests found under {forecasts_dir}; nothing has "
                f"ever been published"
            ),
        )

    published_at, manifest, manifest_path = found
    age = reference - published_at
    healthy = age <= stale_after

    if healthy:
        reason = (
            f"newest forecast ({manifest.get('model')}/{manifest.get('horizon')}/"
            f"{manifest.get('stratum')}) published {age.total_seconds() / 3600.0:.1f}h "
            f"ago, within the {stale_after.total_seconds() / 3600.0:.0f}h threshold"
        )
    else:
        reason = (
            f"newest forecast ({manifest.get('model')}/{manifest.get('horizon')}/"
            f"{manifest.get('stratum')}, {manifest_path.name}) was published at "
            f"{_iso(published_at)}, {age.total_seconds() / 3600.0:.1f}h ago, "
            f"exceeding the {stale_after.total_seconds() / 3600.0:.0f}h threshold. "
            f"The scheduler may have stopped running."
        )

    return HealthCheck(
        healthy=healthy,
        checked_at=reference,
        newest_published_at=published_at,
        age=age,
        newest_forecast=manifest,
        reason=reason,
    )


# --------------------------------------------------------------------------
# GitHub issue text. Deliberately plain functions returning strings, so a
# workflow step, or a test, can inspect exactly what would be posted without
# either of them calling the GitHub API.
# --------------------------------------------------------------------------

def issue_title(check: HealthCheck) -> str:
    return "Forecast pipeline stalled: newest forecast is stale"


def issue_body(check: HealthCheck) -> str:
    lines = [
        ISSUE_MARKER,
        "The scheduled forecast pipeline health check failed.",
        "",
        f"Checked at: {_iso(check.checked_at)}",
    ]
    if check.newest_published_at is None:
        lines.append("No forecast has ever been published.")
    else:
        lines.append(f"Newest forecast published at: {_iso(check.newest_published_at)}")
        lines.append(f"Age: {check.age_hours():.1f} hours (threshold: {STALE_AFTER.total_seconds() / 3600.0:.0f} hours)")
        if check.newest_forecast is not None:
            lines.append(
                f"Model/horizon/stratum: {check.newest_forecast.get('model')}/"
                f"{check.newest_forecast.get('horizon')}/{check.newest_forecast.get('stratum')}"
            )
    lines.append("")
    lines.append(check.reason)
    lines.append("")
    lines.append(
        "GitHub Actions disables a scheduled workflow after roughly 60 days of "
        "repository inactivity, which is a silent failure mode. Check whether "
        "the `forecast` workflow is still enabled and running, per DECISIONS.md "
        "D10/D11 and the design spec section 4.7."
    )
    return "\n".join(lines)


def to_json(check: HealthCheck) -> dict:
    """A machine-readable summary, for a workflow step to branch on (for
    example whether to open or update an issue) without re-deriving anything
    from the dataclass by hand. Carries the full `issue_title` and
    `issue_body` text too, so the health workflow's shell steps never have to
    reimplement the wording in bash: they read it back out of this JSON.
    """
    return {
        "healthy": check.healthy,
        "checked_at_utc": _iso(check.checked_at),
        "newest_published_at_utc": (
            _iso(check.newest_published_at) if check.newest_published_at else None
        ),
        "age_hours": check.age_hours(),
        "reason": check.reason,
        "issue_title": issue_title(check),
        "issue_body": issue_body(check),
        "issue_marker": ISSUE_MARKER,
    }


# --------------------------------------------------------------------------
# Whether the record is actually being scored
#
# WHY THIS EXISTS, AND WHY THE CHECK ABOVE WAS NOT ENOUGH. Every guard this
# project had was green through four months in which the published record
# reported "scoring failed" for 436 of 652 windows. The freshness check above
# watches how old the newest FORECAST is, and forecasts were being published
# perfectly. The audit verifies timestamps and hashes, which were all correct.
# CI checks the code, and the code did exactly what it said. Nothing anywhere
# asserted that the scoreboard contained any scores, so the only failure that
# mattered was the only one nothing was watching: 737 workflow runs, zero open
# issues, 436 owed evaluations.
#
# D7.2 required this in prose already. "SCORING FAILED: the T+45 date has
# passed but the score could not be produced... The forecast stands; the
# evaluation is owed. This must be visible, not blank." Visible to a reader
# who scrolls far enough past a 60 row cap is not visible. This makes it
# visible to a machine, which is the only kind that was missing.
# --------------------------------------------------------------------------

# Windows that can never be scored, acknowledged in writing.
#
# Two exist: 2026-09-03 and 2026-09-10. Their T+45 snapshot dates were
# 2026-10-19 and 2026-10-26, and no forecast run happened on either of those
# calendar dates: cron jitter put the surrounding runs at 23:58 and 23:55 the
# evening before, so no snapshot carrying either date was ever taken. The
# catalogue as it stood at T+45 for those two windows does not exist anywhere
# and cannot be reconstructed, which means the score cannot be produced now or
# later.
#
# An alarm that can never be cleared is an alarm nobody reads. This repository
# has already solved this exact shape of problem once, in
# tests/expected_skips.txt: pin the known set and fail if the actual set
# differs in EITHER direction. The either-direction half is the useful one.
# Without it this file becomes a place failures get quietly filed.
UNSCOREABLE_FILE = "unscoreable.json"


def unscoreable_path(scores_dir: Path | None = None) -> Path:
    base = paths.SCORES_DIR if scores_dir is None else Path(scores_dir)
    return base / UNSCOREABLE_FILE


def load_unscoreable(scores_dir: Path | None = None) -> dict[tuple, dict]:
    """The acknowledged-unscoreable set, keyed by (model, horizon, stratum,
    window_start_utc). Empty when the file is absent: nothing is acknowledged
    by default, so a missing file can only ever make the check stricter.
    """
    path = unscoreable_path(scores_dir)
    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    return {
        (
            entry["model"],
            entry["horizon"],
            entry["stratum"],
            entry["window_start_utc"],
        ): entry
        for entry in payload.get("windows", [])
    }


@dataclass(frozen=True)
class ScoringCheck:
    """Whether every window old enough to have a score has one.

    `due` counts published windows whose T+45 freeze date has arrived.
    `recorded` is how many of those carry a committed score. `owed` is a capped
    sample of the difference, with `owed_total` carrying the real count so a
    truncated list can never understate the problem. `awaiting_freeze` is the
    healthy remainder: published, closed, and correctly still waiting.
    """

    healthy: bool
    checked_at: datetime
    due: int
    recorded: int
    awaiting_freeze: int
    owed: list[dict]
    owed_total: int
    reason: str

    # Due, unscored, and acknowledged in scores/unscoreable.json as permanently
    # unscoreable. Not counted against the record, because no action could
    # clear it.
    acknowledged_unscoreable: int = 0

    # Acknowledged as unscoreable and yet carrying a score. The list is then
    # wrong, and is understating the record rather than overstating it, which
    # still has to fail: an acknowledgement nobody re-checks is a place to
    # file things.
    wrongly_acknowledged: list[dict] = field(default_factory=list)


def check_scoring(
    *,
    forecasts_dir: Path | None = None,
    scores_dir: Path | None = None,
    now: datetime | None = None,
) -> ScoringCheck:
    """Fails when a published window whose T+45 date has passed has no score.

    Walks the published manifests rather than the rendered site payloads. The
    manifests are what the record claims was forecast, so comparing them
    against the committed scores asks the question directly instead of
    trusting whatever the last render happened to write about itself.
    """
    reference = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    directory = paths.FORECASTS_DIR if forecasts_dir is None else Path(forecasts_dir)

    acknowledged = load_unscoreable(scores_dir)
    seen_acknowledged: set[tuple] = set()

    due = 0
    recorded = 0
    awaiting = 0
    acknowledged_count = 0
    owed: list[dict] = []
    wrongly_acknowledged: list[dict] = []

    for manifest_path in sorted(_iter_manifests(directory)):
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        model = manifest.get("model")
        horizon = manifest.get("horizon")
        stratum = manifest.get("stratum")
        if not (model and horizon and stratum):
            # A manifest that cannot say what it is cannot be matched to a
            # score. Counted as owed rather than skipped: an unidentifiable
            # published forecast is its own defect, and skipping it here would
            # hide it from the only check looking.
            due += 1
            owed.append(
                {
                    "manifest": str(manifest_path),
                    "reason": "manifest is missing model, horizon or stratum",
                }
            )
            continue

        window_start = _parse_utc(manifest["window_start_utc"])
        window_end = _parse_utc(manifest["window_end_utc"])

        # D7.1's "close, not open", reused from eq.freeze rather than
        # re-derived, so this check and the freeze cannot drift about what
        # T+45 means.
        target = freeze.target_snapshot_date(window_end)
        if reference.date() < target:
            awaiting += 1
            continue

        due += 1
        key = (model, horizon, stratum, _iso(window_start))
        is_acknowledged = key in acknowledged
        if is_acknowledged:
            seen_acknowledged.add(key)

        if scores.read_score(
            model, horizon, stratum, window_start, base_dir=scores_dir
        ) is not None:
            recorded += 1
            if is_acknowledged:
                # Listed as permanently unscoreable, and scored anyway. The
                # list is wrong in the direction that understates the record.
                wrongly_acknowledged.append(
                    {
                        "model": model,
                        "horizon": horizon,
                        "stratum": stratum,
                        "window_start_utc": _iso(window_start),
                        "reason": acknowledged[key].get("reason", ""),
                    }
                )
        elif is_acknowledged:
            acknowledged_count += 1
        else:
            owed.append(
                {
                    "model": model,
                    "horizon": horizon,
                    "stratum": stratum,
                    "window_start_utc": _iso(window_start),
                    "window_end_utc": _iso(window_end),
                    "target_snapshot_date": target.isoformat(),
                }
            )

    owed_total = len(owed)
    healthy = owed_total == 0 and not wrongly_acknowledged

    if healthy:
        acknowledged_note = (
            f", and {acknowledged_count} acknowledged in "
            f"{UNSCOREABLE_FILE} as permanently unscoreable"
            if acknowledged_count
            else ""
        )
        reason = (
            f"{recorded} of the {due} window(s) past their T+45 freeze carry a "
            f"committed score{acknowledged_note}; {awaiting} more are published "
            f"and still inside their freeze"
        )
    elif owed_total:
        reason = (
            f"{owed_total} of {due} window(s) past their T+45 freeze have no "
            f"committed score and are not acknowledged in {UNSCOREABLE_FILE}. "
            f"Per DECISIONS.md D7.2 the forecast stands and the evaluation is "
            f"owed. A score produced and then lost is the defect this check "
            f"exists to catch: scores/ is the record, and a window missing "
            f"from it renders as SCORING_FAILED on every future run, because "
            f"the snapshot it would need is gitignored and gone."
        )
    else:
        reason = (
            f"{len(wrongly_acknowledged)} window(s) are listed in "
            f"{UNSCOREABLE_FILE} as permanently unscoreable but carry a score. "
            f"The list is wrong and is understating the record. Remove those "
            f"entries."
        )

    return ScoringCheck(
        healthy=healthy,
        checked_at=reference,
        due=due,
        recorded=recorded,
        awaiting_freeze=awaiting,
        owed=owed[:OWED_SAMPLE_LIMIT],
        owed_total=owed_total,
        reason=reason,
        acknowledged_unscoreable=acknowledged_count,
        wrongly_acknowledged=wrongly_acknowledged,
    )


# --------------------------------------------------------------------------
# Both checks, as one report
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Report:
    """Freshness and scoring together.

    `healthy` is the AND of both. A record being published daily and scored
    never is not a healthy record, and the workflow needs exactly one boolean
    to branch on.
    """

    freshness: HealthCheck
    scoring: ScoringCheck

    @property
    def healthy(self) -> bool:
        return self.freshness.healthy and self.scoring.healthy

    @property
    def reason(self) -> str:
        if self.healthy:
            return f"{self.freshness.reason}; {self.scoring.reason}"
        failures = []
        if not self.freshness.healthy:
            failures.append(f"publication: {self.freshness.reason}")
        if not self.scoring.healthy:
            failures.append(f"scoring: {self.scoring.reason}")
        return "; ".join(failures)


def check_all(
    *,
    directory: Path | None = None,
    forecasts_dir: Path | None = None,
    scores_dir: Path | None = None,
    now: datetime | None = None,
    stale_after: timedelta = STALE_AFTER,
) -> Report:
    """Both health checks.

    `directory` and `forecasts_dir` name the same thing, accepted under both
    so the existing freshness-only callers and tests read unchanged.
    """
    forecasts = directory if forecasts_dir is None else forecasts_dir
    return Report(
        freshness=check_health(directory=forecasts, now=now, stale_after=stale_after),
        scoring=check_scoring(
            forecasts_dir=forecasts, scores_dir=scores_dir, now=now
        ),
    )


def report_issue_title(report: Report) -> str:
    """Named for what actually broke.

    "Pipeline stalled" was the only title this project could produce, and it
    would have been the wrong one for the entire four months the pipeline ran
    flawlessly and scored nothing.
    """
    if not report.scoring.healthy and report.freshness.healthy:
        return "Forecast pipeline is publishing but not scoring"
    if not report.scoring.healthy:
        return "Forecast pipeline stalled, and windows are owed a score"
    return issue_title(report.freshness)


def report_issue_body(report: Report) -> str:
    lines = [
        ISSUE_MARKER,
        "The scheduled forecast pipeline health check failed.",
        "",
        f"Checked at: {_iso(report.scoring.checked_at)}",
        "",
        "Publication: " + ("OK" if report.freshness.healthy else "FAILED"),
        f"  {report.freshness.reason}",
        "",
        "Scoring: " + ("OK" if report.scoring.healthy else "FAILED"),
        f"  {report.scoring.reason}",
    ]
    if report.scoring.owed:
        lines.append("")
        shown = len(report.scoring.owed)
        if shown < report.scoring.owed_total:
            lines.append(f"  First {shown} of {report.scoring.owed_total} owed windows:")
        else:
            lines.append(f"  Owed windows ({report.scoring.owed_total}):")
        for entry in report.scoring.owed:
            if "window_start_utc" in entry:
                lines.append(
                    f"    {entry['window_start_utc'][:10]}  "
                    f"{entry['model']}/{entry['horizon']}/{entry['stratum']}  "
                    f"(T+45 was {entry['target_snapshot_date']})"
                )
            else:
                lines.append(f"    {entry.get('manifest')}: {entry.get('reason')}")
    lines += [
        "",
        "A window with no committed score under scores/ renders as "
        "SCORING_FAILED on every future run, because the T+45 snapshot it "
        "would need lives under the gitignored data/ and exists only on the "
        "runner that pulled it. See DECISIONS.md D7 and D7.2.",
    ]
    return "\n".join(lines)


def report_to_json(report: Report) -> dict:
    """The payload .github/workflows/health.yml consumes.

    That workflow unpacks issue_title, issue_body, issue_marker and reason and
    exits on a missing one, so those four stay at the top level next to
    `healthy`. The two sub-reports travel alongside for whoever reads the
    artifact afterwards.
    """
    return {
        "healthy": report.healthy,
        "checked_at_utc": _iso(report.scoring.checked_at),
        "reason": report.reason,
        "issue_title": report_issue_title(report),
        "issue_body": report_issue_body(report),
        "issue_marker": ISSUE_MARKER,
        "freshness": to_json(report.freshness),
        "scoring": {
            "healthy": report.scoring.healthy,
            "windows_due": report.scoring.due,
            "windows_recorded": report.scoring.recorded,
            "windows_awaiting_freeze": report.scoring.awaiting_freeze,
            "windows_owed": report.scoring.owed_total,
            "windows_acknowledged_unscoreable": report.scoring.acknowledged_unscoreable,
            "wrongly_acknowledged": report.scoring.wrongly_acknowledged,
            "owed_sample": report.scoring.owed,
            "reason": report.scoring.reason,
        },
    }
