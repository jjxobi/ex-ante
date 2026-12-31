# Ex Ante

A publicly scored earthquake rate forecast for New Zealand.

*Ex ante*: before the event. The opposite of how a backtest reasons.

---

## The problem this exists to solve

Every portfolio shows a backtest. Backtests are cheap and unfalsifiable: you fit
a model to historical data, tune it until the number looks good, and publish the
number. Nobody can check whether you tuned until it worked, because the outcome
was already known when you built the model.

This project inverts that. Forecasts are published and independently timestamped
**before** the window they describe begins, then scored in public against the
same statistical tests seismologists use. A reader can clone this repository and
verify for themselves that the prediction predates the outcome.

There is nowhere to hide, which is the entire point.

---

## What this does not do

**It does not predict earthquakes.** Predicting the time, place and magnitude of
an individual earthquake is not currently possible, and nothing here attempts it.

**It forecasts rates, not events.** The output is an expected number of
earthquakes per grid cell per time window. "0.03 events expected in this cell
tomorrow" is not a claim that an earthquake will or will not happen there.

**It is not an early warning system.** GeoNet operates New Zealand's official
hazard monitoring. Nothing here should inform any safety decision.

**It does not cover all of New Zealand.** 41 percent of national seismicity above
threshold is deliberately excluded. See below.

---

## The most important thing on this page

The original design forecast M3.5 and above across the whole New Zealand region.
Measuring completeness region by region showed that would have been invalid.

The Kermadec arc and its offshore extension have a magnitude of completeness
between M2.9 and M4.3 depending on the cell, so more than a quarter of the
original target set sat below the completeness of the ground it stood on. Worse,
that incompleteness is not stable: it measured 3.2, 3.4, 4.3, 2.7 and 3.1 across
2005 to 2025, a swing of 1.6 magnitude units. That rules out the usual argument
that incompleteness cancels between fitting and evaluation.

So the collection region is defined by a completeness rule rather than a
bounding box, and **41 percent of the national event count was cut.**

That cost is the point. A forecast that claims to be checkable has to survive its
own author's scrutiny first. Cutting half the map because the data will not
support a claim there is the strongest single piece of evidence that the
scoreboard can be trusted.

Full reasoning in [DECISIONS.md](DECISIONS.md), section D1.

---

## How it works

```
scheduler (daily)
  |
  +-- ingest      GeoNet catalogue          -> parquet snapshot
  +-- transform   dbt on DuckDB             -> cleaned, tested, filtered
  +-- region      frozen grid and boundary  -> asserted against a hash
  +-- forecast    fit                       -> rate per cell
  +-- publish     commit and timestamp at T minus 2 hours
  +-- score       pyCSEP tests once the window has closed and settled
  +-- record      the score, committed, never recomputed
  +-- render      static JSON for the site, rows plus a running total
  +-- health      fail loudly if the newest forecast is over 48 hours old
```

No database server. Snapshots, forecasts and scores are files, because files in
git are what make the timestamps externally checkable.

### Three rules the whole thing rests on

1. **Forecasts are never backfilled.** A missed window stays permanently
   unforecast and is rendered as a gap. A missing forecast is honest; a late one
   is indistinguishable from fraud to a reader.
2. **History is audited in CI.** A test walks the full git history and asserts
   every forecast's timestamp precedes its window. Commit timestamps alone are
   forgeable, so a GitHub Actions run id is recorded too. A third, Bitcoin
   anchored proof was built and later removed; see [DECISIONS.md](DECISIONS.md)
   section D10 for why.
3. **Scoring reads only committed bytes.** The frozen evaluation catalogue ships
   next to the score, so anyone re-running gets the same number. The score
   itself is committed too, under `scores/`, and is read back rather than
   re-derived: a score that only exists in the run that produced it is a score
   that will be gone tomorrow, which is exactly what happened here for four
   months.

---

## Status

**Running unattended since 2026-08-06.** Phases 1 to 5 are built: the catalogue
pipeline, the baseline and adaptive forecasts, the pyCSEP evaluation harness,
the scheduler, and the public page. Phase 6, ETAS, is not built.

As of 2026-12-27:

| | |
|---|---|
| Forecasts published | 652 |
| Published after their window opened | 0 |
| Windows skipped entirely | 0 |
| Windows scored | 432 |
| Windows that can never be scored | 8 |

### What the scores say

Scored over 95 days and 13 weeks that the models had never seen when they were
fitted:

