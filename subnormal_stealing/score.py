"""Offline scoring: compares the attacker's recorded guesses against ground
truth, WITHOUT the attacker page itself ever touching ground truth.

The attacker page (attacker.js) only ever POSTs its guesses to
results_log.jsonl via the attacker-origin server; it never reads
truth_<run_id>.json or GET /truth.json on the victim origin. This script is
the separate, after-the-fact grader a researcher runs once trials are done.

It understands both the single-pattern log (one scan per run) and the
dataset/sweep log (many records tagged with patternId / area / samples), and
aggregates accuracy by pattern, by area, and by samples so the numbers are
ready to drop into the report.

Usage:
  python3 score.py                       # score + aggregate every run in this dir
  python3 score.py --run-id <run_id>     # restrict to one run
  python3 score.py --log other.jsonl     # point at a log elsewhere
  python3 score.py --details             # also print every individual record
  python3 score.py --csv out.csv         # write a per-record CSV
  python3 score.py --plot acc.png        # accuracy-vs-area plot (needs matplotlib)
"""

import argparse
import json
import statistics
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent

_TRUTH_CACHE = {}


def load_truth(run_id):
    if run_id in _TRUTH_CACHE:
        return _TRUTH_CACHE[run_id]
    path = ROOT / ('truth_%s.json' % run_id)
    if not path.exists():
        raise SystemExit('No truth file for run %r (expected %s).' % (run_id, path))
    truth = json.loads(path.read_text(encoding='utf-8'))
    size = truth['size']
    by_id = {}
    if 'patterns' in truth:  # dataset format
        for pat in truth['patterns']:
            by_id[pat['id']] = {'label': pat['label'], 'pixels': pat['pixels']}
    if 'pixels' in truth:    # legacy single-pattern format
        by_id[None] = {'label': 'single', 'pixels': truth['pixels']}
    info = {'size': size, 'by_id': by_id}
    _TRUTH_CACHE[run_id] = info
    return info


def score_record(record):
    """Return a flat dict of metrics for one scan record, or None if empty."""
    scan = record.get('scan') or []
    if not scan:
        return None
    truth = load_truth(record['runId'])
    size = truth['size']
    pattern_id = record.get('patternId')  # None for legacy records
    if pattern_id not in truth['by_id']:
        # Fall back to the lone legacy pattern if ids don't line up.
        if None in truth['by_id']:
            pattern_id = None
        else:
            raise SystemExit('Record references pattern %r not in truth for run %s.'
                             % (pattern_id, record['runId']))
    pattern = truth['by_id'][pattern_id]
    pixels = pattern['pixels']

    correct = false_white = false_black = 0
    errors = []
    for entry in scan:
        idx = entry['y'] * size + entry['x']
        actual = 'white' if pixels[idx] else 'black'
        guess = entry['guess']
        if guess == actual:
            correct += 1
        else:
            if actual == 'black':   # guessed white, actually black
                false_white += 1
            else:                    # guessed black, actually white
                false_black += 1
            errors.append({'x': entry['x'], 'y': entry['y'], 'guess': guess,
                           'actual': actual, 'mean_ms': entry.get('mean')})

    calibration = record.get('calibration') or {}
    n = len(scan)
    return {
        'runId': record['runId'],
        'patternId': pattern_id,
        'label': pattern['label'],
        'userAgent': record.get('userAgent'),
        'area': record.get('area', calibration.get('area')),
        'samples': record.get('samples', calibration.get('samples')),
        'calibration_delta_ms': calibration.get('delta'),
        'threshold_ms': calibration.get('threshold'),
        'pixels_scanned': n,
        'correct': correct,
        'accuracy': correct / n,
        'false_white': false_white,
        'false_black': false_black,
        'errors': errors,
    }


def _fmt_pct(x):
    return '%5.1f%%' % (100 * x)


def _mean_std(values):
    if not values:
        return (float('nan'), 0.0)
    if len(values) == 1:
        return (values[0], 0.0)
    return (statistics.mean(values), statistics.pstdev(values))


