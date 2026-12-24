"""Connect the selected cron baseline to the samples already computed by cron.

Only input preparation is cron-specific. All three statistical calculations and
their presentation contract are shared with simulation diagnostics.
"""
import csv
from collections import Counter, defaultdict
import math
import re
from functools import lru_cache
from pathlib import Path

import profile_baseline as pbl
from historical_coherence import BALANCE_METHOD, compare_reference_windows, unavailable
from watchtower_runtime import baseline_metrics_from_trades, _trade_close_dt
from app.service.simulation_diagnostics import day, read_json


def empirical_cumulative(reference, sample, n):
    """Historical two-sided rank of the arithmetic sum on N valid days."""
    method = 'empirical_cumulative_v1'
    def missing(reason):
        return dict(status='unavailable', reason=reason, method=method)
    if len(sample) != n:
        return missing(f'Servono {n} giornate valide; disponibili {len(sample)}.')
    try:
        dates = [d for d, _ in sample]
        if dates != sorted(set(dates)):
            return missing('Date recenti non univoche o non ordinate.')
        ref = [(d, float(v)) for d, v in reference if d < dates[0]]
        values = [float(v) for _, v in sample]
        if not all(math.isfinite(v) for _, v in ref) or not all(math.isfinite(v) for v in values):
            return missing('Rendimenti giornalieri non validi.')
        if [d for d, _ in ref] != sorted({d for d, _ in ref}):
            return missing('Date storiche non univoche o non ordinate.')
    except (TypeError, ValueError, OverflowError):
        return missing('Rendimenti giornalieri non validi.')
    count = len(ref) - n + 1
    if count < 20:
        return missing(f'Servono almeno 20 finestre storiche; disponibili {max(count, 0)}.')
    historical = [math.fsum(v for _, v in ref[i:i+n]) for i in range(count)]
    observed = math.fsum(values)
    lower = sum(v <= observed for v in historical)
    upper = sum(v >= observed for v in historical)
    return dict(status='available', method=method, window_days=n,
                historical_windows=count, lower_count=lower, upper_count=upper,
                percentile=lower / count, fraction=min(1., 2 * min(lower, upper) / count),
                cumulative=observed, historical_mean=math.fsum(historical) / count,
                historical_start=ref[0][0], historical_end=ref[-1][0],
                recent_start=dates[0], recent_end=dates[-1])


def empirical_matched_assets(reference, sample, asset_counts, n):
    """Rank the observed sum against historical paths with matching daily breadth."""
    method = 'empirical_cumulative_matched_assets_v1'
    def missing(reason):
        return dict(status='unavailable', reason=reason, method=method)
    if len(sample) != n or len(asset_counts) != n:
        return missing(f'Servono {n} giornate valide con numero di titoli noto.')
    try:
        dates = [d for d, _ in sample]
        if dates != sorted(set(dates)) or [d for d, _ in asset_counts] != dates:
            return missing('Date dei rendimenti e dei titoli non allineate.')
        counts = [c for _, c in asset_counts]
        if any(not isinstance(c, int) or isinstance(c, bool) or c < 1 for c in counts):
            return missing('Numero di titoli non disponibile per tutte le giornate recenti.')
        observed_values = [float(v) for _, v in sample]
        if not all(math.isfinite(v) for v in observed_values):
            return missing('Rendimenti recenti non validi.')
        ref = [(d, trades) for d, trades in reference if d < dates[0]]
        if [d for d, _ in ref] != sorted({d for d, _ in ref}):
            return missing('Date storiche non univoche o non ordinate.')
    except (TypeError, ValueError, OverflowError):
        return missing('Dati giornalieri non validi.')
    historical = []
    for start in range(len(ref) - n + 1):
        pnls, notionals = [], []
        for (_, trades), count in zip(ref[start:start+n], counts):
            if trades is None or len(trades) < count:
                break
            pnl = math.fsum(t[0] for t in trades[:count])
            notional = math.fsum(t[1] for t in trades[:count])
            if notional <= 0 or not math.isfinite(pnl) or not math.isfinite(notional):
                break
            pnls.append(pnl / notional)
        else:
            historical.append(math.fsum(pnls))
    count = len(historical)
    if count < 20:
        return missing(f'Servono almeno 20 finestre storiche comparabili; disponibili {count}.')
    observed = math.fsum(observed_values)
    lower = sum(v <= observed for v in historical)
    upper = sum(v >= observed for v in historical)
    return dict(status='available', method=method, window_days=n, asset_counts=counts,
                historical_windows=count, historical_candidates=max(0, len(ref)-n+1),
                lower_count=lower, upper_count=upper, percentile=lower/count,
                fraction=min(1., 2*min(lower, upper)/count), cumulative=observed,
                historical_mean=math.fsum(historical)/count,
                historical_start=ref[0][0], historical_end=ref[-1][0],
                recent_start=dates[0], recent_end=dates[-1])


