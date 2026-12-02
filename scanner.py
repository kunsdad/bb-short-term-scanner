import os, json, time, sqlite3, threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import numpy as np
import pandas as pd
import FinanceDataReader as fdr

OUT = Path(__file__).parent / 'data'
OUT.mkdir(exist_ok=True)
CACHE = OUT / 'history.sqlite'
WORKERS = max(1, min(int(os.getenv('BB_WORKERS', '4')), 6))
MIN_TURNOVER = 2_000_000_000


UNIVERSE_CACHE = OUT / 'universe.csv'
UNIVERSE_META = {'source': None, 'cached': False, 'count': 0}


def normalize_universe(stocks):
    """Accept only a recognizable, sufficiently populated KOSPI/KOSDAQ listing."""
    if stocks is None or stocks.empty:
        raise ValueError('종목 목록이 비어 있습니다.')
    stocks = stocks.copy()
    code_col = next((c for c in ('Code', 'Symbol') if c in stocks.columns), None)
    if code_col is None or 'Name' not in stocks.columns or 'Market' not in stocks.columns:
        raise ValueError(f'필수 종목 열 누락: {list(stocks.columns)}')
    stocks['Market'] = stocks['Market'].astype(str).str.upper().str.strip()
    stocks = stocks[stocks['Market'].isin(['KOSPI', 'KOSDAQ'])].copy()
    stocks['Code'] = stocks[code_col].astype(str).str.strip().str.replace(r'\.0$', '', regex=True).str.zfill(6)
    stocks['Name'] = stocks['Name'].astype(str).str.strip()
    stocks = stocks[stocks['Code'].str.fullmatch(r'\d{6}') & stocks['Name'].ne('')]
    stocks = stocks[['Code', 'Name', 'Market']].drop_duplicates('Code')
    if len(stocks) < 2000:
        raise ValueError(f'종목 목록이 비정상적으로 적습니다: {len(stocks)}건')
    return stocks.reset_index(drop=True)


def universe():
    """Try live listings; on upstream 404 use the previously cached universe."""
    for market in ('KRX', 'KRX-DESC'):
        try:
            stocks = normalize_universe(fdr.StockListing(market))
            # This file is committed by the companion workflow, for future outages.
            stocks.to_csv(UNIVERSE_CACHE, index=False, encoding='utf-8-sig')
            UNIVERSE_META.update(source=market, cached=False, count=len(stocks))
            print(f'Universe listing: LIVE {market} ({len(stocks)} symbols)', flush=True)
            return stocks
        except Exception as exc:
            print(f'WARNING: StockListing({market}) failed: {type(exc).__name__}: {exc}', flush=True)

    # Persistent universe saved on the most recent successful live listing.
    if UNIVERSE_CACHE.exists():
        try:
            stocks = normalize_universe(pd.read_csv(UNIVERSE_CACHE, dtype={'Code': str}))
            UNIVERSE_META.update(source='data/universe.csv', cached=True, count=len(stocks))
            print(f'WARNING: Using CACHED universe ({len(stocks)} symbols). New/delisted stocks may be missing.', flush=True)
            return stocks
        except Exception as exc:
            print(f'WARNING: Saved universe unusable: {exc}', flush=True)

    # One-time migration: old repositories do not yet contain universe.csv.
    # At least preserve scored stocks; do not infer KOSPI/KOSDAQ for skipped rows.
    existing = OUT / 'latest.csv'
    if existing.exists():
        try:
            stocks = normalize_universe(pd.read_csv(existing, dtype={'code': str}).rename(
                columns={'code': 'Code', 'name': 'Name', 'market': 'Market'}))
            UNIVERSE_META.update(source='data/latest.csv (partial recovery)', cached=True, count=len(stocks))
            print(f'WARNING: PARTIAL recovery from latest.csv ({len(stocks)} symbols). Previously skipped stocks are excluded until a live listing succeeds.', flush=True)
            return stocks
        except Exception as exc:
            print(f'WARNING: Previous scan result unusable as universe: {exc}', flush=True)
    raise RuntimeError('종목 목록 조회와 로컬 복구가 모두 실패했습니다. 기존 분석 결과는 보존됩니다.')

