"""
Family Portfolio - nightly price + snapshot job
===============================================
Feeds father.html. Runs after AMFI publishes the day's NAVs.

  1. Mutual fund NAVs  -> AMFI NAVAll.txt (+ full list for the page's fund search)
  2. Gold rate         -> IBJA 999 rate, INR per gram (excludes GST and making charges)
  3. Stock closes      -> live_prices (Railway worker), yfinance if missing/stale
  4. Day's total value -> family_snapshots, one row per owner
  5. Corporate actions -> family_events (dividends, bonuses, splits), from NSE's MCP server

A family_prices row with source 'manual' is a hand-entered price for something
no feed covers. It is used whatever its age.

A snapshot is written only if every holding has a price, so a failed source
can never show up as a fake drop in value.

Usage: python family_daily_update.py [--dry-run]
"""

import html
import json
import logging
import os
import re
import sys
from datetime import date, datetime, timedelta

import pytz
import requests

AMFI_URL = 'https://portal.amfiindia.com/spages/NAVAll.txt'
MFAPI_URL = 'https://api.mfapi.in/mf/{code}'
IBJA_URL = 'https://ibjarates.com/'
NSE_MCP_URL = 'https://mcp.nseindia.in/bhavcopy/cm/mcp'
GOLD_KEY = 'GOLD999'
MAX_PRICE_AGE_DAYS = 7      # older than this counts as missing
UA = {'User-Agent': 'Mozilla/5.0'}
IST = pytz.timezone('Asia/Kolkata')


def parse_amfi(text):
    """{scheme_code: (name, date, nav)} for every scheme with a usable NAV."""
    out = {}
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(';')]
        if len(parts) < 6 or not parts[0].isdigit():
            continue
        try:
            # NAV and date are the last two columns; plan and option may sit before them
            d, nav = datetime.strptime(parts[-1], '%d-%b-%Y').date(), float(parts[-2])
        except ValueError:
            continue        # 'N.A.' for wound-up schemes
        if nav > 0:
            out[parts[0]] = (' - '.join(p for p in parts[3:-2] if p and p != '-'), d, nav)
    if not out:
        raise ValueError('AMFI file layout changed: no schemes parsed')
    return out


def parse_ibja(page):
    """[(date, INR per gram of 999 gold)] from the chart data embedded in the page."""
    m = re.search(r'id="HdnGold"\s+value="([^"]*)"', page)
    if not m:
        raise ValueError('IBJA page layout changed: HdnGold not found')
    data = json.loads(html.unescape(m.group(1)))
    labels, rates = data['labels'], data['purity999']
    if len(labels) != len(rates):
        raise ValueError('IBJA labels and rates differ in length')
    rows = [(datetime.strptime(d, '%d/%m/%Y').date(), float(r) / 10)
            for d, r in zip(labels, rates) if r]
    if not rows:
        raise ValueError('IBJA returned no rates')
    return rows


def fetch_schemes():
    r = requests.get(AMFI_URL, headers=UA, timeout=90)
    r.raise_for_status()
    r.encoding = 'utf-8'
    return parse_amfi(r.text)


def fetch_mf_prices(codes, schemes):
    rows = [(c, schemes[c][1], schemes[c][2], 'amfi') for c in codes if c in schemes]
    # Recent history, so a newly added fund has a previous NAV to compare with
    for code in codes:
        try:
            h = requests.get(MFAPI_URL.format(code=code), timeout=30)
            h.raise_for_status()
            for p in h.json().get('data', [])[:10]:
                if float(p['nav']) > 0:
                    rows.append((code, datetime.strptime(p['date'], '%d-%m-%Y').date(),
                                 float(p['nav']), 'mfapi'))
        except Exception as e:
            print(f"  ⚠️  NAV history unavailable for a fund: {type(e).__name__}")
    return rows


def fetch_gold_prices():
    r = requests.get(IBJA_URL, headers=UA, timeout=60)
    r.raise_for_status()
    return [(GOLD_KEY, d, price, 'ibja') for d, price in parse_ibja(r.text)]


def fetch_stock_closes(tickers):
    import yfinance as yf
    logging.getLogger('yfinance').setLevel(logging.CRITICAL)    # it logs tickers; these logs are public
    rows = []
    for t in tickers:
        try:
            closes = yf.Ticker(t).history(period='10d', auto_adjust=False)['Close'].dropna()
            rows += [(t, ts.date(), float(c), 'yfinance') for ts, c in closes.items()]
        except Exception as e:
            print(f"  ⚠️  yfinance failed for a stock: {type(e).__name__}")
    return rows