| Forecast | Expected | Observed | |
|---|---|---|---|
| Shallow, daily | 205.1 | 143 | **43 percent too many** |
| Shallow, weekly | 196.5 | 151 | **30 percent too many** |
| Deep, daily | 111.6 | 112 | within 1 percent |
| Deep, weekly | 106.9 | 108 | within 2 percent |

The shallow over-prediction was **pre-registered**. D14 measured it at about a
third too many (15.2 a week against 11.4) before the first forecast was
published, and it was deliberately left unrepaired. It has now reproduced
out of sample, slightly worse than advertised.

The deep forecast is well calibrated on both horizons. That was not predicted
and is not claimed as a success: it is one result on one stratum.

**Where it fails.** Getting the count right is the easy half. The spatial
consistency test rejects the shallow weekly forecast on 8 of 13 scored weeks,
62 percent against the 5 percent expected of a correctly placed forecast. The
in-sample figure in D13.4b was 46 percent, so it is worse out of sample. The
adaptive model, registered specifically to address the spatial deficiency, is
rejected on 9 of 13. It has not helped.

### A defect this found in itself

For the first four and a half months the scoreboard destroyed its own results.
Every window scored correctly on the one day its T+45 freeze arrived, published
as `SCORED` for 24 hours, and re-rendered as `SCORING_FAILED` permanently after
that, because `build_scoreboard` rebuilt every window from the T+45 catalogue
snapshot and snapshots are gitignored. By 2026-12-27 the published record
reported "scoring failed" for 436 of 652 windows, 432 of which had scored
correctly, and every health check was green because nothing asserted that the
scoreboard contained scores.

The scores were never lost, only overwritten: each was still in the git history
of `site/`. All 432 were recovered by `scripts/backfill_scores.py` and are
marked `provenance: "reconstructed"` to distinguish them from scores produced
live. A score is now a committed artifact under `scores/`, D7's "that score is
not recomputed" is enforced by reading it rather than re-deriving it, and
`eq.health.check_scoring` fails when a window past its freeze has no score.

The 8 windows that can never be scored are an honest dead end, acknowledged in
`scores/unscoreable.json`: no forecast run happened on 2026-10-19 or 2026-10-26,
so the T+45 snapshots those windows needed were never taken, and D7 refuses to
substitute a nearby date.

---

## Repository map

| Path | What it is |
|---|---|
| [DECISIONS.md](DECISIONS.md) | The frozen constitution. Every value fixed before the first forecast, and why. Start here. |
| [docs/phase-1-findings.md](docs/phase-1-findings.md) | What building it taught us, including the defects caught before they shipped. |
| [docs/runbook.md](docs/runbook.md) | How to run it, and what to do when a test fails. |
| [docs/specs/](docs/specs/) | The design specification. |
| [docs/phase-2-preconditions.md](docs/phase-2-preconditions.md) | What must be settled before Phase 2 code exists. |
| [scripts/measurements/](scripts/measurements/) | Regenerates every figure quoted anywhere in the docs. Standard library only. |
| `scores/` | The score of record, one committed file per scored window. `unscoreable.json` acknowledges the windows that can never be scored. |
| [scripts/backfill_scores.py](scripts/backfill_scores.py) | Recovers scores published in the git history of `site/`. One-off, idempotent, and marks what it writes as reconstructed. |
| `src/eq/` | Ingest, parsing, storage, revision diffing, scoring, persistence and rendering. |
| `dbt/` | Models and the data contract tests. |

---

## Reproducing any number

Every figure in the documentation was measured against the live GeoNet service
and is regenerable:

```bash
python scripts/measurements/<script>.py
```

Those scripts use only the Python standard library, deliberately, so a reader can
check the numbers without building an environment first. See
[scripts/measurements/README.md](scripts/measurements/README.md) for what each
one establishes and a suggested reading order.

## Running the pipeline

```bash
python -m venv .venv
python -m pip install -e ".[dev]"

python -m eq.cli snapshot          # pull the catalogue
cd dbt && dbt build --profiles-dir .   # build and test the models
```

Full detail, including what to do when a data contract test fails, is in
[docs/runbook.md](docs/runbook.md). The short version: do not adjust the test
bounds to make it pass.

---

## Data source

GeoNet, which is New Zealand's geological hazard monitoring programme, funded by
the Earthquake Commission and operated by GNS Science. Catalogue data is used
under GeoNet's terms. This project is not affiliated with or endorsed by GeoNet.

---

Built by [Jesse O'Brien](https://jesse-obrien.com).
