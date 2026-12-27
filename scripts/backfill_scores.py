"""Recover the scores this project published and then overwrote.

WHAT HAPPENED. `eq.render.build_scoreboard` rebuilt every window in the record
from its T+45 catalogue snapshot on every run. Snapshots live under the
gitignored `data/`, so a CI runner holds exactly one: the one it pulled that
morning. Every window therefore scored correctly on the single day its T+45
date arrived, was published as SCORED for 24 hours, and re-rendered as
SCORING_FAILED on every run after that. By 2026-12-27 the live record reported
"scoring failed" for 436 of 652 windows.

95 daily windows per forecast type, and 13 weekly ones, had scored correctly.

WHAT THIS DOES. None of those numbers were lost. Each is still in the git
history of `site/`, inside the payload published on the day it scored. This
walks every commit that touched a site payload, oldest first, and writes each
scored window it finds to `scores/` as the score of record it should have been
all along.

WHAT THIS DOES NOT DO. It does not re-score anything, and it cannot: the
snapshots are gone. So every score it writes is marked
`provenance: "reconstructed"` and carries the commit it was read out of. That
is a weaker claim than a live score and the difference is recorded per file
rather than smoothed over.

It also refuses to state what was never published. The renderer emitted the
four tests, the predicted and observed counts and the event total, but never
`eq.score`'s event accounting (`n_out_of_region`, `n_above_mmax`,
`n_below_mmin`). Those are written as an explicit null, not as three zeros
that a reader would be entitled to read as three measurements.

Every recovered score is still checked on the way in. `eq.scores.write_score`
constructs a real `eq.score.ScoreResult`, so D7.1a runs against this data too:
a historical payload claiming an applicable spatial test on a window with no
observed events is refused rather than imported.

Usage:

    python scripts/backfill_scores.py --dry-run
    python scripts/backfill_scores.py
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from eq import paths, score, scores
from eq.masked import MaskedCount

# D7.1: window CLOSE plus 45 days. Stated here rather than imported from
# eq.freeze so this file keeps working if run against an older checkout, and
# asserted against eq.freeze in the tests so the two cannot drift.
T_PLUS_DAYS = 45

MODELS = ("baseline", "adaptive")
HORIZONS = ("daily", "weekly")
STRATA = ("shallow", "deep")


class ShallowCloneError(RuntimeError):
    """Raised when the repository has incomplete history.

    `scripts/audit_history.py` refuses a shallow clone rather than report a
    clean result it did not earn. The same applies more strongly here: a
    backfill over partial history would recover part of the record, write
    nothing for the rest, and exit zero.
    """


@dataclass
class Summary:
    """What a run of this script did."""

    recovered: int = 0
    already_present: int = 0
    commits_read: int = 0
    payloads_read: int = 0
    windows: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# Reading a published payload
# --------------------------------------------------------------------------

def scored_rows(payload: dict) -> list[dict]:
    """Every row in a site payload that reports a real score.

    Reads `state`, never the presence of a `tests` block: `eq.render` only
    ever attaches tests to a SCORED window, and depending on that coupling
    here would make this file quietly wrong if that ever changed.
    """
    out = []
    for rows in (payload.get("scoreboards") or {}).values():
        for row in rows:
            if row.get("state") == "SCORED" and "counts" in row and "tests" in row:
                out.append(row)
    return out


def _test_from_published(published: dict, *, conditional: bool) -> score.ConsistencyTestResult:
    quantile = published.get("quantile")
    if isinstance(quantile, list):
        quantile = tuple(quantile)
    return score.ConsistencyTestResult(
        published["name"],
        published["observed_statistic"],
        quantile,
        applicable=published["status"] == "APPLICABLE",
        conditions_on_observations=conditional,
    )


def result_from_row(row: dict) -> score.ScoreResult:
    """Rebuild a ScoreResult from one published scoreboard row.

    `n_events_used` is taken from `counts.actual`, not from the row's
    `n_events`. They are different numbers and conflating them would break the
    D7.1a check below: `n_events` is every event in the window, while
    `counts.actual` is the count that survived the region, magnitude and
    stratum filters, which is what `eq.score` uses to decide whether the
    conditional tests mean anything.
    """
    counts = row["counts"]
    mask = counts["mask_id"]
    observed = float(counts["actual"])
    return score.ScoreResult(
        window_start=_parse_utc(row["window_start_utc"]),
        window_end=_parse_utc(row["window_end_utc"]),
        n_test=_test_from_published(row["tests"]["N"], conditional=False),
        s_test=_test_from_published(row["tests"]["S"], conditional=True),
        m_test=_test_from_published(row["tests"]["M"], conditional=True),
        l_test=_test_from_published(row["tests"]["L"], conditional=True),
        expected_count=MaskedCount(float(counts["predicted"]), mask),
        observed_count=MaskedCount(observed, mask),
        n_events_used=int(observed),
        # Never published by the renderer. Written as an explicit null by
        # eq.scores when accounting_published is False; these zeros only exist
        # so the dataclass can be constructed.
        n_out_of_region=0,
        n_above_mmax=0,
        n_below_mmin=0,
    )


def record(row: dict, *, commit: str, scores_dir: Path, dry_run: bool = False) -> bool:
    """Write one recovered score. Returns False if one already existed.

    Never replaces. A live score produced from its own T+45 snapshot is a
    stronger claim than a number read back out of a payload, so running this
    twice, or running it after the pipeline has scored something, cannot
    downgrade what is already there.
    """
    window_start = _parse_utc(row["window_start_utc"])
    window_end = _parse_utc(row["window_end_utc"])
    existing = scores.read_score(
        row["model"], row["horizon"], row["stratum"], window_start, base_dir=scores_dir
    )
    if existing is not None:
        return False

    result = result_from_row(row)
    if dry_run:
        # Still constructed above, so a dry run exercises the D7.1a check and
        # reports a payload it would refuse rather than only discovering it on
        # the real run.
        return True

    scores.write_score(
        result,
        model=row["model"],
        horizon=row["horizon"],
        stratum=row["stratum"],
        n_events=row.get("n_events", int(float(row["counts"]["actual"]))),
        target_snapshot_date=(window_end + timedelta(days=T_PLUS_DAYS)).date(),
        provenance=scores.PROVENANCE_RECONSTRUCTED,
        # The SOURCE, not an essay about it. This string lands in 432 files,
        # so the explanation of what "reconstructed" means lives once in
        # eq.scores' module docstring and in README.md, not 432 times here.
        provenance_detail=(
            f"site/{row['model']}/{row['horizon']}/{row['stratum']}.json@{commit}"
        ),
        accounting_published=False,
        base_dir=scores_dir,
    )
    return True


# --------------------------------------------------------------------------
# Walking the repository
# --------------------------------------------------------------------------

def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    )
    return done.stdout


def _parse_utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _assert_full_history(repo: Path) -> None:
    if (repo / ".git" / "shallow").exists():
        raise ShallowCloneError(
            f"{repo} is a shallow clone. A backfill over partial history would "
            f"recover part of the record, write nothing for the rest, and exit "
            f"zero. Clone with full history (fetch-depth: 0) and run again."
        )


def site_payload_paths() -> list[str]:
    return [
        f"site/{model}/{horizon}/{stratum}.json"
        for model in MODELS
        for horizon in HORIZONS
        for stratum in STRATA
    ]


def backfill(
    repo: Path,
    *,
    scores_dir: Path | None = None,
    dry_run: bool = False,
) -> Summary:
    """Recover every score any commit ever published, oldest commit first.

    Oldest first is what attributes each window to the run that actually
    scored it. A window appears SCORED in exactly one commit (the day its T+45
    date arrived) and SCORING_FAILED in every commit after, so taking the
    first sighting also means `record` never has to choose between two
    candidate provenances.
    """
    repo = Path(repo)
    _assert_full_history(repo)
    summary = Summary()

    for relative in site_payload_paths():
        # --reverse so the earliest commit touching this payload comes first.
        revisions = _git(
            repo, "log", "--reverse", "--format=%H", "--", relative
        ).split()
        summary.commits_read += len(revisions)

        for commit in revisions:
            try:
                raw = _git(repo, "show", f"{commit}:{relative}")
            except subprocess.CalledProcessError:
                # The payload did not exist at this commit. Not an error: the
                # eight feeds were not all introduced together.
                continue
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                continue
            summary.payloads_read += 1

            for row in scored_rows(payload):
                if record(row, commit=commit[:12], scores_dir=scores_dir, dry_run=dry_run):
                    summary.recovered += 1
                    summary.windows.append(
                        f"{row['model']}/{row['horizon']}/{row['stratum']} "
                        f"{row['window_start_utc'][:10]}"
                    )
                else:
                    summary.already_present += 1

    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="backfill_scores",
        description=(
            "Recover scores published in the git history of site/ and write "
            "them to scores/ as reconstructed scores of record."
        ),
    )
    parser.add_argument(
        "--repo", default=None, help="defaults to this repository's own root"
    )
    parser.add_argument(
        "--scores-dir", default=None, help="defaults to the repository's scores/"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would be recovered, and write nothing",
    )
    args = parser.parse_args(argv)

    repo = Path(args.repo) if args.repo else paths.REPO_ROOT
    scores_dir = Path(args.scores_dir) if args.scores_dir else None

    summary = backfill(repo, scores_dir=scores_dir, dry_run=args.dry_run)

    print(f"commits examined:    {summary.commits_read}")
    print(f"payloads read:       {summary.payloads_read}")
    print(f"scores recovered:    {summary.recovered}")
    print(f"already present:     {summary.already_present}")
    if args.dry_run:
        print("\ndry run: nothing was written")
    for window in summary.windows[:20]:
        print(f"  {window}")
    if len(summary.windows) > 20:
        print(f"  ... and {len(summary.windows) - 20} more")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