class NseMcp:
    """Just enough of the MCP protocol to call one tool."""

    def __init__(self):
        self.headers = {'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json'}
        r = self._post({'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': '2025-06-18', 'capabilities': {},
            'clientInfo': {'name': 'mcp-client', 'version': '1.0'}}})
        if r.headers.get('Mcp-Session-Id'):
            self.headers['Mcp-Session-Id'] = r.headers['Mcp-Session-Id']
        self._post({'method': 'notifications/initialized'})

    def _post(self, body):
        r = requests.post(NSE_MCP_URL, json={'jsonrpc': '2.0', **body}, headers=self.headers, timeout=30)
        r.raise_for_status()
        r.encoding = 'utf-8'
        return r

    def call(self, tool, arguments):
        text = self._post({'id': 2, 'method': 'tools/call',
                           'params': {'name': tool, 'arguments': arguments}}).text
        if not text.lstrip().startswith('{'):       # sent as an event stream
            text = [l[5:] for l in text.splitlines() if l.startswith('data:')][-1]
        result = json.loads(text)['result']
        if result.get('isError'):
            raise ValueError('NSE tool returned an error')
        return json.loads(''.join(c.get('text', '') for c in result['content']))


def parse_events(ticker, reply):
    """(rows, complete). An 'error' reply is a failed lookup, not "no events"."""
    if reply.get('error') or 'actions' not in reply:
        raise ValueError('NSE lookup failed')
    rows = {}
    for a in reply['actions']:
        d, purpose = date.fromisoformat(a['exDate']).isoformat(), a['purpose'].strip()
        rows[(d, purpose)] = {'instrument': ticker, 'ex_date': d, 'purpose': purpose,
                              'action_type': a['actionType'], 'factor': a.get('adjustmentFactor')}
    return list(rows.values()), not reply.get('warning')


def update_events(sb, tickers, as_of, dry_run):
    """Refresh dividends, bonuses and splits. Returns (events, failed lookups)."""
    start = (as_of - timedelta(days=60)).isoformat()
    end = (as_of + timedelta(days=365)).isoformat()
    run_at = datetime.now(IST).isoformat()
    nse, found, failed = NseMcp(), 0, 0
    for t in tickers:
        try:
            rows, complete = parse_events(t, nse.call('get_corporate_actions', {
                'symbol': t[:-3], 'fromDate': start, 'toDate': end}))
            found += len(rows)
            if dry_run:
                continue
            if rows:
                sb.table('family_events').upsert(
                    [{**r, 'updated_at': run_at} for r in rows],
                    on_conflict='instrument,ex_date,purpose').execute()
            if complete:        # drop events NSE has since moved or cancelled
                (sb.table('family_events').delete().eq('instrument', t)
                   .gte('ex_date', start).lt('updated_at', run_at).execute())
        except Exception:
            failed += 1
    return found, failed


def latest_by_instrument(rows, as_of):
    """{instrument: price}, ignoring anything too old to trust."""
    best = {}
    for inst, d, price, _ in rows:
        if d > as_of or (as_of - d).days > MAX_PRICE_AGE_DAYS:
            continue
        if inst not in best or d > best[inst][0]:
            best[inst] = (d, price)
    return {k: v[1] for k, v in best.items()}


def value_portfolio(holdings, prices):
    """(totals by asset type, names of holdings with no price)"""
    totals = {'STOCK': 0.0, 'MF': 0.0, 'GOLD': 0.0}
    missing = []
    for h in holdings:
        price = prices.get(h['instrument'])
        if price is None:
            missing.append(h['name'])
            continue
        purity = float(h['karat']) / 24 if h['asset_type'] == 'GOLD' else 1
        totals[h['asset_type']] += float(h['quantity']) * price * purity
    return totals, missing


def fetch_all(sb, table, columns):
    rows, start = [], 0
    while True:
        batch = sb.table(table).select(columns).order('id').range(start, start + 999).execute().data
        rows += batch
        if len(batch) < 1000:
            return rows
        start += 1000


