"""The score of record, committed so it outlives the run that made it.

WHY THIS MODULE EXISTS. D7 says "that score is not recomputed". Three
separate docstrings in this codebase asserted it, `eq.paths.SITE_DIR`'s
comment claimed the site was regenerated "from already-committed forecasts,
manifests and scores", and `.github/workflows/forecast.yml` described the
render as finding "the window already scored". None of it was true. There was
no committed score. `eq.render.build_scoreboard` rebuilt every window in the
record from scratch on every run by calling `eq.freeze.freeze_window`, which
needs the T+45 catalogue snapshot. Snapshots live under `data/`, which is
gitignored, so a CI runner holds exactly one: the one it pulled that morning.

Every window therefore scored correctly on the single day its T+45 date
arrived, was published as SCORED for 24 hours, and then re-rendered as
SCORING_FAILED forever after. By 2026-12-27 the published record said
"scoring failed" about 436 of 652 windows, 432 of which had scored correctly
and whose numbers were still sitting in the git history of site/.

WHY ONE FILE PER FORECAST TYPE, NOT ONE PER WINDOW. The first version of this
module wrote one file per scored window, copying `eq.publish`'s layout. That
was wrong, and the reason is worth stating so it is not re-introduced.

A forecast is one file per window because the FILE IS THE COMMITMENT: its
commit timestamp is the evidence that the prediction predates the window it
describes, and that evidence has to be per window or it proves nothing. No
such property attaches to a score. Every score is produced 45 days after the
fact, in a batch, by one run, in one commit. The per-window granularity bought
nothing a reader could check, and cost 432 files in a directory that gains
four a day.

So a feed's scores live in one file, keyed by window start, appended to. The
immutability D7 requires is a property of the CONTENT, and this project
already audits content across history: `scripts/audit_history.py` verifies
manifest checksums at every commit that ever touched a forecast. A score that
changed is caught the same way, by reading history, not by counting files.

WHY THE INVARIANT IS RE-CHECKED ON READ. `read_score` rehydrates a real
`eq.score.ScoreResult` rather than handing back a dict, so
`ScoreResult.__post_init__` runs on the way in and D7.1a is enforced against
bytes from disk exactly as it is against a freshly computed score. A stored
entry claiming a conditional test was applicable on a window with no observed
events is refused rather than published, which matters because pyCSEP's
quantile for that case is 1.0, the most passing value there is.

WHY PROVENANCE IS A CLOSED SET. The scores recovered by
`scripts/backfill_scores.py` were not re-scored: they were read back out of
payloads this project published months ago, because the T+45 snapshots they
were computed against no longer exist and cannot be reconstructed. That is a
weaker claim than a live score and a reader is entitled to see which they are
looking at, so it is recorded per entry and the allowed values are fixed here
rather than left to whatever string a caller passes.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

from eq import paths, score
from eq.masked import MaskedCount

# Produced by freezing this window's own T+45 snapshot and scoring against it.
# The strong claim: the number was computed from the catalogue as it stood at
# T+45, and the frozen catalogue shipped in the same commit.
PROVENANCE_SCORED = "scored"

# Recovered from a site payload this project published earlier, because the
# T+45 snapshot it was computed against is gone. The number is the number that
# was published at the time, and the commit it came from is recorded alongside
# it, but it was not recomputed and cannot be.
PROVENANCE_RECONSTRUCTED = "reconstructed"

PROVENANCES = (PROVENANCE_SCORED, PROVENANCE_RECONSTRUCTED)

# The schema version of a stored feed. Bumped only if the shape changes in a
# way a reader of an older file would get wrong; a reader seeing a version it
# does not know refuses rather than guessing.
SCHEMA_VERSION = 1


class ScoreAlreadyRecordedError(RuntimeError):
    """Raised when a write would move a score that has already been recorded.

    D7: the score of record does not move once published. Silently
    overwriting is how the defect this module exists to fix would come back,
    so replacing an existing score takes an explicit `replace=True`.
    """


class UnknownScoreSchemaError(RuntimeError):
    """Raised when a stored feed carries a schema version this code predates."""


@dataclass(frozen=True)
class StoredScore:
    """One window's committed score, as read back from disk.

    `score` is a real `eq.score.ScoreResult`, so every invariant that holds
    for a freshly computed score holds for this one too. `information_gain`
    is None for the benchmark model, which has nothing to gain over, and that
    is deliberately different from 0.0, which would be a measured tie.
    """

    model: str
    horizon: str
    stratum: str
    window_start: datetime
    window_end: datetime
    n_events: int
    score: "score.ScoreResult"
    provenance: str
    target_snapshot_date: date
    information_gain: float | None = None
    provenance_detail: str | None = None
    catalogue_sha256: str | None = None

    # False when this score was recovered from a published payload that never
    # carried eq.score's event accounting (n_out_of_region, n_above_mmax,
    # n_below_mmin). Those three fields on `.score` are then zero as a
    # construction artifact, not as a measurement, and nothing may report them
    # as one. The stored entry says so by writing `accounting: null` rather
    # than three zeros that would read as findings.
    accounting_published: bool = True


def _as_utc_datetime(value: date | datetime) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError(f"{value!r} has no timezone; window boundaries are UTC per D12")
        return value.astimezone(timezone.utc)
    return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)


def _iso(value: datetime) -> str:
    return _as_utc_datetime(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _window_key(window_start: date | datetime) -> str:
    """A window's key inside its feed: its start date.

    The same string `eq.publish.forecast_path` uses as a filename, so a window
    can be looked up in either tree by the same token.
    """
    return _as_utc_datetime(window_start).date().isoformat()


# --------------------------------------------------------------------------
# Where a feed's scores live
# --------------------------------------------------------------------------

def feed_path(
    model: str, horizon: str, stratum: str, *, base_dir: Path | None = None
) -> Path:
    """The file holding every score for one (model, horizon, stratum).

    Eight of these, matching the eight rendered site payloads one to one, so
    the record and the view have the same shape and a reader comparing them
    is comparing like with like.
    """
    base = paths.SCORES_DIR if base_dir is None else Path(base_dir)
    return base / model / horizon / f"{stratum}.json"


def read_feed(
    model: str, horizon: str, stratum: str, *, base_dir: Path | None = None
) -> dict:
    """Every recorded score for one feed, keyed by window start date.

    An absent file is an empty feed, not an error: a forecast type that has
    never had a window clear its freeze has no scores yet, which is ordinary.
    """
    path = feed_path(model, horizon, stratum, base_dir=base_dir)
    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    version = payload.get("schema_version")
    if version != SCHEMA_VERSION:
        raise UnknownScoreSchemaError(
            f"{path} declares schema_version {version!r}, but this code "
            f"understands {SCHEMA_VERSION!r}. Refusing to guess at a shape it "
            f"predates rather than silently misreading published numbers."
        )
    return payload.get("windows", {})


def recorded_windows(
    model: str, horizon: str, stratum: str, *, base_dir: Path | None = None
) -> list[datetime]:
    """Every window start this feed has a score for, earliest first."""
    windows = read_feed(model, horizon, stratum, base_dir=base_dir)
    out = []
    for key in windows:
        try:
            out.append(datetime.fromisoformat(key).replace(tzinfo=timezone.utc))
        except ValueError:
            # Not a date-shaped key, so not a window. Skipped rather than
            # raised, the same discipline as eq.snapshots' dated-only
            # selection, which exists because a stray non-dated name in a
            # globbed directory once won a lexical maximum.
            continue
    return sorted(out)


# --------------------------------------------------------------------------
# Serialising one consistency test
# --------------------------------------------------------------------------

def _test_to_json(test: "score.ConsistencyTestResult") -> dict:
    return {
        "name": test.name,
        "observed_statistic": test.observed_statistic,
        # N's quantile is a (lower, upper) pair and S/M/L's is a scalar.
        # Stored as it is, and restored to a tuple on the way back in, so a
        # round trip does not quietly turn one into the other.
        "quantile": list(test.quantile) if isinstance(test.quantile, tuple) else test.quantile,
        "applicable": test.applicable,
        "conditions_on_observations": test.conditions_on_observations,
    }


def _test_from_json(payload: dict) -> "score.ConsistencyTestResult":
    quantile = payload["quantile"]
    if isinstance(quantile, list):
        quantile = tuple(quantile)
    return score.ConsistencyTestResult(
        payload["name"],
        payload["observed_statistic"],
        quantile,
        applicable=payload["applicable"],
        conditions_on_observations=payload["conditions_on_observations"],
    )


# --------------------------------------------------------------------------
# Serialising one window's entry
# --------------------------------------------------------------------------

def entry_to_json(stored: StoredScore) -> dict:
    """One window, as the object stored under its key.

    The model, horizon, stratum and window start are NOT repeated here: three
    are properties of the file and the fourth is the key. Repeating them per
    entry is how the first version of this module turned 432 scores into 13
    percent duplicated boilerplate.
    """
    result = stored.score
    payload = {
        "window_end_utc": _iso(stored.window_end),
        "target_snapshot_date": stored.target_snapshot_date.isoformat(),
        "n_events": stored.n_events,
        "provenance": stored.provenance,
        "tests": {
            "N": _test_to_json(result.n_test),
            "S": _test_to_json(result.s_test),
            "M": _test_to_json(result.m_test),
            "L": _test_to_json(result.l_test),
        },
        # Both counts carry the frozen grid hash as their mask id. Stored once
        # rather than per count, because compare_counts refuses two counts
        # whose masks differ and an entry able to express that disagreement
        # could only ever express a bug.
        "mask_id": result.expected_count.mask_id,
        "expected_count": result.expected_count.value,
        "observed_count": result.observed_count.value,
        "n_events_used": result.n_events_used,
        # D1's and D13.4's never-silently-dropped counts, or an explicit null
        # when this score came from a payload that never published them. Null
        # rather than zeros: three zeros here would assert that no event fell
        # outside the region, none sat above Mmax and none below Mmin, which
        # are three measurements nobody made.
        "accounting": (
            {
                "n_out_of_region": result.n_out_of_region,
                "n_above_mmax": result.n_above_mmax,
                "n_below_mmin": result.n_below_mmin,
            }
            if stored.accounting_published
            else None
        ),
    }
    if stored.information_gain is not None:
        payload["information_gain"] = stored.information_gain
    if stored.provenance_detail is not None:
        payload["provenance_detail"] = stored.provenance_detail
    if stored.catalogue_sha256 is not None:
        payload["catalogue_sha256"] = stored.catalogue_sha256
    return payload


def entry_from_json(
    entry: dict, *, model: str, horizon: str, stratum: str, window_start: datetime
) -> StoredScore:
    """Rehydrate one window, re-running every invariant on the way in.

    Constructing the real `ScoreResult` is the point: `__post_init__` runs
    here, so D7.1a is checked against bytes read from disk and not only
    against a score just computed in memory.
    """
    accounting = entry.get("accounting")
    accounting_published = accounting is not None
    if accounting is None:
        # Zeros only so ScoreResult can be constructed at all. Unreachable by
        # anything that renders: eq.render reads the tests, the counts and
        # n_events, never these three. `accounting_published` below is what a
        # reader must consult, and the stored entry carries null.
        accounting = {"n_out_of_region": 0, "n_above_mmax": 0, "n_below_mmin": 0}

    mask_id = entry["mask_id"]
    window_end = _parse_utc(entry["window_end_utc"])
    result = score.ScoreResult(
        window_start=window_start,
        window_end=window_end,
        n_test=_test_from_json(entry["tests"]["N"]),
        s_test=_test_from_json(entry["tests"]["S"]),
        m_test=_test_from_json(entry["tests"]["M"]),
        l_test=_test_from_json(entry["tests"]["L"]),
        expected_count=MaskedCount(entry["expected_count"], mask_id),
        observed_count=MaskedCount(entry["observed_count"], mask_id),
        n_events_used=entry["n_events_used"],
        n_out_of_region=accounting["n_out_of_region"],
        n_above_mmax=accounting["n_above_mmax"],
        n_below_mmin=accounting["n_below_mmin"],
    )
    return StoredScore(
        model=model,
        horizon=horizon,
        stratum=stratum,
        window_start=window_start,
        window_end=window_end,
        n_events=entry["n_events"],
        score=result,
        provenance=entry["provenance"],
        target_snapshot_date=date.fromisoformat(entry["target_snapshot_date"]),
        information_gain=entry.get("information_gain"),
        provenance_detail=entry.get("provenance_detail"),
        catalogue_sha256=entry.get("catalogue_sha256"),
        accounting_published=accounting_published,
    )


# --------------------------------------------------------------------------
# Reading and writing
# --------------------------------------------------------------------------

def read_score(
    model: str,
    horizon: str,
    stratum: str,
    window_start: date | datetime,
    *,
    base_dir: Path | None = None,
) -> StoredScore | None:
    """This window's score of record, or None if it has never been scored.

    None is the honest answer for a window that was never scored, and is what
    lets `build_scoreboard` tell "no score yet" from "score exists" without
    either case being an exception.
    """
    windows = read_feed(model, horizon, stratum, base_dir=base_dir)
    entry = windows.get(_window_key(window_start))
    if entry is None:
        return None
    return entry_from_json(
        entry,
        model=model,
        horizon=horizon,
        stratum=stratum,
        window_start=_as_utc_datetime(window_start),
    )


def write_score(
    result: "score.ScoreResult",
    *,
    model: str,
    horizon: str,
    stratum: str,
    n_events: int,
    target_snapshot_date: date,
    provenance: str,
    information_gain: float | None = None,
    provenance_detail: str | None = None,
    catalogue_sha256: str | None = None,
    accounting_published: bool = True,
    replace: bool = False,
    base_dir: Path | None = None,
) -> Path:
    """Record one window's score, refusing to move one already recorded.

    Raises `ScoreAlreadyRecordedError` unless `replace=True`, per D7. The feed
    is rewritten temp-then-replace, matching `eq.anchor.write_manifest` and
    `eq.render.write_site`, so a crashed run never leaves a half-written feed
    where the next render would read it as the record.
    """
    if provenance not in PROVENANCES:
        raise ValueError(
            f"provenance must be one of {PROVENANCES}, got {provenance!r}. The "
            f"set is closed because the difference between a score and a "
            f"recovered score is a claim about evidence, not a label."
        )

    destination = feed_path(model, horizon, stratum, base_dir=base_dir)
    windows = read_feed(model, horizon, stratum, base_dir=base_dir)
    key = _window_key(result.window_start)

    if key in windows and not replace:
        raise ScoreAlreadyRecordedError(
            f"{destination} already holds a score for window {key}. Per "
            f"DECISIONS.md D7 the score of record is not recomputed, so this "
            f"refuses rather than overwriting. Pass replace=True only to "
            f"correct a reconstructed score with a real one."
        )

    stored = StoredScore(
        model=model,
        horizon=horizon,
        stratum=stratum,
        window_start=_as_utc_datetime(result.window_start),
        window_end=_as_utc_datetime(result.window_end),
        n_events=n_events,
        score=result,
        provenance=provenance,
        target_snapshot_date=target_snapshot_date,
        information_gain=information_gain,
        provenance_detail=provenance_detail,
        catalogue_sha256=catalogue_sha256,
        accounting_published=accounting_published,
    )
    windows[key] = entry_to_json(stored)

    payload = {
        "schema_version": SCHEMA_VERSION,
        "model": model,
        "horizon": horizon,
        "stratum": stratum,
        # Sorted by window start, so an append lands as one added block in a
        # diff rather than reshuffling the file and burying what changed.
        "windows": dict(sorted(windows.items())),
    }

    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_path = destination.with_name(destination.name + ".tmp")
    try:
        temp_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        os.replace(temp_path, destination)
    finally:
        if temp_path.exists():
            temp_path.unlink()
    return destination