def print_aggregates(results):
    if not results:
        return
    print('=' * 68)
    print('AGGREGATE  (%d scan records)' % len(results))
    print('=' * 68)

    # By (area, samples)
    by_setting = defaultdict(list)
    for r in results:
        by_setting[(r['area'], r['samples'])].append(r['accuracy'])
    print('\nAccuracy by setting:')
    print('  %-8s %-8s %-9s %-9s %s' % ('area', 'samples', 'patterns', 'mean', 'std'))
    for (area, samples) in sorted(by_setting, key=lambda k: (k[0] or 0, k[1] or 0)):
        accs = by_setting[(area, samples)]
        mean, std = _mean_std(accs)
        print('  %-8s %-8s %-9d %-9s %s'
              % (area, samples, len(accs), _fmt_pct(mean), _fmt_pct(std)))

    # By pattern (averaged over settings); fixtures listed individually,
    # random_* collapsed into one mean +/- std.
    by_label = defaultdict(list)
    for r in results:
        by_label[r['label']].append(r['accuracy'])
    random_accs = []
    fixture_rows = []
    for label in sorted(by_label):
        if label.startswith('random'):
            random_accs.extend(by_label[label])
        else:
            mean, std = _mean_std(by_label[label])
            fixture_rows.append((label, len(by_label[label]), mean, std))
    print('\nAccuracy by pattern:')
    print('  %-16s %-9s %-9s %s' % ('pattern', 'records', 'mean', 'std'))
    for label, count, mean, std in fixture_rows:
        print('  %-16s %-9d %-9s %s' % (label, count, _fmt_pct(mean), _fmt_pct(std)))
    if random_accs:
        mean, std = _mean_std(random_accs)
        print('  %-16s %-9d %-9s %s'
              % ('random (all)', len(random_accs), _fmt_pct(mean), _fmt_pct(std)))

    # Overall confusion + accuracy
    total_px = sum(r['pixels_scanned'] for r in results)
    total_correct = sum(r['correct'] for r in results)
    total_fw = sum(r['false_white'] for r in results)
    total_fb = sum(r['false_black'] for r in results)
    print('\nOverall: %d/%d pixels = %s   (false-white=%d, false-black=%d)'
          % (total_correct, total_px, _fmt_pct(total_correct / total_px), total_fw, total_fb))
    print()


def write_csv(results, path):
    import csv
    cols = ['runId', 'patternId', 'label', 'area', 'samples', 'pixels_scanned',
            'correct', 'accuracy', 'false_white', 'false_black',
            'calibration_delta_ms', 'threshold_ms', 'userAgent']
    with open(path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=cols, extrasaction='ignore')
        writer.writeheader()
        for r in results:
            writer.writerow(r)
    print('Wrote %d rows to %s' % (len(results), path))


def write_plot(results, path):
    try:
        import matplotlib
        matplotlib.use('Agg')
        import matplotlib.pyplot as plt
    except ImportError:
        raise SystemExit('Plotting needs matplotlib (pip install matplotlib).')

    # accuracy vs area, one line per samples value
    by_samples = defaultdict(lambda: defaultdict(list))
    for r in results:
        if r['area'] is None or r['samples'] is None:
            continue
        by_samples[r['samples']][r['area']].append(r['accuracy'])
    if not by_samples:
        raise SystemExit('No records with area+samples to plot.')

    fig, ax = plt.subplots(figsize=(6, 4))
    for samples in sorted(by_samples):
        areas = sorted(by_samples[samples])
        means = [statistics.mean(by_samples[samples][a]) for a in areas]
        ax.plot(areas, [100 * m for m in means], marker='o', label='%s samples' % samples)
    ax.set_xlabel('Inspection area (px)')
    ax.set_ylabel('Mean recovery accuracy (%)')
    ax.set_ylim(0, 100)
    ax.axhline(50, ls='--', lw=0.8, color='gray', label='chance (50%)')
    ax.set_title('Pixel recovery accuracy vs. inspection area')
    ax.legend()
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    print('Wrote plot to %s' % path)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                      formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--log', default=str(ROOT / 'results_log.jsonl'))
    parser.add_argument('--run-id', default=None)
    parser.add_argument('--details', action='store_true',
                        help='Print every individual scan record, not just aggregates.')
    parser.add_argument('--csv', default=None, help='Write a per-record CSV here.')
    parser.add_argument('--plot', default=None, help='Write an accuracy-vs-area plot here.')
    args = parser.parse_args()

    log_path = Path(args.log)
    if not log_path.exists():
        raise SystemExit('No results log at %s.' % log_path)

    results = []
    with log_path.open(encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            if args.run_id and record.get('runId') != args.run_id:
                continue
            scored = score_record(record)
            if scored is not None:
                results.append(scored)

    if not results:
        print('No scan records found (scan list was empty, or filters matched nothing).')
        return

    if args.details:
        for r in results:
            print('run %s  pattern %s (%s)  area=%s samples=%s'
                  % (r['runId'], r['patternId'], r['label'], r['area'], r['samples']))
            print('  calibration delta: %s ms  threshold: %s ms'
                  % (r['calibration_delta_ms'], r['threshold_ms']))
            print('  accuracy: %d/%d = %s  (false-white=%d false-black=%d)'
                  % (r['correct'], r['pixels_scanned'], _fmt_pct(r['accuracy']),
                     r['false_white'], r['false_black']))
            if r['errors']:
                print('  wrong: %s' % r['errors'])
            print()

    print_aggregates(results)

    if args.csv:
        write_csv(results, args.csv)
    if args.plot:
        write_plot(results, args.plot)


if __name__ == '__main__':
    main()
