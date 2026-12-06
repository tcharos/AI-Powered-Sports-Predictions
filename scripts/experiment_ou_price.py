"""Does giving the O/U head the O/U 2.5 price close its gap to the market?

The O/U head (XGBoost count:poisson on total goals) saw the 1X2 odds but never
the O/U line, and live it scored worse than that line (+0.008 nats/match after
the 2026-10-25 IP fix; output/performance and the 2026-12-06 audit). This tests
`IP_Over`, the devigged O/U 2.5 price built by
`feature_engineering.implied_over` / `FeatureEngineer.add_implied_probabilities`
— the production builder, not a copy.

Part 1, out of fold. 5-fold TimeSeriesSplit on the 2012+ training frame, three
arms with the production O/U params and row set (`ModelTrainer._training_rows`):
  base     production O/U feature list without IP_Over
  placebo  base + IP_Over row-permuted (same width, marginals and NaN pattern;
           no link to the fixture) — width-matched control, mandatory at these
           effect sizes (see the H2H experiment in CLAUDE.md)
  ip_over  base + IP_Over
Scored on rows that carry an O/U price, against that price devigged.

Part 2, live replay. base and ip_over are refit on rows dated before --cutoff
and replayed through the real serve path (`experiment_serve_replay.
ReplayPredictor`, history truncated per slate, as-of ELO) over every scraped
slate from --cutoff on, then scored against outcomes and the devigged
Flashscore price. This covers what Part 1 cannot: the extra leagues, which
have no O/U price in training but always have one at serve time.

Usage:
    python3 scripts/experiment_ou_price.py                       # prepare_data() (~10-15 min)
    python3 scripts/experiment_ou_price.py --save-frame <f.pkl>   # ... and cache it
    python3 scripts/experiment_ou_price.py --frame <f.pkl>        # reuse a cached frame
Writes output/experiments/ou_price_<ts>.{json,txt}. Writes nothing deployed.
"""
import argparse
import contextlib
import io
import os
import sys

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import TimeSeriesSplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from audit_common import PROJECT_ROOT, _dated_files, boot_ci, ll2, load_live_settled, write_report  # noqa: E402

sys.path[:0] = [PROJECT_ROOT, os.path.join(PROJECT_ROOT, 'ml_project')]
os.chdir(PROJECT_ROOT)
from feature_engineering import FeatureEngineer, OU_PRICE_FEATURE  # noqa: E402
from model_registry import get_spec  # noqa: E402
from train_model import ModelTrainer  # noqa: E402

PLACEBO = OU_PRICE_FEATURE + '_shuffled'


def p_over(lam):
    return np.clip(1 - np.exp(-lam) * (1 + lam + lam ** 2 / 2), 1e-3, 1 - 1e-3)


def load_frame(path, save_to=None):
    if path:
        df = pd.read_pickle(path)
    else:
        # prepare_data() saves the full-history ELO table as a side effect;
        # keep the deployed data_sets/elo_ratings.json out of it.
        import elo_engine
        saved, elo_engine.save_ratings = elo_engine.save_ratings, lambda *a, **k: None
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                df = ModelTrainer('data_sets/MatchHistory').prepare_data()
        finally:
            elo_engine.save_ratings = saved
        if save_to:
            df.to_pickle(save_to)
    if OU_PRICE_FEATURE not in df.columns:      # frame cached before the feature existed
        df = FeatureEngineer.add_implied_probabilities(None, df)
    df['total_goals'] = df['FTHG'] + df['FTAG']
    return df


def stack_weights(pk, pm, y):
    lg = lambda p: np.log(p / (1 - p))
    w = LogisticRegression(C=1e6).fit(np.c_[lg(pk), lg(pm)], y).coef_[0]
    return float(w[0]), float(w[1])