def prepare_history(df):
    """Validate source records, dropping only explicit zero-volume/no-OHLC rows.

    Suspended/nontrading rows are never synthesized. Any questionable positive-volume
    record, recent 20-row anomaly, or insufficient clean history remains excluded.
    """
    if df is None or df.empty:
        return None, '시세 데이터 없음', {'rows': 0}
    d = df.sort_index().copy()
    details = {'rows': len(d), 'first_date': str(d.index[0].date()),
               'last_date': str(d.index[-1].date())}
    cols = ['Open', 'High', 'Low', 'Close', 'Volume']
    missing = [x for x in cols if x not in d.columns]
    if missing:
        details['columns'] = missing
        return None, '필수 시세 열 누락', details
    d[cols] = d[cols].apply(pd.to_numeric, errors='coerce')
    if len(d) < 125:
        return None, '125거래일 미만', details
    recent = d.tail(125)
    if recent[cols].isna().any().any():
        details['nan_counts'] = {k:int(v) for k,v in recent[cols].isna().sum().items() if v}
        return None, '가격/거래량 결측치', details
    invalid = (d[['Open','High','Low','Close']] <= 0).any(axis=1)
    # Zero-OHLC with positive close and zero volume is a nontrading record,
    # not a genuine price candle. Never repair it with fabricated prices.
    no_trade = ((d[['Open','High','Low']] == 0).all(axis=1) &
                (d['Close'] > 0) & (d['Volume'] == 0))
    bad = recent.loc[invalid.tail(125)]
    if len(bad):
        details['bad_price_days'] = len(bad)
        details['bad_price_first_date'] = str(bad.index[0].date())
        details['bad_price_last_date'] = str(bad.index[-1].date())
        details['bad_price_on_latest_day'] = bool(invalid.iloc[-1])
        details['bad_price_columns'] = {c:int((bad[c] <= 0).sum()) for c in ['Open','High','Low','Close'] if (bad[c] <= 0).any()}
        details['bad_price_samples'] = [
            {'date':str(day.date()), 'invalid_columns':[c for c in ['Open','High','Low','Close'] if row[c] <= 0],
             'ohlcv':{c:float(row[c]) for c in cols}}
            for day,row in bad.tail(5).iterrows()]
    if invalid.iloc[-1] or d['Volume'].iloc[-1] <= 0:
        return None, '최신 시세/거래량 비정상', details
    if invalid.tail(20).any() or (d['Volume'].tail(20) <= 0).any():
        return None, '최근 20거래기록 내 비정상 시세', details
    if (invalid & ~no_trade).any():
        return None, '비거래일로 분류 불가한 가격 이상', details
    if (d['Volume'] < 0).any():
        return None, '음수 거래량', details
    clean = d.loc[~no_trade].copy()
    if len(clean) < 125:
        details['valid_rows'] = len(clean)
        return None, '정상 시세 125개 미만', details
    clean = clean.tail(125)
    if clean[cols].isna().any().any():
        return None, '정상 구간 결측치', details
    if (clean[['Open','High','Low','Close']] <= 0).any().any():
        return None, '정상 구간 가격 이상', details
    if (clean['High'] < clean[['Open','Close','Low']].max(axis=1)).any():
        return None, '고가 OHLC 불일치', details
    if (clean['Low'] > clean[['Open','Close','High']].min(axis=1)).any():
        return None, '저가 OHLC 불일치', details
    details['excluded_nontrading_rows'] = int(no_trade.sum())
    details['valid_rows'] = len(clean)
    details['data_quality'] = '과거 비거래 기록 제외' if no_trade.any() else '정상'
    return clean, None, details


def validate_history(df):
    _, reason, details = prepare_history(df)
    return reason, details


