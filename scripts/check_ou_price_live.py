"""Football O/U price feature, live verdict: did IP_Over help on unseen matches?

The O/U head gained IP_Over (the devigged O/U 2.5 price) on 2026-12-06, after
scripts/experiment_ou_price.py measured it offline. This is the forward check,
on matches played after the retrain, so no head here has seen their results.

Three O/U heads are replayed through the real serve path
(experiment_serve_replay.ReplayPredictor: history truncated per slate, ELO as
of each slate, the predictions CSV intercepted) over every slate from --since:

  current   models/                               deployed, with IP_Over
  control   models/_ou_control_20261206/          the same recipe, rows and params
                                                  minus IP_Over (fit on the same
                                                  frame; the with-price refit
                                                  reproduced the deployed model)
  previous  models/_backup_20261206_pre_ip_over/  what served before (fit 2026-11-06)

current - control isolates the feature. current - previous is the change as
shipped: the feature plus a month more training data. Each is scored per match
against the outcome and the devigged Flashscore O/U price, and as a paired
difference with a bootstrap 95% CI. The verdict is on current - control.

Standings come from today's snapshot for every slate. All three heads share
that, so the paired comparison is clean; against the market it slightly
flatters all three.

Usage:
    python3 scripts/check_ou_price_live.py                     # slates since 2026-12-07
    python3 scripts/check_ou_price_live.py --since 2026-11-20  # code-path test (in-sample)
Writes output/experiments/ou_price_live_<ts>.{json,txt}. Writes nothing deployed.
"""
import argparse
import json
import os
import sys

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from audit_common import _dated_files, boot_ci, ll2, load_live_settled, write_report  # noqa: E402
import experiment_serve_replay as R  # noqa: E402  (sets sys.path, chdir, read-only resolver)

from model_registry import load_ou_model  # noqa: E402
from predict_matches import MatchPredictor  # noqa: E402

ARMS = {
    'current': 'models',
    'control': 'models/_ou_control_20261206',
    'previous': 'models/_backup_20261206_pre_ip_over',
}
RETRAINED = '2026-12-06'      # slates after this are unseen by every head
DEPLOYED_FROM = '2026-12-09'  # first slate predicted by the current model (7-8 Dec used the previous one)
MIN_MATCHES = 300             # ~400 needed to resolve the offline effect (-0.006 nats); below 300, no verdict


def load_arm(models_dir):
    model, family = load_ou_model(models_dir)
    feats = json.load(open(os.path.join(models_dir, 'features_ou.json')))
    cats = []
    if family == 'xgboost' and 'league_cat' in feats:
        cats = MatchPredictor._load_model_league_categories(os.path.join(models_dir, 'xgb_model_ou.json'))
    return model, feats, cats


class Composite:
    """Stands in for the predictor's O/U head: returns the current head's λ, so
    the serve path runs exactly as deployed, and records every arm's λ."""

    def __init__(self, pred, arms):
        self.pred, self.arms, self.sink = pred, arms, []

    def predict(self, X):
        lam = {}
        for name, (model, feats, cats) in self.arms.items():
            xi = X[feats].copy()
            if cats:
                # Each head is encoded against its own training categories.
                xi['league_cat'] = pd.Categorical(xi['league_cat'].astype('string'), categories=cats)
            lam[name] = float(model.predict(xi)[0])
        self.sink.append(lam)
        self.pred.rec_ou.append((X.iloc[0].to_dict(), lam['current']))
        return np.array([lam['current']])


def p_over(lam):
    lam = np.asarray(lam, dtype=float)
    return 1 - np.exp(-lam) * (1 + lam + lam ** 2 / 2)


