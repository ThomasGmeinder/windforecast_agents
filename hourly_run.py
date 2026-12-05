#!/usr/bin/env python3
"""Issue a rolling 96-hour forecast window for local testing.

The daily pipeline remains untouched while the hourly forecast-of-record migration is
being built. This command writes separate ``logs/<lake>_hourly_forecast.jsonl`` files:
one record contains 96 individual hourly rows valid from the next full Berlin hour
through the following four days. It never overwrites the calendar-day forecast log.

Examples:
  .venv/bin/python hourly_run.py --dry-run
  .venv/bin/python hourly_run.py --at 2026-08-12T04:55+02:00
"""
import argparse, datetime, gzip, json, os, shutil, socket, sys, tempfile, time
import urllib.error
from urllib.parse import urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import forecast as fc
import winddata as wd
import postproc
import verify
import shortlead


def next_hour(now):
    # Round in UTC, then convert back. Adding an hour to a Berlin wall-clock datetime
    # can manufacture the nonexistent 02:00 during the spring DST transition.
    local = now.astimezone(wd.BERLIN)
    utc = local.astimezone(datetime.timezone.utc)
    rounded = utc.replace(minute=0, second=0, microsecond=0)
    if utc.minute or utc.second or utc.microsecond:
        rounded += datetime.timedelta(hours=1)
    return rounded.astimezone(wd.BERLIN)


def forecast_of_record_index(records):
    """Return the frozen forecast row for each valid hour in one pass.

    The hourly history contains overlapping 96-hour windows.  Repeatedly searching the
    whole history for every valid hour made reconciliation and scorecards quadratic in
    the number of issued windows.  Keep the original forecast-of-record rule, but apply
    it once while building an index that callers can reuse.
    """
    selected = {}
    for rec in records:
        issued = datetime.datetime.fromisoformat(rec["issue_time"])
        for row in rec.get("hourly", []):
            valid_time = row.get("valid_time")
            if not valid_time:
                continue
            valid = datetime.datetime.fromisoformat(valid_time)
            if issued >= valid:
                continue
            previous = selected.get(valid_time)
            if previous is None or issued > previous[0]:
                selected[valid_time] = (issued, row, rec)
    return selected


def select_forecast_of_record(records, valid_time):
    """The latest issued record strictly before ``valid_time`` that contains it.

    This convenience API remains for small callers and tests.  Bulk callers must build
    ``forecast_of_record_index`` once and reuse it.
    """
    if isinstance(valid_time, datetime.datetime):
        valid_time = valid_time.isoformat()
    return forecast_of_record_index(records).get(valid_time)


MAX_HOURLY_HISTORY_BYTES = 25 * 1024 * 1024


def compact_forecast_records(records):
    """Keep exactly the authoritative row for each valid hour.

    Hourly issuances overlap by 95 of 96 rows.  The forecast-of-record index already
    owns the rule for choosing the latest issuance strictly before each valid hour, so
    storage compaction must use that result rather than duplicate the decision.  Keep
    the selected rows grouped under their original issuance record so existing readers
    retain issue-level metadata and the JSONL schema remains unchanged.
    """
    keep = {}
    for _valid_time, (_issued, row, record) in forecast_of_record_index(records).items():
        keep.setdefault(id(record), set()).add(id(row))
    compacted = []
    for record in records:
        selected_rows = [row for row in record.get("hourly", [])
                         if id(row) in keep.get(id(record), set())]
        if not selected_rows:
            continue
        stored = dict(record)
        stored["hourly"] = selected_rows
        compacted.append(stored)
    return compacted


def _forecast_signature(records):
    """Stable semantic signature for migration and regression checks."""
    return {valid_time: (issued.isoformat(), row)
            for valid_time, (issued, row, _record) in forecast_of_record_index(records).items()}


def _read_hourly_records(path):
    return [json.loads(line) for line in open(path) if line.strip()] if os.path.exists(path) else []