def score(df, data_quality='정상'):
    if len(df) < 125: return None
    d = df.copy().sort_index()
    for c in ['Open','High','Low','Close','Volume']:
        d[c] = pd.to_numeric(d[c],errors='coerce')
    if d[['Open','High','Low','Close','Volume']].tail(125).isna().any().any(): return None
    if (d[['Open','High','Low','Close']].tail(125) <= 0).any().any(): return None
    if (d['High'].tail(125) < d[['Open','Close','Low']].tail(125).max(axis=1)).any(): return None
    if (d['Low'].tail(125) > d[['Open','Close','High']].tail(125).min(axis=1)).any(): return None
    if (d['Volume'].tail(125) < 0).any(): return None
    if d['Volume'].iloc[-1] == 0: return None
    c,h,l,o,v = (d[x] for x in ['Close','High','Low','Open','Volume'])
    mid=c.rolling(20).mean(); std=c.rolling(20).std(ddof=0); lower=mid-2*std
    delta=c.diff(); gain=delta.clip(lower=0).ewm(alpha=1/14,adjust=False).mean(); loss=(-delta.clip(upper=0)).ewm(alpha=1/14,adjust=False).mean()
    rsi=100-100/(1+gain/loss.replace(0,np.nan))
    rsi = rsi.where(loss.ne(0), np.where(gain.gt(0), 100.0, 50.0))
    rsi = rsi.fillna(50.0)
    ma5=c.rolling(5).mean(); ma60=c.rolling(60).mean(); ma120=c.rolling(120).mean()
    amount=(c*v).rolling(20).mean().iloc[-1]
    touched=(l.iloc[-5:]<=lower.iloc[-5:]).any()
    reentered=bool(c.iloc[-1]>lower.iloc[-1] and c.iloc[-2]<=lower.iloc[-2])
    recent_reentry=bool(any(c.iloc[i]>lower.iloc[i] and c.iloc[i-1]<=lower.iloc[i-1] for i in range(len(c)-3,len(c))))
    rsi_recover=bool(30<=rsi.iloc[-1]<=45 and rsi.iloc[-1]>rsi.iloc[-2])
    candle_range=max(h.iloc[-1]-l.iloc[-1],0.01)
    lower_wick=(min(o.iloc[-1],c.iloc[-1])-l.iloc[-1])/candle_range
    candle=bool(lower_wick>=0.35 and c.iloc[-1]>o.iloc[-1])
    volratio=float(v.iloc[-1]/max(v.iloc[-21:-1].mean(),1))
    support=bool(abs(c.iloc[-1]/ma60.iloc[-1]-1)<0.03 or abs(c.iloc[-1]/ma120.iloc[-1]-1)<0.03 or l.iloc[-1]>=l.iloc[-21:-1].min()*0.99)
    bandwalk=bool((c.iloc[-4:]<lower.iloc[-4:]).sum()>=3)
    liquid=bool(amount>=MIN_TURNOVER)
    # Relative sector strength unavailable without reliable sector mapping: no unearned points.
    points=(2 if reentered else 1 if recent_reentry else 0)+(1.5 if rsi_recover else 0)+(1.5 if candle else 0)+(1.5 if volratio>=1.5 else .75 if volratio>=1.15 else 0)+(1 if support else 0)+(1 if liquid else 0)+(.5 if not bandwalk else 0)
    points=round(float(points),1)
    prev_low=float(l.iloc[-2]); stop=prev_low*(1-0.002)
    entry=float(c.iloc[-1])
    # Moving averages below entry are not valid upside targets. Do not invent a 3% target.
    resistances=sorted({round(float(x), 4) for x in [ma5.iloc[-1],mid.iloc[-1]] if np.isfinite(x) and entry < x <= entry*1.05})
    target1=resistances[0] if resistances else np.nan
    target2=resistances[1] if len(resistances)>1 else np.nan
    reasons=[]
    if points<7: reasons.append('점수 미달')
    if not liquid: reasons.append('거래대금 부족')
    if bandwalk: reasons.append('밴드워크')
    if not reentered: reasons.append('당일 재진입 미확인')
    if stop<=0 or stop>=entry: reasons.append('손절선 부적합')
    if not resistances: reasons.append('상방 목표가 없음')
    eligible=not reasons
    return dict(date=str(d.index[-1].date()),close=round(entry,2),rsi=round(float(rsi.iloc[-1]),1),volume_ratio=round(volratio,2),turnover_20d=round(float(amount)),score=points,eligible=eligible,bandwalk=bandwalk,reentry=reentered,entry=round(entry,2),target1=round(target1,2),target2=round(target2,2),stop=round(stop,2),risk_reward=round((target1-entry)/(entry-stop),2) if 0<stop<entry and np.isfinite(target1) else None,exclusion_reason='; '.join(reasons),ma5=round(float(ma5.iloc[-1]),2),ma20=round(float(mid.iloc[-1]),2),sector_strength='미측정',target1_basis='MA5/MA20 상방 저항',data_quality=data_quality)

