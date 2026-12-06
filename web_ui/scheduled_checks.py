"""One-shot dated checks that the web server runs by itself (2026-12-06).

Each job in JOBS runs once, on the first scheduler tick at or after its `due`
time. Its steps run in order as subprocesses, so a crash in a check cannot take
the server down, and each is registered in the server's TASKS as 'checks' so
/status shows it running. A step's output goes to logs/<job>_<step>.txt; the
`VERDICT:` and `wrote <report>` lines the check scripts print are kept in
output/scheduled_checks/<job>.json. The landing page reads that file through
`summary()`: a pending job shows its due date, a finished one its verdicts and
full reports, until SHOW_DONE_DAYS after it ran.

Started from app.py's __main__ as a daemon thread next to the auto-cashout
loop, so it runs only while the server does. A job interrupted by a restart
is run again; a failed job is retried after RETRY_AFTER_H, at most
MAX_ATTEMPTS times. To add a check, append a job to JOBS.
"""
import datetime
import json
import logging
import os
import re
import subprocess
import sys
import time

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_DIR = os.path.join(PROJECT_ROOT, 'output', 'scheduled_checks')
LOG_DIR = os.path.join(PROJECT_ROOT, 'logs')
TICK_S = 600
RETRY_AFTER_H = 24
MAX_ATTEMPTS = 3
SHOW_DONE_DAYS = 30
REPORT_MAX_CHARS = 20000

JOBS = [{
    # Decisions deferred on 2026-12-06 until enough post-change data exists.
    # --since 2026-12-07 = the first slate after that day's changes.
    'id': 'january_2027',
    'title': 'January checks',
    'due': '2027-01-11 09:00',
    'steps': [
        {'key': 'euroleague', 'label': 'Euroleague moneyline vs the price',
         'argv': ['scripts/report_euroleague_ml.py', '--since', '2026-12-07']},
        {'key': 'football', 'label': 'Football O/U price feature, live',
         'argv': ['scripts/check_ou_price_live.py', '--since', '2026-12-07']},
    ],
}]

log = logging.getLogger('scheduled_checks')


def _now():
    return datetime.datetime.now()


def _due(job):
    return datetime.datetime.strptime(job['due'], '%Y-%m-%d %H:%M')


def _state_path(job_id):
    return os.path.join(STATE_DIR, f'{job_id}.json')


def _load(job_id):
    try:
        with open(_state_path(job_id)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {'status': 'pending', 'attempts': 0}


def _save(job_id, state):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = _state_path(job_id) + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, _state_path(job_id))


def _is_due(job, now):
    if now < _due(job):
        return False
    st = _load(job['id'])
    if st.get('status') == 'pending':
        return True
    if st.get('status') == 'failed' and st.get('attempts', 0) < MAX_ATTEMPTS:
        last = datetime.datetime.fromisoformat(st.get('finished') or st.get('started'))
        return now - last >= datetime.timedelta(hours=RETRY_AFTER_H)
    return False


def _last_match(pattern, text):
    found = re.findall(pattern, text, flags=re.M)
    return found[-1].strip() if found else None


def run_job(job, tasks=None):
    """Run every step of `job` now and record the outcome. Returns the state."""
    st = _load(job['id'])
    st.update(status='running', started=_now().isoformat(timespec='seconds'),
              finished=None, attempts=st.get('attempts', 0) + 1, results={})
    _save(job['id'], st)
    os.makedirs(LOG_DIR, exist_ok=True)
    ok = True
    for step in job['steps']:
        out_path = os.path.join(LOG_DIR, f"{job['id']}_{step['key']}.txt")
        with open(out_path, 'w') as out:
            proc = subprocess.Popen([sys.executable] + step['argv'], cwd=PROJECT_ROOT,
                                    stdout=out, stderr=subprocess.STDOUT)
            if tasks is not None:
                tasks['checks'] = {'process': proc, 'start_time': _now(),
                                   'log': os.path.basename(out_path)}
            rc = proc.wait()
        with open(out_path, errors='replace') as f:
            text = f.read()
        verdict = _last_match(r'VERDICT:\s*(.+?)\.?\s*$', text)
        report = _last_match(r'^wrote (.+)$', text)
        st['results'][step['key']] = {
            'rc': rc,
            'verdict': (f'failed (exit {rc})' if rc else (verdict or 'no verdict line')),
            'report': os.path.relpath(report + '.txt', PROJECT_ROOT) if report else None,
            'log': os.path.relpath(out_path, PROJECT_ROOT),
        }
        ok = ok and rc == 0
    st['status'] = 'done' if ok else 'failed'
    st['finished'] = _now().isoformat(timespec='seconds')
    _save(job['id'], st)
    return st


def loop(tasks=None):
    """Scheduler thread body. Never returns; each tick is guarded."""
    for job in JOBS:                 # a 'running' job here was cut off by a restart
        st = _load(job['id'])
        if st.get('status') == 'running':
            st['status'] = 'pending'
            _save(job['id'], st)
    pending = [f"{j['id']} due {j['due']}" for j in JOBS if _load(j['id']).get('status') != 'done']
    log.warning('scheduled checks: %s', '; '.join(pending) or 'nothing pending')
    while True:
        try:
            for job in JOBS:
                if _is_due(job, _now()):
                    log.warning('scheduled check %s starting', job['id'])
                    st = run_job(job, tasks)
                    log.warning('scheduled check %s %s: %s', job['id'], st['status'],
                                {k: v['verdict'] for k, v in st['results'].items()})
        except Exception as e:
            log.warning('scheduled checks tick failed: %s', e)
        time.sleep(TICK_S)


def summary(now=None):
    """Jobs for the landing page: pending ones, and finished ones for
    SHOW_DONE_DAYS after they ran, each with its steps' verdicts and reports."""
    now = now or _now()
    out = []
    for job in JOBS:
        st = _load(job['id'])
        status = st.get('status', 'pending')
        finished = st.get('finished')
        if status == 'done' and finished and \
                now - datetime.datetime.fromisoformat(finished) > datetime.timedelta(days=SHOW_DONE_DAYS):
            continue
        steps = []
        for step in job['steps']:
            res = (st.get('results') or {}).get(step['key'], {})
            text = None
            if res.get('report'):
                try:
                    with open(os.path.join(PROJECT_ROOT, res['report']), errors='replace') as f:
                        text = f.read(REPORT_MAX_CHARS)
                except OSError:
                    text = None
            steps.append({'label': step['label'], 'verdict': res.get('verdict'),
                          'report': res.get('report'), 'report_text': text, 'log': res.get('log')})
        out.append({'id': job['id'], 'title': job['title'], 'status': status,
                    'due': _due(job).strftime('%-d %b %Y, %H:%M'),
                    'finished': finished.replace('T', ' ')[:16] if finished else None,
                    'attempts': st.get('attempts', 0), 'max_attempts': MAX_ATTEMPTS,
                    'steps': steps})
    return out