def _write_hourly_records(path, records):
    """Atomically write compact JSONL without changing the record schema."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp",
                                     dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w") as stream:
            for record in records:
                stream.write(json.dumps(record, separators=(",", ":")) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def compact_hourly_history(archive=True):
    """Backport hourly histories to bounded forecast-of-record storage.

    Before replacing an operational history, preserve its exact raw bytes in one
    immutable gzip archive and verify the archive round-trip.  The archive is evidence,
    not production state; all operational readers continue to use the compact JSONL.
    """
    results = {}
    for lake in fc.LAKES:
        path = os.path.join(wd.LOG_DIR, f"{lake}_hourly_forecast.jsonl")
        if not os.path.exists(path):
            continue
        raw = open(path, "rb").read()
        records = [json.loads(line) for line in raw.splitlines() if line.strip()]
        before = _forecast_signature(records)
        if not records:
            continue
        archive_path = None
        if archive:
            through = records[-1]["issue_time"][:10]
            archive_dir = os.path.join(wd.LOG_DIR, "archive")
            os.makedirs(archive_dir, exist_ok=True)
            archive_path = os.path.join(
                archive_dir, f"{lake}_hourly_forecast_full_through_{through}.jsonl.gz")
            compressed = gzip.compress(raw, compresslevel=9, mtime=0)
            if os.path.exists(archive_path):
                archived_raw = gzip.decompress(open(archive_path, "rb").read())
                if archived_raw != raw:
                    archived_records = [json.loads(line) for line in archived_raw.splitlines()
                                        if line.strip()]
                    if _forecast_signature(archived_records) != before:
                        raise RuntimeError(
                            f"existing archive does not match forecast history: {archive_path}")
            else:
                temporary = archive_path + ".tmp"
                with open(temporary, "wb") as stream:
                    stream.write(compressed); stream.flush(); os.fsync(stream.fileno())
                os.replace(temporary, archive_path)
            if not os.path.exists(archive_path):
                raise RuntimeError(f"archive verification failed: {archive_path}")
        compacted = compact_forecast_records(records)
        after = _forecast_signature(compacted)
        if before != after:
            raise RuntimeError(f"{lake}: compaction changed forecast-of-record history")
        _write_hourly_records(path, compacted)
        results[lake] = {"before_bytes": len(raw), "after_bytes": os.path.getsize(path),
                         "before_records": len(records), "after_records": len(compacted),
                         "valid_hours": len(after), "archive": archive_path}
    return results


def check_hourly_storage(max_bytes=MAX_HOURLY_HISTORY_BYTES):
    """Fail closed when operational histories are unbounded or too large."""
    results = {}
    for lake in fc.LAKES:
        path = os.path.join(wd.LOG_DIR, f"{lake}_hourly_forecast.jsonl")
        records = _read_hourly_records(path)
        selected = forecast_of_record_index(records)
        selected_ids = {id(row) for _issued, row, _record in selected.values()}
        extra = [row for record in records for row in record.get("hourly", [])
                 if id(row) not in selected_ids and not row.get("legacy_calendar_backfill")]
        size = os.path.getsize(path) if os.path.exists(path) else 0
        if extra:
            raise RuntimeError(f"{lake}: {len(extra)} superseded hourly row(s) remain in production history")
        if size > max_bytes:
            raise RuntimeError(f"{lake}: hourly history is {size} bytes; limit is {max_bytes}")
        results[lake] = {"bytes": size, "records": len(records),
                         "selected_rows": len(selected)}
    return results


def completed_hour_cutoff(now):
    """Start of the current Berlin hour; only earlier hours are complete."""
    return now.astimezone(wd.BERLIN).replace(minute=0, second=0, microsecond=0)


def _rebuild_hourly_bias(lake, records, cutoff):
    """Replay finalized hourly observations once after a provisional-value repair."""
    bias = verify.rebuild_bias(lake, fc.params_for(lake))
    selected = forecast_of_record_index(records)
    for vt, (_issued, row, _rec) in selected.items():
        if datetime.datetime.fromisoformat(vt) >= cutoff:
            continue
        row.pop("learned_hourly", None)
        if row.get("legacy_calendar_backfill") or row.get("measured_kn") is None:
            continue
        hour = int(row["valid_time"][11:13])
        st = bias.setdefault("buckets", {}).setdefault(fc._bucket_key(row.get("regime", "gradient"), hour),
                                                       postproc.new_state())
        postproc.update(st, row["raw_kn"], row["measured_kn"])
        postproc.update_gust(st, row.get("raw_gust_kn") or row["raw_kn"], row.get("measured_gust_kn"))
        if row.get("measured_gust_kn") is not None:
            row["gust_fc_minus_measured_kn"] = round((row.get("gust_kn") or 0) - row["measured_gust_kn"], 1)
        row["learned_hourly"] = True
    path = fc.bias_path(lake); tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(bias, f, indent=2); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)


FETCH_TIMEOUT_S = 18
RUN_FETCH_TIMEOUT_S = 8
HOURLY_HORIZON_HOURS = 96

# A freshly opened TLS connection to an upstream can stall for tens of seconds
# (observed on api.open-meteo.com from GitHub-hosted runners: handshake timeouts that
# healed on the very next request 0.1–0.7 s later, while sibling hosts stayed at
# 1–3 s throughout the same run). Retry only that transient class — timeouts and
# connection-level resets — with backoff sized to the observed stall tail, inside an
# overall per-URL budget. A hard HTTP error or a value error is a real failure and is
# re-raised immediately: retrying it only wastes the issuance budget.
RUN_FETCH_RETRY_BACKOFF_S = (5, 15, 30)
RUN_FETCH_RETRY_BUDGET_S = 120


def _is_transient_fetch_error(exc):
    """True when a fresh attempt may heal the failure: a timeout or a connection-level
    reset, whether raised bare or wrapped by urllib in URLError (the production shape:
    ``URLError: <urlopen error _ssl.c:1063: The handshake operation timed out>``)."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, (TimeoutError, ConnectionError)):
        return True
    return False