def open_cache():
    conn = sqlite3.connect(CACHE)
    conn.execute('CREATE TABLE IF NOT EXISTS prices (code TEXT NOT NULL, date TEXT NOT NULL, open REAL, high REAL, low REAL, close REAL, volume REAL, PRIMARY KEY(code,date))')
    conn.execute('CREATE INDEX IF NOT EXISTS prices_by_code ON prices(code,date)')
    conn.commit()
    return conn


def cached_frame(conn, code):
    rows = conn.execute('SELECT date,open,high,low,close,volume FROM prices WHERE code=? ORDER BY date', (code,)).fetchall()
    if not rows:
        return pd.DataFrame(columns=['Open','High','Low','Close','Volume'])
    d = pd.DataFrame(rows, columns=['Date','Open','High','Low','Close','Volume'])
    d['Date'] = pd.to_datetime(d['Date'])
    return d.set_index('Date')


def fetch_one(code, start):
    # Each thread fetches independently; SQLite reads/writes remain in the main thread.
    last_error = None
    for attempt in range(2):
        try:
            return fdr.DataReader(code, start)
        except Exception as exc:
            last_error = exc
            if attempt == 0:
                time.sleep(0.5)
    raise last_error


def save_prices(conn, code, df):
    if df is None or df.empty:
        return
    d = df.copy()
    d.index = pd.to_datetime(d.index)
    values = []
    for day, row in d.iterrows():
        try:
            values.append((code, day.strftime('%Y-%m-%d'), *[float(row[k]) for k in ['Open','High','Low','Close','Volume']]))
        except (ValueError, TypeError, KeyError):
            continue
    conn.executemany('INSERT OR REPLACE INTO prices VALUES (?,?,?,?,?,?,?)', values)


