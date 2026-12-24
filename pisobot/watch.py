"""Single-process rental scheduler and Telegram long-polling service."""
import argparse
import contextlib
import datetime as dt
import json
import logging
import os
import queue
import random
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from requests import RequestException

from . import (archive, cache, config, d1, facts, main as pipeline, metrics as app_metrics, net, signals, sweep, telegram,
               timing, users, waf)

log = logging.getLogger(__name__)
LONDON = ZoneInfo("Europe/London")


def interval_minutes(now=None):
    """Adaptive UK watch cadence: faster during Mon-Sat agent upload hours (08:00-19:00),
    gentler overnight (23:00-07:00), keeping daily portal load nearly neutral."""
    base = float(config.WATCH_INTERVAL_MIN)
    moment = now or dt.datetime.now(LONDON)
    if moment.tzinfo is not None:
        moment = moment.astimezone(LONDON)
    if moment.hour >= 23 or moment.hour < 7:
        offpeak = getattr(config, "WATCH_OFFPEAK_INTERVAL_MIN", None)
        return float(offpeak) if offpeak is not None else min(30.0, round(base * 1.6, 2))
    if moment.weekday() < 6 and 8 <= moment.hour < 19:
        peak = getattr(config, "WATCH_PEAK_INTERVAL_MIN", None)
        return float(peak) if peak is not None else max(8.0, round(base * 2 / 3, 2))
    return base


def _meta(name):
    rows = d1.query("SELECT value FROM meta WHERE name = ?", name)
    return rows[0]["value"] if rows else None


def _put_meta(name, value):
    d1.query("INSERT INTO meta (name, value) VALUES (?, ?) "
             "ON CONFLICT(name) DO UPDATE SET value = excluded.value", name, str(value))