def part1(d, base, L, out):
    spec = get_spec('ou', 'xgboost')
    arms = {'base': base, 'placebo': base + [PLACEBO], 'ip_over': base + [OU_PRICE_FEATURE]}
    oof = {k: np.full(len(d), np.nan) for k in arms}
    for fold, (tr, te) in enumerate(TimeSeriesSplit(n_splits=5).split(d)):
        for k, feats in arms.items():
            m = spec.build()
            m.fit(d.iloc[tr][feats], d.iloc[tr]['total_goals'])
            oof[k][te] = p_over(m.predict(d.iloc[te][feats]))
        print(f'  fold {fold} done', flush=True)
    y = (d['total_goals'] > 2.5).astype(int).to_numpy()
    priced = d[OU_PRICE_FEATURE].notna().to_numpy()
    pk = np.clip(d[OU_PRICE_FEATURE].to_numpy(), 1e-3, 1 - 1e-3)
    mask = ~np.isnan(oof['base']) & priced
    L.append(f'PART 1 — out of fold, {int(mask.sum()):,} priced matches '
             f'({d.date.iloc[np.where(~np.isnan(oof["base"]))[0][0]]:%Y-%m-%d} on)')
    L.append(f'{"arm":<9} {"model LL":>9} {"Δ vs market":>12} {"95% CI":>20} {"w_market":>9} {"w_model":>8}')
    out['part1'] = {'n': int(mask.sum())}
    mk = ll2(pk[mask], y[mask])
    for k in arms:
        x = ll2(oof[k][mask], y[mask]) - mk
        lo, hi = boot_ci(x)
        wk, wm = stack_weights(pk[mask], oof[k][mask], y[mask])
        out['part1'][k] = dict(model_ll=float(ll2(oof[k][mask], y[mask]).mean()), d=float(x.mean()),
                               lo=float(lo), hi=float(hi), w_market=wk, w_model=wm)
        L.append(f'{k:<9} {out["part1"][k]["model_ll"]:>9.5f} {x.mean():>+12.5f} [{lo:+.5f}, {hi:+.5f}] {wk:>9.3f} {wm:>+8.3f}')
    x = ll2(oof['ip_over'][mask], y[mask]) - ll2(oof['base'][mask], y[mask])
    lo, hi = boot_ci(x)
    L.append(f'ip_over − base, paired: {x.mean():+.5f} [{lo:+.5f}, {hi:+.5f}]  (market LL {mk.mean():.5f})')
    out['part1']['ip_over_minus_base'] = dict(d=float(x.mean()), lo=float(lo), hi=float(hi))
    nm = ~np.isnan(oof['base']) & ~priced
    if nm.any():
        a, b = ll2(oof['base'][nm], y[nm]).mean(), ll2(oof['ip_over'][nm], y[nm]).mean()
        L.append(f'unpriced rows (NaN branch, n={int(nm.sum()):,}): base {a:.5f}  ip_over {b:.5f}  Δ {b - a:+.5f}'
                 '  — in training only; at serve time these leagues carry a price, see Part 2')
        out['part1']['unpriced'] = dict(n=int(nm.sum()), base=float(a), ip_over=float(b))