def baseline_run_directory(profile, baseline, *, required_artifacts=('trades.json', 'returns.csv')):
    strategy = str(baseline.get('strategy') or '').split('.')
    run_id = str(baseline.get('run_id') or '')
    if len(strategy) != 2 or not all(re.fullmatch(r'[A-Za-z0-9_]+', part) for part in strategy):
        raise ValueError('Identità della strategia della baseline non valida.')
    if not re.fullmatch(r'[A-Za-z0-9_-]+', run_id):
        raise ValueError('Identità del run della baseline non valida.')
    roots = [pbl.BT_CORE / 'out']
    config = pbl.read_env_file(pbl.SCHEDULED_DIR / f'{profile}.env')
    if config.get('CODE_ROOT'):
        roots.append(Path(config['CODE_ROOT']) / 'bt-core' / 'out')
    for root in roots:
        root = root.resolve()
        directory = (root / strategy[0].lower() / strategy[1] / run_id).resolve()
        if directory.is_relative_to(root) and all(
            (directory / name).resolve().is_relative_to(root) and (directory / name).is_file()
            for name in required_artifacts
        ):
            return directory
    raise ValueError('Artefatti del run della baseline selezionata non disponibili.')


@lru_cache(maxsize=16)
def _reference(directory, start, end, artifact_versions):
    directory = Path(directory)
    trades = read_json(directory / 'trades.json')
    if not isinstance(trades, list):
        raise ValueError('Trade della baseline non leggibili.')
    # Cron samples are the existing daily entry-session gains. Use exactly the
    # same producer for historical gains, never compare them to portfolio-equity
    # returns or to unweighted per-symbol returns. The run supplies its calendar.
    open_days = {day(trade.get('entry_signal_dt') or trade.get('open_datetime') or trade.get('entry_datetime'))
                 for trade in trades if _trade_close_dt(trade) is None}
    metrics = baseline_metrics_from_trades(trades, include_daily_series=True)
    gains = dict(metrics['daily_series'])
    sessions = set()
    with (directory / 'returns.csv').open(newline='', encoding='utf-8') as stream:
        reader = csv.reader(stream)
        next(reader, None)
        for row in reader:
            if not row:
                continue
            session = day(row[0])
            if not session:
                raise ValueError('Calendario del run della baseline non valido.')
            if start <= session <= end:
                sessions.add(session)
    # Only sessions with realised trade results belong to the cron reference.
    excluded = [dict(date=session, reason=('Giornata aperta' if session in open_days else 'Giornata senza trade conclusi'))
                for session in sorted(sessions) if session not in gains or session in open_days]
    return ([(session, gains[session]) for session in sorted(sessions) if session in gains and session not in open_days], excluded)