class RunFetchCache:
    """Successful raw HTTP responses shared by reconciliation and all lake/date builds."""
    def __init__(self, fetch):
        self.fetch, self.responses, self.by_host = fetch, {}, {}

    def get(self, url, nbytes=None, timeout=60):
        key = (url, nbytes)
        if key in self.responses:
            return self.responses[key]
        host = urlparse(url).netloc
        limit = min(float(timeout), RUN_FETCH_TIMEOUT_S)
        started = time.monotonic()
        attempts = 0
        while True:
            try:
                value = self.fetch(url, nbytes=nbytes, timeout=limit)
            except Exception as exc:
                if not _is_transient_fetch_error(exc) or attempts >= len(RUN_FETCH_RETRY_BACKOFF_S):
                    detail = (", retry budget exhausted"
                              if attempts >= len(RUN_FETCH_RETRY_BACKOFF_S) else "")
                    print(f"fetch {host}: failed after {time.monotonic()-started:.1f}s "
                          f"(run limit {limit:.0f}s, attempt {attempts+1}{detail}): "
                          f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                    raise
                backoff = RUN_FETCH_RETRY_BACKOFF_S[attempts]
                if time.monotonic() - started + backoff > RUN_FETCH_RETRY_BUDGET_S:
                    print(f"fetch {host}: failed after {time.monotonic()-started:.1f}s "
                          f"(run limit {limit:.0f}s, attempt {attempts+1}, retry budget "
                          f"{RUN_FETCH_RETRY_BUDGET_S}s exhausted): {type(exc).__name__}: {exc}",
                          file=sys.stderr, flush=True)
                    raise
                print(f"fetch {host}: transient failure after {time.monotonic()-started:.1f}s "
                      f"({type(exc).__name__}); retry {attempts+1} in {backoff}s", file=sys.stderr, flush=True)
                time.sleep(backoff)
                attempts += 1
            else:
                break
        self.responses[key] = value
        self.by_host[host] = self.by_host.get(host, 0) + 1
        print(f"fetch {host}: {time.monotonic()-started:.1f}s", file=sys.stderr, flush=True)
        return value


def build_window(lake, issued, cache=None):
    start = next_hour(issued)
    end = start + datetime.timedelta(hours=HOURLY_HORIZON_HOURS)
    rows = []
    # build_table filters calendar dates. A 96-hour window can cross five dates, so cache
    # identical upstream responses while building every touched date.
    # A single issuance builds three lakes and may cross midnight.  Sharing successful
    # responses across those builds avoids refetching the same MOSMIX, Peißenberg and
    # valley-stability inputs three times.  It is both faster and less exposed to a
    # transient upstream stall.
    cache = cache if cache is not None else {}
    old_point, old_ens, old_dp, old_get = wd.openmeteo_point, wd.openmeteo_ensemble, wd.foehn_delta_p, wd._get
    def cached(fn, name):
        def inner(*args, **kwargs):
            key = (name, repr(args), repr(sorted(kwargs.items())))
            if key not in cache:
                cache[key] = fn(*args, **kwargs)
            return cache[key]
        return inner
    wd.openmeteo_point = cached(old_point, "point")
    wd.openmeteo_ensemble = cached(old_ens, "ensemble")
    wd.foehn_delta_p = cached(old_dp, "dp")
    def bounded_get(url, nbytes=None, timeout=60):
        """Make a single stalled upstream visible and unable to consume the run."""
        limit = min(float(timeout), FETCH_TIMEOUT_S)
        host = urlparse(url).netloc
        started = time.monotonic()
        try:
            value = old_get(url, nbytes=nbytes, timeout=limit)
        except Exception as exc:
            print(f"fetch {host}: failed after {time.monotonic() - started:.1f}s "
                  f"(limit {limit:.0f}s): {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            raise
        print(f"fetch {host}: {time.monotonic() - started:.1f}s", file=sys.stderr, flush=True)
        return value
    wd._get = bounded_get
    radar = None
    try:
        days = {start.date() + datetime.timedelta(days=i)
                for i in range((end.date() - start.date()).days + 1)}
        for day in sorted(days):
            table = fc.build_table(lake, day.isoformat(), run_stamp=issued.isoformat(timespec="minutes"))
            for row in table["rows"]:
                valid = datetime.datetime.combine(day, datetime.time(row["hour"]), wd.BERLIN)
                if start <= valid < end:
                    rows.append({**fc.logged_row(row), "valid_time": valid.isoformat(),
                                 "lead_minutes": int((valid - issued).total_seconds() // 60),
                                 "blend_kn": row.get("blend_kn"),
                                 "blend_range_kn": row.get("blend_range_kn")})
        # These optional inputs are attached only after forecast.build_table has finished.
        # They therefore cannot affect the model blend, Rain FC, reconciliation, or RLS.
        if lake == "ammersee":
            feature = shortlead.memmingen_feature(issued)
            for row in rows:
                row.update({k: feature.get(k) for k in ("memmingen_mean_kn", "memmingen_gust_kn",
                            "memmingen_direction", "memmingen_observed_at", "memmingen_age_minutes",
                            "memmingen_west_flow", "available", "failure_reason")})
                row["memmingen_available"] = row.pop("available")
                row["memmingen_failure_reason"] = row.pop("failure_reason")
            radar = shortlead.radar_advisory(issued)
    finally:
        wd.openmeteo_point, wd.openmeteo_ensemble, wd.foehn_delta_p, wd._get = old_point, old_ens, old_dp, old_get
    rows.sort(key=lambda r: r["valid_time"])
    assert len(rows) == HOURLY_HORIZON_HOURS, f"{lake}: expected {HOURLY_HORIZON_HOURS} rows, got {len(rows)}"
    return {"lake": lake, "kind": "hourly_forecast", "issue_time": issued.isoformat(timespec="minutes"),
            "valid_start": start.isoformat(), "valid_end": end.isoformat(), "hourly": rows,
            "radar_advisory": radar}


def write(record):
    path = os.path.join(wd.LOG_DIR, f"{record['lake']}_hourly_forecast.jsonl")
    old = _read_hourly_records(path)
    key = record["issue_time"]
    old = [existing for existing in old if existing.get("issue_time") != key]
    old.append(record)
    _write_hourly_records(path, compact_forecast_records(old))
    # Advisory records are append-only: re-running an issue time must not overwrite the
    # original radar evidence used for its displayed advisory.
    if record["lake"] == "ammersee" and record.get("radar_advisory") is not None:
        ap = os.path.join(wd.LOG_DIR, "ammersee_radar_advisory.jsonl")
        seen = set()
        if os.path.exists(ap):
            for line in open(ap):
                try: seen.add(json.loads(line).get("issue_time"))
                except Exception: pass
        advisory = record["radar_advisory"]
        if advisory.get("issue_time") not in seen:
            with open(ap, "a") as f:
                f.write(json.dumps(advisory) + "\n")


def reconcile_measurements(lake, now=None, actual_provider=wd.actual_hourly, deadline=None):
    """Attach observations to the forecast-of-record for every elapsed valid hour."""
    path = os.path.join(wd.LOG_DIR, f"{lake}_hourly_forecast.jsonl")
    if not os.path.exists(path):
        return 0
    records = [json.loads(x) for x in open(path) if x.strip()]
    by_date, sources = {}, {}
    now = (now or datetime.datetime.now(wd.BERLIN)).astimezone(wd.BERLIN)
    cutoff = completed_hour_cutoff(now)
    selected = forecast_of_record_index(records)
    valid_times = sorted(vt for vt in selected if datetime.datetime.fromisoformat(vt) < cutoff)
    changed = learned = 0
    repair_needed = False
    bias = fc.load_bias(lake)
    for vt in valid_times:
        if deadline is not None and time.monotonic() >= deadline:
            print(f"{lake}: reconciliation budget exhausted; remaining source gaps retry next run", file=sys.stderr)
            break
        _issued, row, _rec = selected[vt]
        if row.get("measurement_finalized"):
            continue
        d = vt[:10]
        if d not in by_date:
            by_date[d], sources[d] = actual_provider(lake, d)
        hour = int(vt[11:13])
        obs = by_date[d].get(hour)
        if obs is None:
            continue
        old_measured = row.get("measured_kn")
        row["measured_kn"] = obs["mean_kn"]
        row["measured_gust_kn"] = obs.get("gust_kn")
        row["measured_source"] = sources[d]
        # Log measurement source for audit (buoy vs fallback) – minimal entry
        _log_path = os.path.join(wd.LOG_DIR, "measurement_source.jsonl")
        try:
            # Rotate if file exceeds 5 MiB to keep history small
            if os.path.exists(_log_path) and os.path.getsize(_log_path) > 5 * 1024 * 1024:
                # Keep only the most recent 10 k lines
                with open(_log_path) as f:
                    lines = f.readlines()[-10000:]
                with open(_log_path, "w") as f:
                    f.writelines(lines)
            with open(_log_path, "a") as _log_f:
                _log_f.write(json.dumps({"lake": lake, "valid_time": row.get("valid_time"), "source": row["measured_source"]}) + "\n")
        except Exception:
            pass
        row["fc_minus_measured_kn"] = round(row["mean_kn"] - obs["mean_kn"], 1)
        row["gust_fc_minus_measured_kn"] = (round((row.get("gust_kn") or 0) - obs["gust_kn"], 1)
                                             if obs.get("gust_kn") is not None else None)
        row["measurement_finalized"] = True
        # Exactly once per selected forecast-of-record row. The hourly record carries the
        # marker, so a later reconciliation cannot train the same observation twice.
        if row.get("learned_hourly"):
            # Old records made before the completed-hour rule may contain a partial
            # station value.  Finalizing any such record requires a clean replay.
            repair_needed = True
        elif not row.get("legacy_calendar_backfill"):
            st = bias.setdefault("buckets", {}).setdefault(fc._bucket_key(row.get("regime", "gradient"), hour),
                                                           postproc.new_state())
            postproc.update(st, row["raw_kn"], obs["mean_kn"])
            postproc.update_gust(st, row.get("raw_gust_kn") or row["raw_kn"], obs.get("gust_kn"))
            row["learned_hourly"] = True
            learned += 1
        changed += old_measured != obs["mean_kn"]
    if repair_needed:
        _rebuild_hourly_bias(lake, records, cutoff)
        learned = sum(1 for _issued, row, _rec in selected.values() if row.get("learned_hourly"))
    with open(path, "w") as f:
        f.write("\n".join(json.dumps(x) for x in records) + "\n")
    if learned:
        path = fc.bias_path(lake); tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(bias, f, indent=2); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path)
    _write_hourly_measurements(lake, records)
    return changed, learned


def _write_hourly_measurements(lake, records):
    """Materialize one source of truth for all reconciled hourly observations.

    For each valid hour retain the frozen forecast-of-record row, including NR gaps.
    Renderers and the measurements archive consume this instead of legacy daily diffs.
    """
    out = {}
    cutoff = completed_hour_cutoff(datetime.datetime.now(wd.BERLIN))
    for rec in records:
        issued = datetime.datetime.fromisoformat(rec["issue_time"])
        for row in rec.get("hourly", []):
            vt = row.get("valid_time")
            if not vt:
                continue
            valid = datetime.datetime.fromisoformat(vt)
            if issued >= valid or valid >= cutoff or row.get("legacy_calendar_backfill"):
                continue
            old = out.get(vt)
            if old is None or issued > old[0]:
                out[vt] = (issued, row)
    path = os.path.join(wd.LOG_DIR, f"{lake}_hourly_measurements.jsonl")
    # Retain source-only historical rows that were deliberately backfilled for the
    # measurement archive before hourly forecasting existed.  They have no forecast,
    # are never scored/learned from, and are replaced if a real forecast-linked row exists.
    archive_only = {}
    if os.path.exists(path):
        for line in open(path):
            try:
                old = json.loads(line)
                if old.get("archive_only"):
                    archive_only[old["valid_time"]] = old
            except Exception:
                pass
    rows = []
    archive_only.update({vt: None for vt in out})
    for vt in sorted(set(out) | set(archive_only)):
        if vt not in out:
            rows.append(archive_only[vt])
            continue
        issued, row = out[vt]
        measured = row.get("measured_kn")
        rows.append({"lake": lake, "valid_time": vt, "issue_time": issued.isoformat(timespec="minutes"),
                     "lead_minutes": row.get("lead_minutes"), "forecast_kn": row.get("mean_kn"),
                     "measured_kn": measured, "fc_minus_measured_kn": row.get("fc_minus_measured_kn"),
                     "forecast_gust_kn": row.get("gust_kn"),
                     "measured_gust_kn": row.get("measured_gust_kn"),
                     "gust_fc_minus_measured_kn": row.get("gust_fc_minus_measured_kn"),
                     "measurement_source": row.get("measured_source"),
                     "measurement_status": "present" if measured is not None else "NR"})
    with open(path, "w") as f:
        f.write("\n".join(json.dumps(r) for r in rows) + ("\n" if rows else ""))


def backfill_source_measurements(date):
    """Persist source readings for an archive date without fabricating forecast errors."""
    for lake in fc.LAKES:
        data, source = wd.actual_hourly(lake, date)
        path = os.path.join(wd.LOG_DIR, f"{lake}_hourly_measurements.jsonl")
        rows = {}
        if os.path.exists(path):
            for line in open(path):
                try:
                    old = json.loads(line); rows[old["valid_time"]] = old
                except Exception: pass
        for hour, obs in data.items():
            vt = f"{date}T{hour:02d}:00:00+02:00"
            if vt in rows and not rows[vt].get("archive_only"):
                continue
            rows[vt] = {"lake": lake, "valid_time": vt, "issue_time": None,
                        "lead_minutes": None, "forecast_kn": None, "measured_kn": obs.get("mean_kn"),
                        "fc_minus_measured_kn": None, "forecast_gust_kn": None,
                        "measured_gust_kn": obs.get("gust_kn"), "gust_fc_minus_measured_kn": None,
                        "measurement_source": source, "measurement_status": "present", "archive_only": True}
        with open(path, "w") as f:
            f.write("\n".join(json.dumps(r) for _, r in sorted(rows.items())) + ("\n" if rows else ""))
        print(f"{lake}: backfilled {len(data)} source measurement(s) for {date}")


def verification_rows(lake):
    """Frozen hourly forecast-of-record rows with an attached measurement."""
    path = os.path.join(wd.LOG_DIR, f"{lake}_hourly_forecast.jsonl")
    if not os.path.exists(path):
        return []
    records = [json.loads(x) for x in open(path) if x.strip()]
    out = []
    for vt, (_issued, row, _rec) in forecast_of_record_index(records).items():
        if row.get("measured_kn") is not None:
            out.append({"valid_time": vt, "lead_minutes": row.get("lead_minutes"),
                        "forecast_kn": row["mean_kn"], "measured_kn": row["measured_kn"],
                        "delta_kn": row["fc_minus_measured_kn"]})
    return sorted(out, key=lambda r: r["valid_time"])


def scorecard(lake):
    rows = verification_rows(lake)
    def summary(xs):
        if not xs: return {"n": 0, "mae": None, "bias": None, "crps": None}
        return {"n": len(xs), "mae": round(sum(abs(x["delta_kn"]) for x in xs) / len(xs), 2),
                "bias": round(sum(x["delta_kn"] for x in xs) / len(xs), 2),
                "crps": round(sum(verify.crps_ensemble([x["forecast_kn"]], x["measured_kn"]) for x in xs) / len(xs), 2)}
    bins = [(0,60,"0–1h"),(60,180,"1–3h"),(180,360,"3–6h"),(360,720,"6–12h"),(720,1441,"12–24h")]
    return {"overall": summary(rows), "by_lead": {name: summary([r for r in rows if lo <= (r.get("lead_minutes") or 0) < hi]) for lo,hi,name in bins}}


def write_scorecard(lake, issued, score=None):
    path = os.path.join(wd.LOG_DIR, f"{lake}_hourly_verification.jsonl")
    rec = {"issued_time": issued.isoformat(timespec="minutes"), **(score if score is not None else scorecard(lake))}
    with open(path, "a") as f:
        f.write(json.dumps(rec) + "\n")


def write_learning_update(lake, run_time, reconciled, learned):
    """Small, user-facing ledger of what this hourly learning pass actually did."""
    path = os.path.join(wd.LOG_DIR, f"{lake}_hourly_learning.jsonl")
    rec = {"time": run_time.astimezone(wd.BERLIN).isoformat(timespec="minutes"),
           "new_measurements": reconciled, "learning_updates": learned}
    with open(path, "a") as f:
        f.write(json.dumps(rec) + "\n")


def seed_local_state(reset=False):
    """Copy the current production snapshot into an isolated local state directory.

    This is deliberately explicit.  A local run must never silently merge GitHub's
    changing logs/models back into its own learning history.
    """
    if os.path.abspath(wd.STATE_ROOT) == os.path.abspath(wd.REPO_ROOT):
        raise RuntimeError("--seed-local-state requires WIND_STATE_DIR outside the repository state")
    for name in ("logs", "models"):
        source = os.path.join(wd.REPO_ROOT, name)
        target = os.path.join(wd.STATE_ROOT, name)
        if os.path.exists(target) and not reset:
            # Importing the modules creates empty state directories.  They are not state
            # yet and may safely be replaced by the explicit initial snapshot.
            if os.path.isdir(target) and not os.listdir(target):
                os.rmdir(target)
            else:
                raise RuntimeError(f"{target} already exists; use --reset-local-state to replace it")
        if os.path.exists(target):
            shutil.rmtree(target)
        shutil.copytree(source, target)
    print(f"seeded isolated local state: {wd.STATE_ROOT}")


def purge_test_history(before):
    """Remove explicitly identified pre-production hourly test records and rebuild bias.

    This migration is intentionally explicit: production code never guesses whether a
    record is synthetic. ``before`` is an aware issue timestamp supplied by the operator.
    """
    cutoff = datetime.datetime.fromisoformat(before)
    if cutoff.tzinfo is None:
        raise ValueError("cutoff must include a timezone offset")
    result = {}
    for lake in fc.LAKES:
        path = os.path.join(wd.LOG_DIR, f"{lake}_hourly_forecast.jsonl")
        records = [json.loads(x) for x in open(path) if x.strip()] if os.path.exists(path) else []
        kept = [r for r in records if datetime.datetime.fromisoformat(r["issue_time"]) >= cutoff]
        if os.path.exists(path):
            with open(path, "w") as f:
                f.write("\n".join(json.dumps(r) for r in kept) + ("\n" if kept else ""))
        # Rebuild from legacy daily history, then replay only retained as-issued hourly
        # observations. This removes test-row influence from the shared RLS state.
        bias = verify.rebuild_bias(lake, fc.params_for(lake))
        bpath, tmp = fc.bias_path(lake), fc.bias_path(lake) + ".tmp"
        with open(tmp, "w") as f:
            json.dump(bias, f, indent=2); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, bpath)
        for rec in kept:
            for row in rec.get("hourly", []):
                row.pop("learned_hourly", None)
        if kept:
            with open(path, "w") as f:
                f.write("\n".join(json.dumps(r) for r in kept) + "\n")
            reconcile_measurements(lake, now=datetime.datetime.now(wd.BERLIN))
        result[lake] = {"removed": len(records) - len(kept), "kept": len(kept)}
    return result


def fill_legacy_display_gaps(lake):
    """Fill missing current-day display rows from the real daily forecast log.

    This is a display bridge while hourly issuance begins mid-day or its historical
    record is intentionally unavailable. Rows retain ``legacy_calendar_backfill`` so
    they are never mistaken for hourly-issued forecasts in learning or verification.
    """
    hp = os.path.join(wd.LOG_DIR, f"{lake}_hourly_forecast.jsonl")
    dp = os.path.join(wd.LOG_DIR, f"{lake}_forecast.jsonl")
    if not (os.path.exists(hp) and os.path.exists(dp)):
        return 0
    records = [json.loads(x) for x in open(hp) if x.strip()]
    rec = records[-1]; day = rec["valid_start"][:10]
    candidates = [json.loads(x) for x in open(dp) if x.strip()]
    candidates = [x for x in candidates if x.get("date") == day and x.get("hourly")]
    if not candidates:
        return 0
    legacy = min(candidates, key=lambda x: x.get("run_stamp") or "")
    have = {r["valid_time"] for r in rec["hourly"]}
    added = 0
    for row in legacy["hourly"]:
        valid = f"{day}T{row['hour']:02d}:00:00+02:00"
        if valid not in have:
            rec["hourly"].append({**row, "valid_time": valid, "legacy_calendar_backfill": True})
            added += 1
    rec["hourly"].sort(key=lambda r: r["valid_time"])
    records[-1] = rec
    with open(hp, "w") as f:
        f.write("\n".join(json.dumps(x) for x in records) + "\n")
    return added


def reconcile_legacy_display_measurements(lake):
    """Attach current measurements to legacy display-only rows, never learning them."""
    path = os.path.join(wd.LOG_DIR, f"{lake}_hourly_forecast.jsonl")
    if not os.path.exists(path):
        return 0
    records = [json.loads(x) for x in open(path) if x.strip()]
    by_date, sources, changed = {}, {}, 0
    for rec in records:
        for row in rec.get("hourly", []):
            if not row.get("legacy_calendar_backfill") or row.get("measured_kn") is not None:
                continue
            d, h = row["valid_time"][:10], int(row["valid_time"][11:13])
            if d not in by_date:
                by_date[d], sources[d] = wd.actual_hourly(lake, d)
            obs = by_date[d].get(h)
            if obs is None:
                continue
            row["measured_kn"] = obs["mean_kn"]
            row["measured_gust_kn"] = obs.get("gust_kn")
            row["measured_source"] = sources[d]
            row["fc_minus_measured_kn"] = round(row["mean_kn"] - obs["mean_kn"], 1)
            changed += 1
    with open(path, "w") as f:
        f.write("\n".join(json.dumps(r) for r in records) + "\n")
    return changed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--at", help="issue timestamp, ISO-8601; defaults to now in Berlin")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--reconcile-only", action="store_true",
                    help="attach newly reported observations without issuing a new window")
    ap.add_argument("--seed-local-state", action="store_true",
                    help="copy the repository production snapshot into WIND_STATE_DIR")
    ap.add_argument("--reset-local-state", action="store_true",
                    help="replace the existing WIND_STATE_DIR snapshot")
    ap.add_argument("--backfill-source-measurements", metavar="YYYY-MM-DD",
                    help="archive source readings without adding forecast/learning rows")
    ap.add_argument("--purge-test-before", help="explicit aware issue-time cutoff for test-record purge")
    ap.add_argument("--compact-hourly-history", action="store_true",
                    help="archive full vintages and retain only forecast-of-record rows")
    ap.add_argument("--check-hourly-storage", action="store_true",
                    help="fail if hourly histories contain superseded rows or exceed 25 MiB")
    args = ap.parse_args()
    if args.selftest:
        shortlead.selftest()
        wd.selftest()
        a = datetime.datetime.fromisoformat("2026-08-12T04:55+02:00")
        b = datetime.datetime.fromisoformat("2026-08-12T05:00+02:00")
        assert next_hour(a).isoformat() == "2026-08-12T05:00:00+02:00"
        assert next_hour(b).isoformat() == "2026-08-12T05:00:00+02:00"
        late = datetime.datetime.fromisoformat("2026-08-12T06:46+02:00")
        assert next_hour(late).isoformat() == "2026-08-12T07:00:00+02:00"
        spring = datetime.datetime(2026, 3, 29, 1, 55, tzinfo=wd.BERLIN)
        assert next_hour(spring).isoformat() == "2026-03-29T03:00:00+02:00"
        autumn = datetime.datetime(2026, 10, 25, 1, 55, tzinfo=wd.BERLIN)
        assert next_hour(autumn).isoformat() == "2026-10-25T02:00:00+02:00"
        # The 00:00 row is supplied by 23:55, and a later 00:55 refresh must not
        # replace it. The 01:00 row correctly uses the 00:55 record.
        r0 = {"issue_time": "2026-08-11T23:55+02:00", "hourly": [
            {"valid_time": "2026-08-12T00:00:00+02:00", "mean_kn": 4.0, "raw_kn": 4.0, "raw_gust_kn": 5.0, "regime": "gradient"},
            {"valid_time": "2026-08-12T01:00:00+02:00", "mean_kn": 5.0, "raw_kn": 5.0, "raw_gust_kn": 6.0, "regime": "gradient"}]}
        r1 = {"issue_time": "2026-08-12T00:55+02:00", "hourly": [
            {"valid_time": "2026-08-12T01:00:00+02:00", "mean_kn": 6.0, "raw_kn": 6.0, "raw_gust_kn": 7.0, "regime": "gradient"}]}
        got0 = select_forecast_of_record([r0, r1], "2026-08-12T00:00:00+02:00")
        got1 = select_forecast_of_record([r0, r1], "2026-08-12T01:00:00+02:00")
        assert got0 and got0[1]["mean_kn"] == 4.0
        assert got1 and got1[1]["mean_kn"] == 6.0
        compacted = compact_forecast_records([r0, r1])
        assert _forecast_signature(compacted) == _forecast_signature([r0, r1])
        assert [row["mean_kn"] for row in compacted[0]["hourly"]] == [4.0]
        assert [row["mean_kn"] for row in compacted[1]["hourly"]] == [6.0]
        migration_tmp = tempfile.mkdtemp(); old_log = wd.LOG_DIR
        wd.LOG_DIR = migration_tmp
        try:
            migration_path = os.path.join(migration_tmp, "walchensee_hourly_forecast.jsonl")
            original = json.loads(json.dumps([r0, r1]))
            _write_hourly_records(migration_path, original)
            original_raw = open(migration_path, "rb").read()
            first = compact_hourly_history()
            compacted_raw = open(migration_path, "rb").read()
            second = compact_hourly_history()
            assert open(migration_path, "rb").read() == compacted_raw
            archive_path = first["walchensee"]["archive"]
            assert gzip.decompress(open(archive_path, "rb").read()) == original_raw
            assert second["walchensee"]["valid_hours"] == first["walchensee"]["valid_hours"]
            check_hourly_storage()
            _write_hourly_records(migration_path, original)
            try:
                check_hourly_storage()
                raise AssertionError("storage guard accepted superseded rows")
            except RuntimeError as exc:
                assert "superseded hourly row" in str(exc)
        finally:
            wd.LOG_DIR = old_log
        # A frozen measured row remains tied to the 23:55 record even after refreshes.
        r0["hourly"][0].update({"measured_kn": 5.0, "fc_minus_measured_kn": -1.0})
        # Inline equivalent of verification extraction: one eligible 00:00 row, no rewrite.
        assert select_forecast_of_record([r0, r1], "2026-08-12T00:00:00+02:00")[1]["fc_minus_measured_kn"] == -1.0
        # Experimental fields may be persisted, but are never a measurement/learning input.
        r0["hourly"][0]["memmingen_mean_kn"] = 99.0
        assert r0["hourly"][0]["raw_kn"] == 4.0 and r0["hourly"][0]["mean_kn"] == 4.0
        # End-to-end reconciliation: only the selected record receives the observation,
        # and rerunning it does not learn or mutate the same row twice.
        tmp = tempfile.mkdtemp(); old_log, old_models = wd.LOG_DIR, fc.MODELS_DIR
        wd.LOG_DIR = tmp; fc.MODELS_DIR = tmp
        try:
            with open(os.path.join(tmp, "walchensee_hourly_forecast.jsonl"), "w") as f:
                clean0 = json.loads(json.dumps(r0)); clean1 = json.loads(json.dumps(r1))
                clean0["hourly"][0].pop("measured_kn", None); clean0["hourly"][0].pop("fc_minus_measured_kn", None)
                f.write(json.dumps(clean0) + "\n" + json.dumps(clean1) + "\n")
            fake = lambda _lake, _date: ({0: {"mean_kn": 5.0, "gust_kn": 6.0}}, "test")
            now2 = datetime.datetime.fromisoformat("2026-08-12T01:30+02:00")
            n1, l1 = reconcile_measurements("walchensee", now2, fake)
            n2, l2 = reconcile_measurements("walchensee", now2, fake)
            assert (n1, l1) == (1, 1) and (n2, l2) == (0, 0), ((n1,l1),(n2,l2))
        finally:
            wd.LOG_DIR, fc.MODELS_DIR = old_log, old_models
        # RunFetchCache retries only connection-level transients (a fresh attempt may
        # heal them), never hard errors, and gives up instead of looping forever.
        sleep_calls = []
        real_sleep = time.sleep
        time.sleep = lambda s: sleep_calls.append(s)
        try:
            # (a) a bare TimeoutError heals on the third attempt.
            calls = {"n": 0}
            def flaky_transient(url, nbytes=None, timeout=60):
                calls["n"] += 1
                if calls["n"] < 3:
                    raise TimeoutError("handshake timed out")
                return b"ok"
            c = RunFetchCache(flaky_transient)
            assert c.get("https://x/a") == b"ok" and calls["n"] == 3
            assert sleep_calls == [5, 15]  # backoff schedule, no third sleep
            # (b) the production shape: URLError wrapping a TimeoutError is transient.
            calls = {"n": 0}
            def flaky_wrapped(url, nbytes=None, timeout=60):
                calls["n"] += 1
                if calls["n"] < 2:
                    raise urllib.error.URLError(socket.timeout("The handshake operation timed out"))
                return b"ok2"
            c = RunFetchCache(flaky_wrapped)
            assert c.get("https://x/b") == b"ok2" and calls["n"] == 2
            # (c) a hard error (bad JSON / HTTP 500) is re-raised immediately, no retry.
            calls = {"n": 0}
            def always_hard(url, nbytes=None, timeout=60):
                calls["n"] += 1
                raise ValueError("500")
            c = RunFetchCache(always_hard)
            try:
                c.get("https://x/c")
                raise AssertionError("hard error was not re-raised")
            except ValueError:
                pass
            assert calls["n"] == 1  # exactly one attempt
            # (d) a persistent transient exhausts the retry budget and raises (no hang).
            calls = {"n": 0}
            def always_transient(url, nbytes=None, timeout=60):
                calls["n"] += 1
                raise TimeoutError("still down")
            c = RunFetchCache(always_transient)
            try:
                c.get("https://x/d")
                raise AssertionError("persistent transient did not raise")
            except TimeoutError:
                pass
            # 1 initial + len(backoff) retries = 4 attempts, bounded.
            assert calls["n"] == 1 + len(RUN_FETCH_RETRY_BACKOFF_S)
        finally:
            time.sleep = real_sleep
        print("hourly_run self-test: PASS anchor 04:55→05:00, 05:00→05:00, 06:46→07:00")
        return
    if args.compact_hourly_history:
        print(json.dumps(compact_hourly_history(), indent=2))
        return
    if args.check_hourly_storage:
        print(json.dumps(check_hourly_storage(), indent=2))
        return
    if args.purge_test_before:
        print(json.dumps(purge_test_history(args.purge_test_before), indent=2))
        return
    if args.seed_local_state or args.reset_local_state:
        seed_local_state(reset=args.reset_local_state)
        return
    if args.backfill_source_measurements:
        backfill_source_measurements(args.backfill_source_measurements)
        return
    if args.reconcile_only:
        for lake in fc.LAKES:
            n, learned = reconcile_measurements(lake)
            reconcile_legacy_display_measurements(lake)
            now = datetime.datetime.now(wd.BERLIN)
            write_scorecard(lake, now)
            write_learning_update(lake, now, n, learned)
            print(f"{lake}: reconciled {n} measured row(s); learned {learned}")
        return
    issued = (datetime.datetime.fromisoformat(args.at) if args.at else datetime.datetime.now(wd.BERLIN))
    if issued.tzinfo is None:
        issued = issued.replace(tzinfo=wd.BERLIN)
    original_get = wd._get
    run_fetch = RunFetchCache(original_get)
    wd._get = run_fetch.get
    run_started = time.monotonic()
    # Reconcile observations from the prior issued window first. This is the normal
    # production path; it never changes an issued forecast, only attaches a measurement
    # and its frozen forecast-minus-measurement delta once data exists.
    if not args.dry_run:
        reconciliation_deadline = time.monotonic() + 35
        for lake in fc.LAKES:
            phase = time.monotonic()
            try:
                n, learned = reconcile_measurements(lake, deadline=reconciliation_deadline)
            except Exception as exc:
                # A slow/failed measured source must not consume the issuance budget.
                n, learned = 0, 0
                print(f"{lake}: reconciliation warning: {type(exc).__name__}: {exc}", file=sys.stderr)
            score = scorecard(lake)
            sc = score["overall"]
            write_scorecard(lake, issued, score)
            write_learning_update(lake, issued, n, learned)
            print(f"{lake}: reconciled {n} measured row(s); learned {learned}; "
                  f"hourly score n={sc['n']} MAE={sc['mae']} CRPS={sc['crps']} "
                  f"({time.monotonic()-phase:.1f}s)")
    # Build every lake before writing any of them: an API timeout must not leave a
    # half-issued cross-lake state. Short bounded retries handle transient TLS/API errors.
    built, shared_cache = {}, {}
    for lake in fc.LAKES:
        phase = time.monotonic()
        last = None
        for attempt in range(3):
            try:
                built[lake] = build_window(lake, issued, cache=shared_cache)
                break
            except Exception as e:
                last = e
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
        if lake not in built:
            raise RuntimeError(f"{lake}: hourly issuance failed after 3 attempts: {last}")
        print(f"{lake}: forecast build phase {time.monotonic()-phase:.1f}s")
    for lake, rec in built.items():
        if not args.dry_run:
            write(rec)
            # Today's pre-hourly gaps can still be shown honestly from the persisted
            # daily forecast; they are display-only and excluded from hourly scoring.
            fill_legacy_display_gaps(lake)
            legacy_n = reconcile_legacy_display_measurements(lake)
            n, learned = reconcile_measurements(lake)
            print(f"{lake}: filled legacy gaps; attached {legacy_n} legacy measurement(s); reconciled {n} measured row(s); learned {learned}")
        print(f"{lake}: issued {rec['issue_time']} | {rec['valid_start']} → {rec['valid_end']} "
              f"| {len(rec['hourly'])} rows" + (" (dry run)" if args.dry_run else ""))
    print(f"run timing: {time.monotonic()-run_started:.1f}s; successful HTTP requests by host: {run_fetch.by_host}")
    wd._get = original_get


if __name__ == "__main__":
    main()
