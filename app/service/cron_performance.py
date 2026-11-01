"""Read-only Alpaca account performance for automatically selected profile periods.

No baseline, replay or simulated trade contributes to these metrics. Daily TWR
uses end-of-interval external cash flows; the observation frequency is explicit.
"""
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import json
import math
import threading
import time

NY = ZoneInfo('America/New_York')
EXTERNAL_FLOWS = {'CSD', 'CSW', 'ACATC', 'ACATS', 'JNLC', 'JNLS'}
INTERNAL_FLOWS = {'DIV', 'DIVCGL', 'DIVCGS', 'DIVNRA', 'DIVROC', 'DIVTXEX', 'INT', 'FEE'}
_cache = {}
_lock = threading.Lock()


def instant(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc)
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or timezone.utc).astimezone(timezone.utc)
    return datetime.fromisoformat(str(value).replace('Z', '+00:00')).replace(
        tzinfo=datetime.fromisoformat(str(value).replace('Z', '+00:00')).tzinfo or timezone.utc).astimezone(timezone.utc)


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def version_periods(timeline, fills):
    """Coalesce adjacent code-only versions; a rollback is a new period."""
    groups = []
    for row in sorted(timeline, key=lambda r: str(r['effective_from_date'])):
        signature = json.dumps([row.get('strategy'), row.get('stratargs') or {}], sort_keys=True)
        if not groups or groups[-1]['signature'] != signature:
            groups.append({'signature': signature, 'since': str(row['effective_from_date'])[:10]})
    executions = sorted((row for row in fills if number(row.get('filled_qty')) and row.get('filled_at')),
                        key=lambda row: instant(row['filled_at']))
    if not executions:
        return [], 'Nessun eseguito Alpaca registrato per il profilo.'
    first = instant(executions[0]['filled_at'])
    periods = [{'key': 'inception', 'label': 'Dall’avvio operativo', 'start': first.isoformat()}]
    if len(groups) > 1:
        boundary = groups[-1]['since']
        # A carried position closing is not the first entry of the new version.
        eligible = [row for row in executions
                    if instant(row['filled_at']).astimezone(NY).date().isoformat() >= boundary
                    and (str(row.get('intent') or '').upper() == 'OPEN'
                         or str(row.get('position_intent') or '').endswith('_to_open'))]
        if not eligible:
            periods.append({'key': 'current', 'label': 'Dall’ultima modifica dei parametri', 'start': None,
                            'changed_on': boundary, 'notice': 'In attesa del primo ingresso eseguito con la nuova configurazione.'})
        elif instant(eligible[0]['filled_at']) > first:
            periods.append({'key': 'current', 'label': 'Dall’ultima modifica dei parametri',
                            'changed_on': boundary, 'start': instant(eligible[0]['filled_at']).isoformat(),
                            'date_precision': 'day'})
    if len(periods) == 1:
        periods[0]['label'] = 'Dall’avvio operativo · versione corrente' if groups else 'Dall’avvio operativo'
    return periods, None


def execution_counts(fills, start, end):
    quantities, closed = {}, 0
    inherited = set()
    for row in sorted(fills, key=lambda r: instant(r['filled_at'])):
        stamp = instant(row['filled_at'])
        if stamp > end:
            continue
        symbol = row['symbol']
        qty = number(row.get('filled_qty')) or 0
        before = quantities.get(symbol, 0)
        after = before + (qty if row.get('side') == 'buy' else -qty)
        if stamp < start:
            quantities[symbol] = after
            if abs(after) > 1e-8: inherited.add(symbol)
            else: inherited.discard(symbol)
            continue
        if abs(before) > 1e-8 and (abs(after) < 1e-8 or before * after < 0):
            closed += 1
        quantities[symbol] = after
    return closed, sorted(inherited)