class Watcher:
    def __init__(self, sources=None, verbose=False):
        self.sources = sources if sources is not None else config.WATCH_SOURCES.split(",")
        if not self.sources or any(name not in pipeline.SOURCES for name in self.sources):
            raise ValueError("WATCH_SOURCES must contain registered rental sources")
        if any(name not in pipeline.LOCAL_RENTAL_SOURCES for name in self.sources):
            raise ValueError("VPS watch supports " + ", ".join(pipeline.LOCAL_RENTAL_SOURCES) + " only")
        if config.WATCH_INTERVAL_MIN <= 0 or config.WATCH_FAILURE_LIMIT < 1:
            raise ValueError("Watch interval and failure limit must be positive")
        if any(v is not None and v <= 0
               for v in (config.WATCH_PEAK_INTERVAL_MIN, config.WATCH_OFFPEAK_INTERVAL_MIN)):
            raise ValueError("Adaptive watch intervals must be positive when set")
        self.verbose = verbose
        self.pending = queue.Queue(maxsize=1)
        self.guard = threading.Lock()
        self.running = False
        self._metrics_writer = app_metrics.Writer()
        self._facts_proc = None       # the supervised post-alert facts step (a child process), if one is running
        self._facts_started = 0.0
        self._radar_sources = []
        self._budgets = {}

    def request_run(self, kind, chat_id=None):
        """chat_id: who asked for a report; None is the owner. Scans always cover everyone."""
        if kind not in ("rentals", "report"):
            raise ValueError("Unknown run kind")
        with self.guard:
            if self.running or not self.pending.empty():
                return False
            self.pending.put_nowait((kind, chat_id))
            return True

    def cycle(self, kind="rentals", stop_event=None, dry_run=False, chat_id=None):
        self.reap_facts()
        started_at = time.time()
        started = time.monotonic()
        source_stats = {}
        user_stats = {}
        success = False
        try:
            result = self._cycle(kind, stop_event, dry_run, chat_id, source_stats, user_stats)
            success = True
            return result
        finally:
            self.reap_facts()
            try:
                self._metrics_writer.record_cycle(
                    started_at, time.monotonic() - started, success,
                    source_stats, user_stats, waf.metrics_snapshot(),
                )
            except Exception as ex:  # metrics must never fail a rental cycle
                log.error("Metrics write failed (%s)", type(ex).__name__)

    def _cycle(self, kind, stop_event, dry_run, chat_id, source_stats, user_stats):
        """Share identical portal searches, then apply each person's criteria and delivery."""
        people = users.everyone()
        report_chat = str(chat_id) if chat_id is not None else people[0].chat_id
        totals, errors, stage_failures = {"matches": 0, "complete": True, "people": {}, "degraded": 0}, [], []

        def add_stage(entry):
            if entry and entry not in stage_failures:
                stage_failures.append(entry)

        def add_person_metrics(metric_user, result):
            flats = result.get("flat_metrics") or {}
            metric_user["districts"] = flats.get("districts", {})
            metric_user["rents"] = flats.get("rents", [])
            metric_user["new"] = int(flats.get("new", 0))
            metric_user["funnel"] = result.get("funnel") or {}

        alert_budgets = {p.chat_id: pipeline.new_alert_budget() for p in people}
        self._budgets = alert_budgets
        with pipeline.locked(), waf.cycle():
            for params, group in users.search_groups(people):
                if stop_event is not None and stop_event.is_set():
                    raise InterruptedError("PisoBot is stopping")
                for source in self.sources:
                    # Fast portals are re-searched every cycle; slow-changing sources keep
                    # their own refresh interval (RENT_REFRESH_MINUTES on the source).
                    if not hasattr(pipeline.SOURCES[source], "RENT_REFRESH_MINUTES"):
                        cache.put("rent_search", source, {})
                source_errors = {}
                limits = {}
                if not dry_run and params["radius"] <= config.DEEP_SWEEP_MILES:
                    limits = {s: config.RENT_MAX_PAGES - 1 for s in self._radar_sources}
                with users.criteria(params):
                    prefetched = pipeline.fetch_sources(
                        self.sources, stop_event, failure_details=source_errors, source_stats=source_stats,
                        **({"page_limits": limits} if limits else {}))
                for failed_source in prefetched[1]:
                    detail = source_errors.get(failed_source)
                    add_stage(f"fetch_sources[{failed_source}]: {detail}" if detail
                              else f"fetch_sources[{failed_source}]")
                    totals["complete"] = False
                if not dry_run:
                    pipeline.archive_adverts(prefetched[0])     # no requests: just remembers what was fetched
                for person in group:
                    if not person.owner and users.get(person.chat_id) is None:
                        continue
                    metric_label = app_metrics.user_label(person)
                    metric_user = user_stats.setdefault(metric_label, {
                        "matches": 0, "alerts": 0, "districts": {}, "rents": [], "new": 0, "funnel": {},
                    })
                    try:
                        with users.use(person), users.criteria(person.params):
                            result = self._person_cycle(kind if person.chat_id == report_chat else "rentals",
                                                        prefetched, stop_event, dry_run,
                                                        alert_budget=alert_budgets[person.chat_id])
                    except InterruptedError:
                        raise
                    except Exception as ex:
                        partial = getattr(ex, "pisobot_delivery_result", None)
                        if isinstance(partial, dict):
                            metric_user["matches"] += int(partial.get("matches", 0))
                            metric_user["alerts"] += int(partial.get("sent", 0))
                            add_person_metrics(metric_user, partial)
                        stage = "alert_delivery" if hasattr(ex, "pisobot_delivery_result") else "person_cycle"
                        who = person.label or person.chat_id or "owner"
                        summary = net.sanitize_error(ex)
                        log.error("Rental cycle failed for %s at %s (%s)", who, stage, summary)
                        add_stage(f"{stage}[{who}]: {summary}")
                        errors.append(ex)
                        totals["complete"] = False
                        continue
                    metric_user["matches"] += int(result.get("matches", 0))
                    metric_user["alerts"] += int(result.get("sent", 0))
                    add_person_metrics(metric_user, result)
                    who = person.label or person.chat_id or "owner"
                    totals["people"][person.label] = result["matches"]
                    totals["matches"] += result["matches"]
                    totals["degraded"] += result.get("degraded", 0)
                    totals["complete"] = totals["complete"] and result["complete"]
                    if not result["complete"]:
                        for failed_source in result.get("failures") or ():
                            detail = source_errors.get(failed_source)
                            add_stage(f"fetch_sources[{failed_source}]: {detail}" if detail
                                      else f"fetch_sources[{failed_source}]")
                        if result.get("enrich_failures"):
                            add_stage(f"enrichment[{who}]: {result['enrich_failures']} failed")
                        elif not (result.get("failures") or ()):
                            add_stage(f"person_cycle[{who}]")
            if not dry_run and sweep.enabled(self.sources):
                # After the head poll has alerted: a short, resumable slice of the deep sweep
                try:
                    res = sweep.step(self.sources, people, stop_event, self.verbose, alert_budgets=alert_budgets)
                    if res and not res.get("complete", True):
                        totals["complete"] = False
                        for item in res.get("stages") or ():
                            add_stage(item)
                        if not res.get("stages"):
                            for err in res.get("errors") or ():
                                add_stage(f"sweep: {net.sanitize_error(err)}")
                            if not res.get("errors"):
                                add_stage("sweep")
                        if res.get("errors"):
                            errors.extend(res["errors"])
                except InterruptedError:
                    raise
                except Exception as ex:
                    summary = net.sanitize_error(ex)
                    log.error("Deep sweep step failed (%s)", summary)
                    add_stage(f"sweep_step: {summary}")
                    errors.append(ex)
                    totals["complete"] = False
        if timing.enabled():
            try:
                timing.flush()           # after releasing the run lock; bounded best-effort telemetry
            except Exception as ex:
                log.warning("timing: flush failed (%s)", net.sanitize_error(ex))
            try:
                timing.purge_expired()   # 30-day retention also runs after incomplete cycles
            except Exception as ex:
                log.warning("timing: retention failed (%s)", net.sanitize_error(ex))
        try:
            signals.flush()              # after releasing the run lock; optional, bounded telemetry
        except Exception as ex:
            log.warning("signals: flush failed (%s)", net.sanitize_error(ex))
        if not dry_run:
            try:
                facts.flush()            # after releasing the run lock; the main process's only facts.db write
            except Exception as ex:
                log.warning("facts: queue flush failed (%s)", net.sanitize_error(ex))
        if errors:
            try:
                errors[0].pisobot_cycle_stages = list(stage_failures)
            except AttributeError:
                pass
            raise errors[0]
        if not totals["complete"]:
            detail = "; ".join(stage_failures) if stage_failures else "source or enrichment failures"
            err = RuntimeError(f"Rental cycle incomplete: {detail}")
            err.pisobot_cycle_stages = list(stage_failures)
            raise err
        if not dry_run:
            _put_meta("watch_last_success", dt.datetime.now(dt.timezone.utc).isoformat())
            # Loop/source liveness is separate from lookup health. A successful heartbeat
            # must not hide an enrichment outage, including sweep-only inventory.
            retries = sum(archive.lookup_degraded(p.chat_id or users.owner_chat() or "owner",
                                                 pipeline.settings_key(p)) for p in people)
            # The ledger distinguishes API failures from cooperative deadline yields;
            # the head summary alone counts both kinds of backoff.
            totals["degraded"] = retries
            self._lookup_health(totals["degraded"])
            healthcheck = os.environ.get("HEALTHCHECK_URL", "")
            if healthcheck:
                try:
                    response = net.session.get(healthcheck, timeout=10, verify=net.VERIFY)
                    response.raise_for_status()
                except RequestException as ex:
                    log.error("Healthcheck failed (%s)", net.sanitize_error(ex))
        return totals

    def start_facts_step(self):
        """After a cycle's sends are complete (never inside a sweep slice): if optional facts are wanted and no step is running,
        start the supervised child (`python -m pisobot.facts`). It takes no run lock and cannot block the next cycle."""
        if not facts.worker_enabled() or self.reap_facts() == "running" or not facts.pending():
            return
        try:
            proc = subprocess.Popen([sys.executable, "-m", "pisobot.facts"], stdin=subprocess.DEVNULL,
                                    cwd=str(Path(__file__).resolve().parents[1]))
            self._facts_proc, self._facts_started = proc, time.monotonic()
            timer = threading.Timer(facts.STEP_SECONDS + facts.KILL_GRACE_SECONDS, self._kill_facts, args=(proc,))
            timer.daemon = True          # its own timer: kills the child whatever the watcher is doing (a long cycle, a sweep)
            timer.start()
        except OSError as ex:
            log.warning("facts step could not start (%s)", type(ex).__name__)

    @staticmethod
    def _kill_facts(proc):
        if proc.poll() is None:
            log.warning("facts step exceeded its budget; killed by its timer")
            with contextlib.suppress(Exception):
                proc.kill()

    def reap_facts(self):
        """Collect a finished facts step, or kill one that outlived its budget (a hung read). Returns "running" or None."""
        proc = self._facts_proc
        if proc is None:
            return None
        if proc.poll() is not None:
            self._facts_proc = None
            return None
        if time.monotonic() - self._facts_started > facts.STEP_SECONDS + 15:
            log.warning("facts step exceeded its budget; killed (its rows wait for the next step)")
            with contextlib.suppress(Exception):
                proc.kill()
                proc.wait(timeout=5)
            self._facts_proc = None
            return None
        return "running"

    def _person_cycle(self, kind, prefetched, stop_event, dry_run, alert_budget=None):
        person = users.current()
        settings = pipeline.settings_key(person)
        previous = _meta("watch_settings")
        # The deployed pre-archive watcher stored raw params JSON and authoritative seen
        # history. Recognize that specific format when the params still agree: otherwise
        # a quiet upgrade would swallow homes listed since the last live poll. Unknown
        # markers or explicit /set resets still take the conservative silent-baseline path.
        legacy_live = False
        if previous is not None and _meta("watch_initialized") and pipeline.load_seen():
            try:
                stored = json.loads(previous)
                legacy_live = isinstance(stored, dict) and stored == (person.params if person else {})
            except (TypeError, ValueError):
                pass
        first = not _meta("watch_initialized") or (previous != settings and not legacy_live)
        sweep_keys = set()
        if kind == "report" and not first and archive.enabled():
            # /report also lists the matches only the deep sweep has found
            shown = {l.key for l in prefetched[0]}
            extra = archive.matched_listings(person.chat_id if person else users.owner_chat(),
                                             sweep.swept(self.sources), exclude=shown)
            sweep_keys = {l.key for l in extra}
            prefetched = (list(prefetched[0]) + extra, prefetched[1])
        result = pipeline._run(self.sources, dry_run, self.verbose,
                               report=kind == "report" and not first, rentals=True,
                               watch=kind != "report" or first, baseline=first,
                               stop_event=stop_event, prefetched=prefetched,
                               sweep_keys=sweep_keys, alert_budget=alert_budget)
        if result["complete"] and not dry_run:
            _put_meta("watch_settings", settings)
            if first:
                _put_meta("watch_initialized", "1")
        return result

    def radar(self, stop_event, deadline):
        """Spend one reserved page per swept portal on the newest adverts in the *whole* commute search.

        Run between full scans, not concurrently: criteria are process-wide. Judge only new/changed
        facts through the normal sweep gates and receipts. The regular sweep drains unfinished work.
        """
        fetched, sent, deferred, failures = 0, 0, 0, set()
        with pipeline.locked():
            for params, group in users.search_groups(users.everyone()):
                if stop_event.is_set() or time.monotonic() >= deadline:
                    break
                if params["radius"] > config.DEEP_SWEEP_MILES:
                    continue
                with users.criteria({**params, "radius": config.DEEP_SWEEP_MILES}):
                    listings, failed = pipeline.fetch_sources(
                        self._radar_sources, stop_event, page_limits={s: 1 for s in self._radar_sources})
                failures.update(failed)
                fetched += len(listings)
                if not listings:
                    continue
                pipeline.archive_adverts(listings)
                for person in group:
                    if stop_event.is_set() or time.monotonic() >= deadline:
                        break
                    budget = self._budgets.get(person.chat_id)
                    if not budget or not budget["attempts"] or not budget["remaining"]:
                        continue
                    if not person.owner and users.get(person.chat_id) is None:
                        continue
                    with users.use(person), users.criteria(person.params):
                        settings = pipeline.settings_key(person)
                        if not _meta("watch_initialized") or _meta("watch_settings") != settings:
                            continue
                        ready = {s for s in self._radar_sources if _meta(f"sweep_base:{s}") == settings}
                        items = archive.unjudged(person.chat_id, [l for l in listings if l.source in ready], settings)
                        if items:
                            try:
                                result = pipeline._run(self._radar_sources, False, self.verbose, rentals=True,
                                                       watch=True, sweep=True, radar=True, stop_event=stop_event,
                                                       prefetched=(items, []), alert_budget=budget, deadline=deadline)
                                sent += result["sent"]
                            except InterruptedError:
                                raise
                            except Exception as ex:
                                deferred += 1
                                log.warning("Radar delivery deferred for one profile (%s)", type(ex).__name__)
        _put_meta("radar_last", json.dumps({"at": dt.datetime.now(dt.timezone.utc).isoformat(),
                                            "fetched": fetched, "failed": sorted(failures), "deferred": deferred}))
        log.info("Wide radar: %s adverts, %s alerts, %s failed sources", fetched, sent, len(failures))
        return sent

    def _flush_radar(self):
        for module in (timing, signals, facts):
            try:
                module.flush()
            except Exception as ex:
                log.warning("Radar extras skipped (%s)", type(ex).__name__)

    def _lookup_health(self, degraded):
        """One push warning per sustained incident; transient send failure leaves it retryable."""
        _put_meta("watch_degraded_adverts", degraded)
        failures = int(_meta("watch_lookup_failures") or 0) + 1 if degraded else 0
        _put_meta("watch_lookup_failures", failures)
        if degraded and failures >= config.WATCH_FAILURE_LIMIT and _meta("watch_lookup_warned") != "1":
            try:
                telegram.send_text(f"⚠️ Advert lookups have been degraded for {failures} consecutive cycles "
                                   f"({degraded} waiting across all active searches). Scans continue; failed lookups "
                                   "retry automatically with cooldowns capped at one hour. /status shows the backlog.")
            except Exception as ex:
                log.error("Lookup degradation warning failed (%s)", net.sanitize_error(ex))
            else:
                _put_meta("watch_lookup_warned", "1")
        elif not degraded and _meta("watch_lookup_warned") == "1":
            try:
                telegram.send_text("✅ Advert lookups have recovered; the current retry backlog is clear.")
            except Exception as ex:
                log.error("Lookup recovery warning failed (%s)", net.sanitize_error(ex))
            else:
                _put_meta("watch_lookup_warned", "0")

    def _failed(self):
        failures = int(_meta("watch_failures") or 0) + 1
        _put_meta("watch_failures", failures)
        if failures >= config.WATCH_FAILURE_LIMIT and _meta("watch_warned") != "1":
            try:
                telegram.send_text(f"Rental watch has had {failures} consecutive incomplete cycles. "
                                   "It will keep retrying; check the VPS journal.")
            except Exception as ex:
                log.error("Failure notification could not be delivered (%s)", net.sanitize_error(ex))
            else:
                _put_meta("watch_warned", "1")

    def _set_metrics_listener_up(self, up):
        try:
            self._metrics_writer.set_listener_up(up)
        except Exception as ex:  # metrics must never stop the listener
            log.error("Metrics write failed (%s)", type(ex).__name__)

    def serve(self, stop_event, poll):
        poll_errors = []

        def listen():
            try:
                poll(self.request_run, stop_event)
                if not stop_event.is_set():
                    raise RuntimeError("Telegram polling stopped unexpectedly")
            except Exception as ex:
                log.error("Telegram polling stopped (%s)", net.sanitize_error(ex))
                poll_errors.append(type(ex).__name__)
                stop_event.set()
                self._set_metrics_listener_up(False)

        listener = threading.Thread(target=listen, name="telegram", daemon=True)
        listener.start()
        self._set_metrics_listener_up(listener.is_alive() and not stop_event.is_set())
        if config.rental_edge() and config.RENT_MAX_PAGES >= 2 and sweep.enabled(self.sources):
            self._radar_sources = sweep.swept(self.sources)
        next_cycle = time.monotonic()
        next_radar = None
        try:
            while not stop_event.is_set():
                self.reap_facts()
                due = min(next_cycle, next_radar) if next_radar is not None else next_cycle
                remaining = max(0, due - time.monotonic())
                try:
                    kind, chat_id = self.pending.get(timeout=min(remaining, 1))
                except queue.Empty:
                    now = time.monotonic()
                    if now < due:
                        continue
                    if now < next_cycle:
                        next_radar = None
                        try:
                            self.radar(stop_event, next_cycle - 15)
                        except InterruptedError:
                            break
                        except Exception as ex:
                            log.warning("Wide radar skipped (%s)", type(ex).__name__)
                        finally:
                            self._flush_radar()
                        self.start_facts_step()
                        continue
                    kind, chat_id = "rentals", None
                if stop_event.is_set():
                    break
                with self.guard:
                    self.running = True
                started = time.monotonic()
                next_radar = None
                try:
                    result = self.cycle(kind, stop_event, chat_id=chat_id if kind == "report" else None)
                except InterruptedError:
                    if not stop_event.is_set():
                        raise
                    break
                except Exception as ex:
                    stages = getattr(ex, "pisobot_cycle_stages", None)
                    if stages:
                        log.error("Rental cycle failed (%s; stages: %s)",
                                  type(ex).__name__, "; ".join(stages))
                    else:
                        log.error("Rental cycle failed (%s)", net.sanitize_error(ex))
                    self._failed()
                else:
                    _put_meta("watch_failures", "0")
                    _put_meta("watch_warned", "0")
                    log.info("Rental cycle complete: %s matches", result["matches"])
                finally:
                    with self.guard:
                        self.running = False
                now = time.monotonic()
                delay = interval_minutes() * 60 * random.uniform(0.75, 1.25)
                if self._radar_sources:
                    # Start-to-start cadence; no burst of catch-up requests after an overrun.
                    next_cycle = max(now + min(60, delay), started + delay)
                    if next_cycle - now > 90:
                        next_radar = max(now + 30, started + delay / 2)
                else:
                    next_cycle = now + delay
                self.start_facts_step()
        finally:
            stop_event.set()
            if self._facts_proc is not None:
                with contextlib.suppress(Exception):
                    self._facts_proc.kill()
            listener.join(timeout=40)
            self._set_metrics_listener_up(listener.is_alive())
        if poll_errors:
            raise RuntimeError("Telegram listener failed; service restart required")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="one scan without starting Telegram polling")
    parser.add_argument("--dry-run", action="store_true", help="with --once: no Telegram sends or seen updates")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    if args.dry_run and not args.once:
        parser.error("--dry-run requires --once")
    if os.environ.get("STORAGE") != "local":
        parser.error("The VPS watcher requires STORAGE=local")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    with pipeline.run_lock("watch"):
        watcher = Watcher(verbose=args.verbose)
        if args.once:
            watcher.cycle(stop_event=stop, dry_run=args.dry_run)
        else:
            from . import bot
            watcher.serve(stop, bot.poll)


if __name__ == "__main__":
    main()
