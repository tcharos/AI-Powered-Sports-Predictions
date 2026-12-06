"""Euroleague moneyline check: is the model at least as good as the price?

Written for the January 2026/27 re-check. At the 2026-12-06 audit the moneyline
(winner) model scored worse than the devigged bookmaker price, +0.051 nats/game
overall, and settled ML bets returned -18.9% (value lane) and -15.9% (model
lane) while totals in the same lanes were positive. The gap was closing month
by month (Sep +0.18, Oct +0.048, Nov +0.017). ML betting was left ON, since the
bets are virtual and the settled results are the data; this script answers
whether the model has caught up.

Two independent views, covering EuroLeague (E) and EuroCup (U):

1. Prediction skill, from files written for EVERY game whether or not it was
   bet: predictions_euroleague_<date>.csv (model P(home win)), the moneyline
   rows in euroleague_odds_<date>.json, and verification_euroleague_<date>.csv
   (result). Δ = model log-loss minus the devigged market's, per game; Δ < 0
   means the model is better. The market is the mean of each book's
   proportionally devigged price. Plus the stacking weight on the model in
   y ~ logit(market) + logit(model): <= 0 means it adds nothing to the price.
2. Settled bets (WON/LOST only; VOID and CASHED_OUT excluded), ROI by lane x
   market and by competition, every row with a bootstrap 95% CI.

Usage:
    python3 scripts/report_euroleague_ml.py                    # everything on record
    python3 scripts/report_euroleague_ml.py --since 2026-12-07 # only games/bets from a date
Writes output/experiments/euroleague_ml_<ts>.{json,txt}.
"""
import argparse
import glob
import json
import os
import sys

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from audit_common import PROJECT_ROOT, boot_ci, ll2, write_report  # noqa: E402

EL_DIR = os.path.join(PROJECT_ROOT, 'output_euroleague')
COMPETITIONS = {'E': 'EuroLeague', 'U': 'EuroCup'}
MIN_GAMES = 50      # below this the verdict and stacking weight are not reported


def _files(pattern):
    """Active and archived (history/) copies of a dated file family."""
    return glob.glob(os.path.join(EL_DIR, pattern)) + glob.glob(os.path.join(EL_DIR, 'history', pattern))


def _real_book(home, away):
    """A two-way price a bookmaker could actually post: both prices > 1.01 and
    an overround of at least 100%. Same rule as MIN_BOOK_OVERROUND in
    ml_project/euroleague/fetch_euroleague_odds.py (not imported: that module
    pulls in Playwright). It rejects the standings-table rows that were scraped
    as odds in Nov/Dec 2026."""
    try:
        h, a = float(home), float(away)
    except (TypeError, ValueError):
        return False
    return h > 1.01 and a > 1.01 and 1 / h + 1 / a >= 1.0


def load_games(since):
    preds = pd.concat([pd.read_csv(p) for p in _files('predictions_euroleague_*.csv')], ignore_index=True)
    preds = preds.drop_duplicates('gameId', keep='last')
    ver = pd.concat([pd.read_csv(p) for p in _files('verification_euroleague_*.csv')], ignore_index=True)
    ver = ver.drop_duplicates('gameId', keep='last')
    odds = {}
    for p in _files('euroleague_odds_*.json'):
        try:
            for g in json.load(open(p)):
                odds[g['gameId']] = g
        except (OSError, ValueError):
            continue        # a truncated odds file loses that day, not the report
    j = preds.merge(ver[['gameId', 'Actual Winner']], on='gameId')
    j = j[j['Actual Winner'].isin(['HOME', 'AWAY'])]
    rows = []
    for _, r in j.iterrows():
        g = odds.get(r['gameId']) or {}
        books = [(x['home'], x['away']) for x in g.get('moneyline') or []
                 if _real_book(x.get('home'), x.get('away'))]
        if not books:
            continue
        q = np.array([[1 / float(h), 1 / float(a)] for h, a in books])
        rows.append({
            'gameId': r['gameId'], 'date': str(r['Date'])[:10],
            'comp': COMPETITIONS.get(str(r['gameId'])[:1], '?'),
            'y': int(r['Actual Winner'] == 'HOME'),
            'p_model': float(r['Home Win Prob']),
            'p_raw': float(r.get('Home Win Prob (raw)', r['Home Win Prob'])),
            'p_market': float((q / q.sum(1, keepdims=True))[:, 0].mean()),
            'n_books': len(books),
        })
    s = pd.DataFrame(rows)
    if since and not s.empty:
        s = s[s['date'] >= since]
    return s.reset_index(drop=True)


def load_bets(since):
    rows = []
    for f in _files('bets_*.json'):
        try:
            blob = json.load(open(f))
        except (OSError, ValueError):
            continue
        for b in blob.get('bets', []) if isinstance(blob, dict) else blob:
            if b.get('status') not in ('WON', 'LOST'):
                continue
            rows.append({
                'date': str(b.get('date', ''))[:10],
                'comp': COMPETITIONS.get(str(b.get('match_id', ''))[:1], '?'),
                'lane': b.get('lane', 'value'), 'type': b.get('type', 'ML'),
                'stake': float(b.get('stake_units') or b.get('stake') or 0),
                'pnl': float(b.get('pnl', b.get('profit', 0)) or 0),
            })
    d = pd.DataFrame(rows)
    if since and not d.empty:
        d = d[d['date'] >= since]
    return d