@lru_cache(maxsize=8)
def _ranked_reference(directory, start, end, artifact_versions):
    """Reconcile entry order in the run log to every closed trade in each day."""
    directory = Path(directory)
    log = directory / 'runtime.log'
    if not log.resolve().is_relative_to(directory.resolve()) or not log.is_file():
        raise ValueError('Ordine storico dei titoli non disponibile nel log della baseline.')
    trades = read_json(directory / 'trades.json')
    if not isinstance(trades, list):
        raise ValueError('Trade della baseline non leggibili.')
    with (directory / 'returns.csv').open(newline='', encoding='utf-8') as stream:
        reader = csv.reader(stream)
        next(reader, None)
        sessions = [day(row[0]) for row in reader if row]
    if not all(sessions) or sessions != sorted(set(sessions)):
        raise ValueError('Calendario del run della baseline non valido.')
    next_session = dict(zip(sessions, sessions[1:]))
    signals = defaultdict(list)
    pattern = re.compile(r'MOC submitted (\S+): size=(\d+) feed_date=(\d{4}-\d{2}-\d{2})')
    with log.open(encoding='utf-8') as stream:
        for line in stream:
            match = pattern.search(line)
            if match and match[3] in next_session:
                session = next_session[match[3]]
                if start <= session <= end:
                    signals[session].append((match[1], int(match[2])))
    grouped = defaultdict(list)
    for trade in trades:
        session = day(trade.get('entry_signal_dt') or trade.get('open_datetime') or trade.get('entry_datetime'))
        if session and start <= session <= end:
            grouped[session].append(trade)
    reference, _ = _reference(directory.as_posix(), start, end, artifact_versions[:2])
    ranked = []
    for session, _ in reference:
        orders, daily = signals[session], grouped[session]
        try:
            keys = [(str(t['asset']), int(abs(float(t['size'])))) for t in daily]
            if (not orders or len(set(orders)) != len(orders) or Counter(orders) != Counter(keys)
                    or any(_trade_close_dt(t) is None for t in daily)):
                raise ValueError()
            by_key = dict(zip(keys, daily))
            entries = []
            for key in orders:
                t = by_key[key]
                pnl, value = float(t['pnl']), float(t['value'])
                if not math.isfinite(pnl) or not math.isfinite(value) or value <= 0:
                    raise ValueError()
                entries.append((pnl, value))
            ranked.append((session, entries))
        except (KeyError, TypeError, ValueError, OverflowError):
            ranked.append((session, None))
    return ranked


def attach_cron_reference(overview, baseline):
    statistics = overview.get('reconciliation_statistics') or {}
    if not statistics:
        return
    reason = None
    reference = []
    reference_excluded = []
    ranked = []
    ranked_reason = None
    try:
        if not baseline:
            raise ValueError('Seleziona una baseline per il riferimento storico.')
        start, end = day(baseline.get('window_start')), day(baseline.get('window_end'))
        if not start or not end or start > end:
            raise ValueError('Date della baseline non valide.')
        directory = baseline_run_directory(overview['profile'], baseline)
        versions = tuple((directory / name).stat().st_mtime_ns for name in ('trades.json', 'returns.csv'))
        reference, reference_excluded = _reference(str(directory), start, end, versions)
        if not reference:
            raise ValueError('Nessuna seduta disponibile nelle date della baseline.')
    except (OSError, ValueError) as exc:
        reason = str(exc)
    if not reason:
        try:
            log_path = directory / 'runtime.log'
            log_version = log_path.stat().st_mtime_ns
            ranked = _ranked_reference(str(directory), start, end, versions + (log_version,))
        except (OSError, ValueError) as exc:
            ranked_reason = f'Ordine storico dei titoli non disponibile: {exc}'
    statistics['baseline_id'] = baseline.get('id') if baseline else None
    for source in ('backtest', 'alpaca'):
        windows = statistics.get(source) or {}
        samples = {int(n): w['recent'].get('daily_series', []) for n, w in windows.items() if w.get('recent')}
        for n, sample in samples.items():
            recent = windows[str(n)]['recent']
            excluded = {row['date']: row['reason'] for row in recent.get('excluded_days', [])}
            for session, value in sample:
                if value is None:
                    excluded.setdefault(session, 'Risultato giornaliero non disponibile')
            valid = [(session, value) for session, value in sample if session not in excluded]
            recent['excluded_days'] = [dict(date=session, reason=why) for session, why in sorted(excluded.items())]
            recent['effective_day_count'] = len(valid)
            recent['reference_excluded_days'] = reference_excluded
            sample_reason = reason or (f'Servono {n} giornate con trade conclusi; disponibili {len(valid)}.' if len(valid) != n else None)
            indicators = (dict(historical_coherence=unavailable(sample_reason),
                               balance_persistence=unavailable(sample_reason, method=BALANCE_METHOD))
                          if sample_reason else compare_reference_windows(reference, {n: valid})[n])
            indicators['empirical_cumulative'] = (
                dict(status='unavailable', reason=sample_reason or ranked_reason, method='empirical_cumulative_matched_assets_v1')
                if sample_reason or ranked_reason else empirical_matched_assets(
                    ranked, valid, recent.get('daily_asset_counts', []), n))
            for indicator in indicators.values():
                indicator.update(unit='daily_entry_return', reference_source='profile_baseline',
                                 baseline_id=statistics['baseline_id'])
            recent.update(indicators)