def period_metrics(period, history, fills):
    result = dict(period, total_return_pct=None, max_drawdown_pct=None,
                  initial_equity=None, final_equity=None, trades=None, sessions=0,
                  timeframe='1D', notices=[])
    if not period.get('start'):
        return result
    start = instant(period['start'])
    timestamps = history.get('timestamp') or []
    equities = history.get('equity') or []
    cashflows = history.get('cashflow')
    samples = []
    for i, stamp in enumerate(timestamps):
        equity = number(equities[i]) if i < len(equities) else None
        if equity is not None:
            samples.append((instant(stamp), equity, i))
    samples.sort()
    before = [row for row in samples if row[0] < start]
    after = [row for row in samples if row[0] >= start]
    if not after:
        result['notices'].append('Storico Alpaca non ancora disponibile per questo periodo.')
        return result
    base = before[-1] if before else after[0]
    sequence = [base] + [row for row in after if row[0] > base[0]]
    result.update(initial_equity=base[1], final_equity=sequence[-1][1],
                  observed_from=base[0].isoformat(), updated_at=sequence[-1][0].isoformat(),
                  sessions=len(sequence) - 1)
    if not before:
        result['notices'].append('Copertura parziale: manca il capitale precedente al primo eseguito. Il calcolo parte dal primo campione disponibile.')
    elif start - base[0] > timedelta(days=7):
        result['notices'].append('Capitale iniziale troppo distante dal primo eseguito: metriche non calcolabili.')
        return result
    count_start = start if before else base[0]
    result['trades'], result['inherited_symbols'] = execution_counts(fills, count_start, sequence[-1][0])
    if period.get('date_precision') == 'day':
        result['notices'].append('La modifica dei parametri è registrata per giornata, senza un orario esatto.')
    if result['inherited_symbols']:
        result['notices'].append('Possibili posizioni ereditate, dagli eseguiti registrati: ' + ', '.join(result['inherited_symbols']))
    if len(sequence) < 2 or base[1] <= 0:
        result['notices'].append('Servono almeno due campioni e un capitale iniziale positivo.')
        return result
    if not isinstance(cashflows, dict):
        result['notices'].append('Flussi di capitale non disponibili: rendimento e drawdown non calcolabili.')
        return result
    wealth, peak, dd = 1.0, 1.0, 0.0
    for previous, current in zip(sequence, sequence[1:]):
        flow = 0.0
        for kind, values in cashflows.items():
            amount = number(values[current[2]]) if isinstance(values, list) and len(values) > current[2] else None
            if amount is None:
                result['notices'].append('Flussi di capitale incompleti: metriche non calcolabili.')
                return result
            if kind in EXTERNAL_FLOWS:
                flow += amount
            elif amount and kind not in INTERNAL_FLOWS:
                result['notices'].append(f'Flusso {kind} da classificare: metriche non calcolabili.')
                return result
        if previous[1] <= 0:
            result['notices'].append('Capitale non positivo nel periodo: rendimento non calcolabile.')
            return result
        wealth *= (current[1] - flow) / previous[1]
        peak = max(peak, wealth)
        dd = min(dd, (wealth / peak - 1) * 100)
    result.update(total_return_pct=(wealth - 1) * 100, max_drawdown_pct=dd)
    return result


def profile_performance(repo, profile, fetch):
    portfolios = [row for row in repo.list_assigned_portfolios() if row.get('assigned_profile') == profile]
    if len(portfolios) != 1:
        return dict(profile=profile, periods=[], notice='Serve un unico conto Alpaca associato al profilo.')
    account = portfolios[0]
    timeline = repo.list_profile_param_versions(profile)
    # Full cached execution history, not the cockpit's latest-240-order window.
    with repo.connect() as conn:
        with conn.cursor() as cur:
            cur.execute("""SELECT symbol, side, filled_qty, filled_at, signal_intent, position_intent
                FROM alpaca_order_cache WHERE source_account = %s AND filled_qty > 0 AND filled_at IS NOT NULL
                ORDER BY filled_at, alpaca_order_id""", (profile,))
            fills = [dict(zip(('symbol', 'side', 'filled_qty', 'filled_at', 'intent', 'position_intent'), row))
                     for row in cur.fetchall()]
    periods, notice = version_periods(timeline, fills)
    response = dict(profile=profile, portfolio_key_id=account['portfolio_key_id'],
                    account_label=account.get('display_name'), paper=account.get('paper'),
                    scope='account', notice=notice, periods=periods,
                    coverage_note='Avvio dal primo eseguito Alpaca registrato. Performance del conto associato; eventuali altre operazioni sul conto sono incluse.')
    if not periods:
        return response
    cache_key = (profile, account['portfolio_key_id'], json.dumps(periods, sort_keys=True))
    with _lock:
        cached = _cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 120:
            return cached[1]
    now = datetime.now(timezone.utc)
    history, error = fetch('/v2/account/portfolio/history', params={
        'start': (instant(periods[0]['start']) - timedelta(days=7)).isoformat(),
        'end': now.isoformat(), 'timeframe': '1D', 'pnl_reset': 'no_reset', 'cashflow_types': 'ALL',
    }, portfolio_key_id=account['portfolio_key_id'])
    if error:
        response['notice'] = 'Storico Alpaca non disponibile: ' + str(error[0])
        response['periods'] = [dict(row, notices=[response['notice']]) for row in periods]
        return response
    response['periods'] = [period_metrics(row, history, fills) for row in periods]
    with _lock:
        if len(_cache) > 128: _cache.clear()
        _cache[cache_key] = (time.monotonic(), response)
    return response