def part2(d, base, cutoff, L, out):
    import experiment_serve_replay as R
    spec = get_spec('ou', 'xgboost')
    print('  loading replay predictor ...', flush=True)
    pred = R.ReplayPredictor('data_sets/MatchHistory')
    cats = pred.known_leagues
    tr = d[d['date'] < pd.Timestamp(cutoff)].copy()
    if cats:
        tr['league_cat'] = pd.Categorical(tr['league'].astype('string').str.strip(), categories=cats)
    models = {}
    for k, feats in (('base', base), ('ip_over', base + [OU_PRICE_FEATURE])):
        m = spec.build()
        m.fit(tr[feats], tr['total_goals'])
        models[k] = (m, feats)
    slates = {s: p for s, p in _dated_files('matches', 'json').items() if s >= cutoff}
    preds = _dated_files('predictions', 'csv')
    slates = {s: p for s, p in slates.items() if s in preds}
    print(f'  {len(slates)} slates; as-of ELO ...', flush=True)
    elo = R.elo_asof(pred.full_history, list(slates))
    arms = {}
    for k, (m, feats) in models.items():
        pred.features_ou = feats
        pred.model_ou = m
        orig = m.predict

        def rec(X, _orig=orig):
            o = _orig(X)
            pred.rec_ou.append((X.iloc[0].to_dict(), float(o[0])))
            return o
        m.predict = rec
        parts = [pred.run_slate(s, p, elo=elo[s]) for s, p in sorted(slates.items())]
        arms[k] = pd.concat(parts, ignore_index=True)
        m.predict = orig
        print(f'  {k}: {len(arms[k])} predictions', flush=True)
    key = ['slate', 'Home Team', 'Away Team']
    live = load_live_settled()
    m = live[key + ['League', 'over', 'mkt_over']].dropna(subset=['mkt_over'])
    for k, a in arms.items():
        cols = ['p_over'] + (['fo_' + OU_PRICE_FEATURE] if 'fo_' + OU_PRICE_FEATURE in a else [])
        m = m.merge(a.drop_duplicates(key)[key + cols].rename(columns={c: f'{k}:{c}' for c in cols}), on=key)
    m['grp'] = m['League'].map(R.league_group)
    feat_col = f'ip_over:fo_{OU_PRICE_FEATURE}'
    gap = (m[feat_col] - m['mkt_over']).abs()
    L.append('')
    L.append(f'PART 2 — live replay, models fit on rows before {cutoff} '
             f'({len(tr):,} rows), {len(slates)} slates, {len(m):,} settled matches with an O/U price')
    L.append(f'serve-time IP_Over vs the price it was built from: max |diff| {gap.max():.2e} '
             f'(both from the scraped Flashscore odds; NaN in {m[feat_col].isna().sum()} rows)')
    L.append(f'{"group":<6} {"n":>5} {"base Δ mkt":>11} {"ip_over Δ mkt":>14} {"ip_over − base":>15} {"95% CI":>20}')
    out['part2'] = {'cutoff': cutoff, 'train_rows': int(len(tr)), 'slates': len(slates), 'n': int(len(m))}
    for g in ['main', 'extra', 'cups', 'all']:
        s = m if g == 'all' else m[m['grp'] == g]
        if len(s) < 30:
            continue
        y, mk = s['over'].to_numpy(), ll2(s['mkt_over'].to_numpy(), s['over'].to_numpy())
        b = ll2(s['base:p_over'].to_numpy(), y)
        i = ll2(s['ip_over:p_over'].to_numpy(), y)
        lo, hi = boot_ci(i - b)
        out['part2'][g] = dict(n=int(len(s)), base=float((b - mk).mean()), ip_over=float((i - mk).mean()),
                               diff=float((i - b).mean()), lo=float(lo), hi=float(hi))
        L.append(f'{g:<6} {len(s):>5} {(b - mk).mean():>+11.5f} {(i - mk).mean():>+14.5f} '
                 f'{(i - b).mean():>+15.5f} [{lo:+.5f}, {hi:+.5f}]')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--frame', help='cached prepare_data() pickle (default: build it, ~10-15 min)')
    ap.add_argument('--save-frame', help='pickle the freshly built frame here for --frame reuse')
    ap.add_argument('--cutoff', default='2026-09-19', help='Part 2: fit before, replay from this date')
    ap.add_argument('--skip-replay', action='store_true')
    args = ap.parse_args()

    print('loading frame ...', flush=True)
    df = load_frame(args.frame, args.save_frame)
    tr = ModelTrainer('data_sets/MatchHistory')
    base = list(dict.fromkeys(['B365H', 'B365D', 'B365A', 'H_form_ou', 'A_form_ou'] + tr.common_features))
    # The production row set: NULLABLE_FEATURES keeps rows whose IP_Over is NaN.
    d = tr._training_rows(df, base + [OU_PRICE_FEATURE], 'total_goals').sort_values('date').reset_index(drop=True)
    d['league_cat'] = d['league_cat'].astype('category')
    d[PLACEBO] = d[OU_PRICE_FEATURE].to_numpy()[np.random.default_rng(0).permutation(len(d))]

    L = ['O/U PRICE FEATURE (IP_Over) — does the O/U head close its gap to the O/U line?',
         f'{len(d):,} training rows, IP_Over present on {d[OU_PRICE_FEATURE].notna().mean():.1%}',
         'Δ = log-loss per match minus the devigged market\'s (nats); < 0 means better than the price.',
         'w_market / w_model: logistic stack y ~ logit(price) + logit(model); w_model <= 0 = no edge.', '']
    out = {'rows': int(len(d)), 'coverage': float(d[OU_PRICE_FEATURE].notna().mean())}
    print('part 1 ...', flush=True)
    part1(d, base, L, out)
    if not args.skip_replay:
        print('part 2 ...', flush=True)
        part2(d, base, args.cutoff, L, out)
    text = '\n'.join(L) + '\n'
    print('\n' + text)
    print('wrote', write_report('ou_price', out, text))


if __name__ == '__main__':
    main()