def main():
    dry_run = '--dry-run' in sys.argv
    from supabase import create_client
    sb = create_client(os.environ['SUPABASE_URL'], os.environ['SUPABASE_SERVICE_KEY'])

    # GitHub can start a 23:00 IST job after midnight; it still belongs to that evening
    as_of = (datetime.now(IST) - timedelta(hours=6)).date()
    holdings = [h for h in fetch_all(
        sb, 'family_holdings', 'id, owner, asset_type, name, instrument, quantity, karat')
        if float(h['quantity']) > 0]
    print(f"📊 {len(holdings)} holdings, valuing as of {as_of}")

    errors, price_rows = [], []

    def collect(label, fn, *args):
        try:
            rows = fn(*args)
            print(f"  ✅ {label}: {len(rows)} prices")
            price_rows.extend(rows)
        except Exception as e:
            errors.append(f"{label}: {e}")
            print(f"  ❌ {label}: {e}")

    collect('Gold (IBJA)', fetch_gold_prices)
    schemes = {}
    try:
        schemes = fetch_schemes()
        # Active schemes feed the fund search on the page
        active = [{'code': c, 'name': n, 'nav': nav, 'nav_date': d.isoformat()}
                  for c, (n, d, nav) in schemes.items() if (as_of - d).days <= 30]
        if not dry_run:
            for i in range(0, len(active), 1000):
                sb.table('family_schemes').upsert(active[i:i + 1000], on_conflict='code').execute()
        print(f"  ✅ Fund list (AMFI): {len(active)} active schemes")
    except Exception as e:
        errors.append(f"Fund list (AMFI): {e}")
    codes = {h['instrument'] for h in holdings if h['asset_type'] == 'MF'}
    if codes:
        collect('Mutual funds', fetch_mf_prices, codes, schemes)

    manual = {r['instrument']: float(r['price']) for r in
              sb.table('family_prices').select('instrument, price').eq('source', 'manual')
                .order('price_date').execute().data}
    live_prices = {}
    tickers = sorted({h['instrument'] for h in holdings if h['asset_type'] == 'STOCK'})
    if tickers:
        live = sb.table('live_prices').select('ticker, price, updated_at').in_('ticker', tickers).execute().data
        for r in live:
            traded = datetime.fromisoformat(r['updated_at'].replace('Z', '+00:00')).astimezone(IST).date()
            if r['price'] and traded == as_of:
                live_prices[r['ticker']] = float(r['price'])
        stale = [t for t in tickers if t not in live_prices and t not in manual]
        if stale:
            collect('Stocks (yfinance)', fetch_stock_closes, stale)

    # One row per key; earlier sources win (AMFI over mfapi)
    unique = {}
    for inst, d, price, source in price_rows:
        unique.setdefault((inst, d), {
            'instrument': inst, 'price_date': d.isoformat(),
            'price': round(price, 4), 'source': source,
            'updated_at': datetime.now(IST).isoformat()})
    if unique and not dry_run:
        sb.table('family_prices').upsert(
            list(unique.values()), on_conflict='instrument,price_date').execute()

    # A source can briefly drop the latest close (Yahoo does overnight), so saved prices count too
    stored = (sb.table('family_prices').select('instrument, price_date, price')
                .gte('price_date', (as_of - timedelta(days=MAX_PRICE_AGE_DAYS)).isoformat())
                .in_('instrument', sorted({h['instrument'] for h in holdings}))
                .order('price_date', desc=True).limit(1000).execute().data)
    price_rows += [(r['instrument'], date.fromisoformat(r['price_date']), float(r['price']), 'stored')
                   for r in stored]
    prices = {**manual, **latest_by_instrument(price_rows, as_of), **live_prices}
    for owner in sorted({h['owner'] for h in holdings}):
        totals, missing = value_portfolio([h for h in holdings if h['owner'] == owner], prices)
        if missing:
            errors.append(f"No price for: {', '.join(missing)}")
            continue
        if as_of.weekday() >= 5:
            print('  ⏭️  Weekend - no snapshot')
            continue
        row = {'owner': owner, 'snapshot_date': as_of.isoformat(),
               'stocks_value': round(totals['STOCK'], 2), 'mf_value': round(totals['MF'], 2),
               'gold_value': round(totals['GOLD'], 2), 'total_value': round(sum(totals.values()), 2)}
        if not dry_run:
            sb.table('family_snapshots').upsert(row, on_conflict='owner,snapshot_date').execute()
        # Values stay out of the log: the GitHub repo, and so its Actions logs, are public
        print(f"  ✅ Snapshot {'(dry run) ' if dry_run else ''}saved for {as_of}")

    nse_tickers = [t for t in tickers if t.endswith('.NS')]
    if nse_tickers:
        try:
            found, failed = update_events(sb, nse_tickers, as_of, dry_run)
            print(f"  ✅ Corporate actions (NSE): {found} events")
            if failed:
                errors.append(f"Corporate actions: {failed} of {len(nse_tickers)} lookups failed")
        except Exception as e:
            errors.append(f"Corporate actions: {type(e).__name__}")

    if errors:
        # Holding names stay out of the public log too
        print(f"❌ Finished with {len(errors)} problem(s): "
              + '; '.join('a holding has no price' if e.startswith('No price') else e for e in errors))
        sys.exit(1)
    print('✅ Done')


if __name__ == '__main__':
    main()