def run():
    print('BB scan v0.4.4-listing-fallback started', flush=True)
    stocks = universe()
    print(f'Universe: {len(stocks)} | workers={WORKERS}', flush=True)
    now = pd.Timestamp.now(tz='Asia/Seoul')
    start_full = (now - pd.Timedelta(days=340)).strftime('%Y-%m-%d')
    conn = open_cache()
    tasks = {}
    for stock in stocks.itertuples(index=False):
        old = cached_frame(conn, stock.Code)
        # Re-fetch recent 14 calendar days to capture corrections and late updates.
        start = (old.index[-1] - pd.Timedelta(days=14)).strftime('%Y-%m-%d') if len(old) >= 125 else start_full
        tasks[stock.Code] = (stock, start)
    rows, errors, skipped = [], [], []
    fetched_latest_dates = {}
    fetched_empty = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(fetch_one, code, start): code for code, (_, start) in tasks.items()}
        for idx, future in enumerate(as_completed(futures), 1):
            code = futures[future]
            stock, _ = tasks[code]
            try:
                fresh = future.result()
                if fresh is None or fresh.empty:
                    fetched_empty += 1
                else:
                    fetched_latest_dates[str(pd.to_datetime(fresh.index.max()).date())] = fetched_latest_dates.get(str(pd.to_datetime(fresh.index.max()).date()), 0) + 1
                save_prices(conn, code, fresh)
                conn.commit()
                d = cached_frame(conn, code)
                # Keep only recent 200 trading days per symbol.
                if len(d) > 200:
                    cutoff = d.index[-200].strftime('%Y-%m-%d')
                    conn.execute('DELETE FROM prices WHERE code=? AND date<?', (code, cutoff))
                    conn.commit()
                    d = d.tail(200)
                clean, skip_reason, details = prepare_history(d)
                result = score(clean, details.get('data_quality', '정상')) if skip_reason is None else None
                if result:
                    rows.append(dict(code=code, name=stock.Name, market=stock.Market, **result))
                else:
                    skipped.append({'code':code,'name':stock.Name,'reason':skip_reason or '점수 계산 불가', **details})
            except Exception as exc:
                errors.append({'code':code,'name':stock.Name,'error':str(exc)[:200]})
            if idx % 50 == 0 or idx == len(stocks):
                print(f'Progress {idx}/{len(stocks)} | scored={len(rows)} skipped={len(skipped)} errors={len(errors)}', flush=True)
    conn.close()
    data = pd.DataFrame(rows)
    if data.empty:
        raise RuntimeError('분석 결과 0건: 이전 latest.csv는 덮어쓰지 않았습니다.')
    dates = data['date'].value_counts().to_dict()
    today_kst = now.date().isoformat()
    newest_fetched = max(fetched_latest_dates, default=None)
    if newest_fetched != today_kst and now.weekday() < 5 and now.hour >= 16:
        print(f'WARNING: No current-date quotes fetched. KST today={today_kst}; newest fetched={newest_fetched}; source date distribution={fetched_latest_dates}; empty={fetched_empty}', flush=True)
    latest_day = max(dates)
    # Historical or stale rows are for observation only, never fresh buy signals.
    stale = data['date'] != latest_day
    data.loc[stale, 'eligible'] = False
    data.loc[stale, 'exclusion_reason'] = data.loc[stale, 'exclusion_reason'].fillna('').apply(lambda x: (x+'; ' if x else '')+'최신 데이터 날짜 불일치')
    data = data.sort_values(['eligible','score','turnover_20d'],ascending=[False,False,False])
    data.to_csv(OUT/'latest.csv',index=False,encoding='utf-8-sig')
    reason_counts = pd.Series([x['reason'] for x in skipped]).value_counts().to_dict() if skipped else {}
    price_diagnostics = [x for x in skipped if x.get('bad_price_days', 0) > 0]
    (OUT/'price_diagnostics.json').write_text(
        json.dumps(price_diagnostics, ensure_ascii=False, indent=2), encoding='utf-8')
    quality_recovered = int((data['data_quality'] == '과거 비거래 기록 제외').sum())
    price_summary = {
        'affected_symbols': len(price_diagnostics),
        'recovered_historical_symbols': quality_recovered,
        'latest_day_affected': sum(bool(x.get('bad_price_on_latest_day')) for x in price_diagnostics),
        'historical_only': sum(not bool(x.get('bad_price_on_latest_day')) for x in price_diagnostics),
    }
    (OUT/'status.json').write_text(json.dumps({
        'version':'0.4.4-listing-fallback', 'updated_at':now.isoformat(), 'universe':len(stocks),
        'universe_source':UNIVERSE_META['source'], 'universe_cached':UNIVERSE_META['cached'],
        'processed':len(rows), 'errors':len(errors), 'skipped':len(skipped),
        'skip_reason_counts':reason_counts, 'price_diagnostic_summary':price_summary,
        'date_counts':dates, 'latest_data_date':latest_day,
        'scan_date_kst':today_kst, 'source_latest_date':newest_fetched,
        'source_date_counts':fetched_latest_dates, 'source_empty_responses':fetched_empty,
        'current_day_data_available':bool(newest_fetched == today_kst),
        'eligible':int(data['eligible'].sum()), 'workers':WORKERS,
        'note':'0 OHLC·0 거래량 기록은 최근 20개 기록 밖에서만 제거. 거래정지/재개 종목은 별도 검증 필요. 최신 날짜는 종목 데이터 중 최대 날짜 기준이며 공식 거래일 검증은 별도 필요. 업종 상대강도 미측정.'
    },ensure_ascii=False,indent=2),encoding='utf-8')
    (OUT/'errors.json').write_text(json.dumps(errors,ensure_ascii=False,indent=2),encoding='utf-8')
    (OUT/'skipped.json').write_text(json.dumps(skipped,ensure_ascii=False,indent=2),encoding='utf-8')
    print(f'Skip reasons: {reason_counts}', flush=True)
    print(f'Completed | scored={len(rows)} skipped={len(skipped)} errors={len(errors)} eligible={int(data.eligible.sum())} | latest={latest_day}', flush=True)


if __name__ == '__main__':
    run()