def paired(a, b, y):
    d = ll2(a, y) - ll2(b, y)
    lo, hi = boot_ci(d)
    return float(d.mean()), float(lo), float(hi)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--since', default='2026-12-07', help='first slate (default: first after the retrain)')
    args = ap.parse_args()

    arms, missing = {}, []
    for name, path in ARMS.items():
        if os.path.exists(os.path.join(path, 'features_ou.json')):
            arms[name] = load_arm(path)
        else:
            missing.append(f'{name} ({path})')
    if 'current' not in arms or 'control' not in arms:
        sys.exit(f'cannot run: missing {missing}')

    slates = {d: p for d, p in _dated_files('matches', 'json').items() if d >= args.since}
    preds = _dated_files('predictions', 'csv')
    slates = {d: p for d, p in slates.items() if d in preds}
    L = []
    P = L.append
    out = {'since': args.since, 'slates': len(slates), 'missing_arms': missing}
    P(f'FOOTBALL O/U PRICE FEATURE — live check, slates since {args.since}')
    if args.since <= RETRAINED:
        P(f'  NOTE: slates up to {RETRAINED} were in the current/control training data — in-sample, not a verdict.')
    if missing:
        P(f'  arms missing, skipped: {", ".join(missing)}')
    if not slates:
        P('  no slates with a predictions file yet.')
        return finish(L, out)

    print(f'{len(slates)} slates; loading replay predictor ...', flush=True)
    pred = R.ReplayPredictor('data_sets/MatchHistory')
    pred.features_ou = list(dict.fromkeys(f for _, (_, feats, _) in arms.items() for f in feats))
    comp = Composite(pred, arms)
    pred.model_ou = comp
    elo = R.elo_asof(pred.full_history, list(slates))
    parts = []
    for d, path in sorted(slates.items()):
        comp.sink = []
        res = pred.run_slate(d, path, elo=elo[d])
        if res.empty:
            continue
        for name in arms:
            res[f'p_{name}'] = p_over([s[name] for s in comp.sink])
        parts.append(res)
    if not parts:
        P('  no predictions produced.')
        return finish(L, out)
    rep = pd.concat(parts, ignore_index=True)

    key = ['slate', 'Home Team', 'Away Team']
    live = load_live_settled()
    m = live[key + ['League', 'over', 'mkt_over', 'Over % (raw)']].dropna(subset=['mkt_over'])
    m = m.merge(rep.drop_duplicates(key)[key + [f'p_{n}' for n in arms]], on=key)
    m['grp'] = m['League'].map(R.league_group)
    P(f'  {len(slates)} slates, {len(rep)} predictions, {len(m)} settled with an O/U price')
    out['n'] = int(len(m))

    # Fidelity: does the replay reproduce what production logged (2dp)?
    for name, sel in (('current', m['slate'] >= DEPLOYED_FROM), ('previous', m['slate'] < DEPLOYED_FROM)):
        s = m[sel]
        if name in arms and len(s):
            err = (s[f'p_{name}'] - s['Over % (raw)']).abs()
            P(f'  fidelity, {name} vs logged Over % (raw), {len(s)} matches: median |err| {err.median():.4f}, '
              f'within 0.02: {(err <= 0.02).mean():.0%}')
    P('')
    if m.empty:
        P('  nothing settled yet.')
        return finish(L, out)

    P('Δ = log-loss per match minus the devigged market\'s (nats); < 0 = better than the price.')
    hdr = f'{"group":<6} {"n":>5}' + ''.join(f' {n + " Δ mkt":>14}' for n in arms)
    hdr += f' {"current−control":>16} {"95% CI":>20}'
    if 'previous' in arms:
        hdr += f' {"current−previous":>17} {"95% CI":>20}'
    P(hdr)
    out['groups'] = {}
    for g in ['main', 'extra', 'cups', 'all']:
        s = m if g == 'all' else m[m['grp'] == g]
        if len(s) < 20:
            continue
        y, mk = s['over'].to_numpy(), s['mkt_over'].to_numpy()
        row = {'n': int(len(s))}
        line = f'{g:<6} {len(s):>5}'
        for n in arms:
            row[n] = paired(s[f'p_{n}'], mk, y)[0]
            line += f' {row[n]:>+14.5f}'
        row['cur_ctrl'] = paired(s['p_current'], s['p_control'], y)
        line += f' {row["cur_ctrl"][0]:>+16.5f} [{row["cur_ctrl"][1]:+.5f}, {row["cur_ctrl"][2]:+.5f}]'
        if 'previous' in arms:
            row['cur_prev'] = paired(s['p_current'], s['p_previous'], y)
            line += f' {row["cur_prev"][0]:>+17.5f} [{row["cur_prev"][1]:+.5f}, {row["cur_prev"][2]:+.5f}]'
        out['groups'][g] = row
        P(line)

    lg = lambda p: np.log(np.clip(p, 1e-3, 1 - 1e-3) / (1 - np.clip(p, 1e-3, 1 - 1e-3)))
    if len(m) >= MIN_MATCHES and m['over'].nunique() == 2:
        w = LogisticRegression(C=1e6).fit(np.c_[lg(m['mkt_over']), lg(m['p_current'])], m['over']).coef_[0]
        out['stack'] = {'w_market': float(w[0]), 'w_model': float(w[1])}
        P(f'stacking y ~ logit(market) + logit(current): w_market {w[0]:+.3f}, w_model {w[1]:+.3f}'
          '  (w_model <= 0: no edge over the price)')

    a = out['groups'].get('all')
    if a is None or a['n'] < MIN_MATCHES:
        verdict = f'not judged: {0 if a is None else a["n"]} settled matches, fewer than {MIN_MATCHES}'
    elif a['cur_ctrl'][2] < 0:
        verdict = 'the price feature HELPS on live matches (current beats control, CI below zero)'
    elif a['cur_ctrl'][1] > 0:
        verdict = 'the price feature HURTS on live matches (current worse than control, CI above zero)'
    else:
        verdict = 'no measurable effect yet (current − control CI spans zero)'
    out['verdict'] = verdict
    P('')
    P(f'VERDICT: {verdict}.')
    P('Offline expectation (scripts/experiment_ou_price.py): current − control about −0.006 nats.')
    return finish(L, out)


def finish(L, out):
    if 'verdict' not in out:          # an early exit: nothing settled to score
        out['verdict'] = 'not judged: no settled matches yet'
        L += ['', f'VERDICT: {out["verdict"]}.']
    text = '\n'.join(L) + '\n'
    print(text)
    print('wrote', write_report('ou_price_live', out, text))


if __name__ == '__main__':
    main()