def roi_ci(d, n=4000, seed=0):
    st, pl = d['stake'].to_numpy(), d['pnl'].to_numpy()
    if len(d) < 2 or st.sum() <= 0:
        return np.nan, np.nan
    idx = np.random.default_rng(seed).integers(0, len(d), size=(n, len(d)))
    return tuple(np.percentile(pl[idx].sum(1) / st[idx].sum(1), [2.5, 97.5]))


def stack_weights(s):
    lg = lambda p: np.log(np.clip(p, 1e-3, 1 - 1e-3) / (1 - np.clip(p, 1e-3, 1 - 1e-3)))
    if s['y'].nunique() < 2 or len(s) < MIN_GAMES:
        return np.nan, np.nan
    w = LogisticRegression(C=1e6).fit(np.c_[lg(s['p_market']), lg(s['p_model'])], s['y']).coef_[0]
    return float(w[0]), float(w[1])


def skill_row(name, s):
    y = s['y'].to_numpy()
    d = ll2(s['p_model'], y) - ll2(s['p_market'], y)
    d_raw = ll2(s['p_raw'], y) - ll2(s['p_market'], y)
    lo, hi = boot_ci(d)
    acc_m = float(((s['p_model'] > 0.5) == y).mean())
    acc_k = float(((s['p_market'] > 0.5) == y).mean())
    out = {'n': int(len(s)), 'delta': float(d.mean()), 'lo': float(lo), 'hi': float(hi),
           'delta_raw': float(d_raw.mean()), 'acc_model': acc_m, 'acc_market': acc_k}
    line = (f'{name:<12} {len(s):>5} {d.mean():>+9.4f} [{lo:+.4f}, {hi:+.4f}] {d_raw.mean():>+9.4f}'
            f' {acc_m:>8.1%} {acc_k:>8.1%}')
    return out, line


def verdict(n, lo, hi):
    if n < MIN_GAMES or np.isnan(lo):
        return f'not judged: {n} games, fewer than {MIN_GAMES}'
    if lo > 0:
        return 'the model is BEHIND the price (CI above zero)'
    if hi < 0:
        return 'the model is AHEAD of the price (CI below zero)'
    return 'the model is level with the price within noise (CI spans zero)'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--since', help='only games and bets on or after this date (YYYY-MM-DD)')
    args = ap.parse_args()

    s = load_games(args.since)
    bets = load_bets(args.since)
    L = []
    P = L.append
    out = {'since': args.since}
    scope = f'since {args.since}' if args.since else 'all on record'
    P(f'EUROLEAGUE MONEYLINE CHECK — {scope}')
    P('')
    if s.empty:
        P('No games with a prediction, a result and a real moneyline price.')
        out['verdict'] = 'not judged: no games yet'
        P(f'   VERDICT: {out["verdict"]}.')
    else:
        P(f'1. PREDICTION SKILL — {len(s)} games {s.date.min()} .. {s.date.max()}, '
          f'every game with a prediction, a result and a real moneyline price')
        P('   Δ = model log-loss − devigged market log-loss (nats/game); < 0 = model better.')
        P(f'{"":<12} {"games":>5} {"Δ":>9} {"95% CI":>18} {"Δ raw":>9} {"acc mdl":>8} {"acc fav":>8}')
        out['skill'] = {}
        for name, d in [('ALL', s)] + list(s.groupby('comp')):
            out['skill'][name], line = skill_row(name, d)
            P(line)
        P('   by month:')
        out['by_month'] = {}
        for m, d in s.groupby(s['date'].str[:7]):
            out['by_month'][m], line = skill_row(f'  {m}', d)
            P(line)
        wk, wm = stack_weights(s)
        out['stack'] = {'w_market': wk, 'w_model': wm}
        if np.isnan(wm):
            P(f'   stacking weight: not computed ({len(s)} games, fewer than {MIN_GAMES})')
        else:
            P(f'   stacking y ~ logit(market) + logit(model): w_market {wk:+.3f}, w_model {wm:+.3f}'
              '  (w_model <= 0: the model adds nothing to the price)')
        a = out['skill']['ALL']
        out['verdict'] = verdict(a['n'], a['lo'], a['hi'])
        P(f'   VERDICT: {out["verdict"]}.')
    P('')
    if bets.empty:
        P('2. SETTLED BETS — none in scope.')
    else:
        P(f'2. SETTLED BETS — {len(bets)} WON/LOST bets {bets.date.min()} .. {bets.date.max()}')
        P(f'{"":<24} {"bets":>5} {"staked":>8} {"P/L":>9} {"ROI":>7} {"95% CI":>18}')
        out['bets'] = {}
        groups = ([('ALL ML', bets[bets['type'] == 'ML'])]
                  + [(f'{ln} {t}', d) for (ln, t), d in bets.groupby(['lane', 'type'])]
                  + [(f'{c} {t}', d) for (c, t), d in bets.groupby(['comp', 'type'])])
        for name, d in groups:
            if d.empty:
                continue
            lo, hi = roi_ci(d)
            roi = d['pnl'].sum() / d['stake'].sum()
            out['bets'][name] = {'n': int(len(d)), 'stake': float(d['stake'].sum()),
                                 'pnl': float(d['pnl'].sum()), 'roi': float(roi),
                                 'lo': float(lo), 'hi': float(hi)}
            P(f'{name:<24} {len(d):>5} {d.stake.sum():>8.2f} {d.pnl.sum():>+9.2f} {roi:>+7.1%}'
              f' [{lo:+.1%}, {hi:+.1%}]')
        P('   ROI on a few hundred bets is noisy; part 1 is the stronger evidence.')
    text = '\n'.join(L) + '\n'
    print(text)
    print('wrote', write_report('euroleague_ml', out, text))


if __name__ == '__main__':
    main()
