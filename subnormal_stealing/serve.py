"""Attacker + victim origins for the subnormal pixel-stealing demo.

Basic run (one random pattern, same as before):
    python3 subnormal_stealing/serve.py

Dataset run (named fixtures + a batch of random patterns, for sweeping):
    python3 subnormal_stealing/serve.py --patterns fixtures,random:10
    python3 subnormal_stealing/serve.py --patterns checkerboard,all_white,random:20 --fill 0.5 --seed 1
    python3 subnormal_stealing/serve.py --size 8 --patterns fixtures

The victim origin serves one pattern at a time, chosen by ?id=<id>.
The attacker origin never sees the pixels or the human-readable labels; it only
gets an opaque list of pattern ids from /manifest.json so it can iterate. The
ground truth (labels + pixels) is written to truth_<run_id>.json for score.py.
"""

import argparse
import errno
import json
import secrets
import socketserver
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

ROOT = Path(__file__).resolve().parent
RESULTS_LOG = ROOT / 'results_log.jsonl'


class ThreadingHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True


# --------------------------------------------------------------------------
# Pattern library. Each pattern is a flat list of size*size values (0/1),
# row-major so index = y*size + x, matching score.py and the victim SVG.
# --------------------------------------------------------------------------

# 8x8 letter glyphs. '#' = white (1), '.' = black (0).
_GLYPHS = {
    'letter_T': [
        '########',
        '...##...',
        '...##...',
        '...##...',
        '...##...',
        '...##...',
        '...##...',
        '...##...',
    ],
    'letter_X': [
        '#......#',
        '.#....#.',
        '..#..#..',
        '...##...',
        '...##...',
        '..#..#..',
        '.#....#.',
        '#......#',
    ],
    'letter_H': [
        '#......#',
        '#......#',
        '#......#',
        '########',
        '########',
        '#......#',
        '#......#',
        '#......#',
    ],
    'letter_O': [
        '.######.',
        '#......#',
        '#......#',
        '#......#',
        '#......#',
        '#......#',
        '#......#',
        '.######.',
    ],
}


def _glyph_to_pixels(rows):
    return [1 if ch == '#' else 0 for row in rows for ch in row]


def _generative_fixtures(size):
    """Fixtures that scale to any grid size."""
    n = size * size

    def grid(fn):
        return [1 if fn(i % size, i // size) else 0 for i in range(n)]

    fixtures = [
        ('all_black', grid(lambda x, y: False)),
        ('all_white', grid(lambda x, y: True)),
        ('checkerboard', grid(lambda x, y: (x + y) % 2 == 0)),
        ('v_stripes', grid(lambda x, y: x % 2 == 0)),
        ('h_stripes', grid(lambda x, y: y % 2 == 0)),
        ('diagonal', grid(lambda x, y: x == y)),
        ('border', grid(lambda x, y: x == 0 or y == 0 or x == size - 1 or y == size - 1)),
        ('cross', grid(lambda x, y: x == size // 2 or y == size // 2)),
        ('left_half', grid(lambda x, y: x < size // 2)),
    ]
    return fixtures


def _random_pattern(size, fill, rng):
    """A random pattern with exactly round(fill*n) white pixels, shuffled."""
    n = size * size
    whites = int(round(fill * n))
    whites = max(0, min(n, whites))
    pixels = [1] * whites + [0] * (n - whites)
    rng.shuffle(pixels)
    return pixels


def build_dataset(size, spec, fill, seed):
    """Turn a comma-separated spec into [(label, pixels), ...].

    Tokens: 'fixtures', any single fixture name, '8x8-letters', or 'random:K'.
    """
    rng = secrets.SystemRandom() if seed is None else __import__('random').Random(seed)
    generative = dict(_generative_fixtures(size))
    dataset = []
    rand_counter = 0

    for token in spec.split(','):
        token = token.strip()
        if not token:
            continue
        if token == 'fixtures':
            for label, pixels in _generative_fixtures(size):
                dataset.append((label, pixels))
            if size == 8:
                for label in _GLYPHS:
                    dataset.append((label, _glyph_to_pixels(_GLYPHS[label])))
        elif token == 'letters' or token == '8x8-letters':
            if size != 8:
                raise SystemExit('Letter glyphs are only defined for --size 8.')
            for label in _GLYPHS:
                dataset.append((label, _glyph_to_pixels(_GLYPHS[label])))
        elif token.startswith('random:'):
            try:
                k = int(token.split(':', 1)[1])
            except ValueError:
                raise SystemExit('Bad random spec %r; use random:K.' % token)
            for _ in range(k):
                dataset.append(('random_%02d' % rand_counter, _random_pattern(size, fill, rng)))
                rand_counter += 1
        elif token in generative:
            dataset.append((token, generative[token]))
        elif token in _GLYPHS:
            if size != 8:
                raise SystemExit('Glyph %r is only defined for --size 8.' % token)
            dataset.append((token, _glyph_to_pixels(_GLYPHS[token])))
        else:
            raise SystemExit('Unknown pattern token %r. Known: fixtures, letters, '
                             'random:K, %s.' % (token, ', '.join(sorted(generative))))

    if not dataset:
        raise SystemExit('Empty dataset; check --patterns.')
    return dataset


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def victim_html(pixels, size):
    """One SVG unit is one CSS pixel: a size x size black grid with white rects."""
    rects = ''.join(
        '<rect x="%d" y="%d" width="1" height="1" fill="white"/>' % (i % size, i // size)
        for i, value in enumerate(pixels) if value
    )
    return ('''<!doctype html><meta charset="utf-8"><title>Victim</title>
<style>html,body{margin:0;overflow:hidden;background:black}svg{display:block}</style>
<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" viewBox="0 0 %d %d"
shape-rendering="crispEdges"><rect width="%d" height="%d" fill="black"/>%s</svg>
<script>parent.postMessage('fixture-ready', 'http://127.0.0.1:8000');</script>'''
            % (size, size, size, size, size, size, rects)).encode()


def handler(role, patterns_by_id, default_id, size, manifest_json, run_id):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, body, content_type='text/html; charset=utf-8', status=200):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(body)

        def _pattern_id_from_query(self):
            query = parse_qs(urlsplit(self.path).query)
            ids = query.get('id')
            if ids and ids[0] in patterns_by_id:
                return ids[0]
            return default_id

        def do_GET(self):
            path = urlsplit(self.path).path
            if role == 'victim' and path == '/':
                pid = self._pattern_id_from_query()
                self._send(victim_html(patterns_by_id[pid]['pixels'], size))
            elif role == 'victim' and path == '/truth.json':
                pid = self._pattern_id_from_query()
                body = json.dumps({'size': size, 'id': pid,
                                   'pixels': patterns_by_id[pid]['pixels']}).encode()
                self._send(body, content_type='application/json; charset=utf-8')
            elif role == 'attacker' and path in ('/', '/attacker.js'):
                filename = 'index.html' if path == '/' else 'attacker.js'
                body = (ROOT / filename).read_bytes()
                if path == '/':
                    body = body.replace(b'__RUN_ID__', run_id.encode())
                content_type = ('text/javascript; charset=utf-8' if path == '/attacker.js'
                                else 'text/html; charset=utf-8')
                self._send(body, content_type=content_type)
            elif role == 'attacker' and path == '/manifest.json':
                self._send(manifest_json, content_type='application/json; charset=utf-8')
            else:
                self.send_error(404)

        def do_POST(self):
            path = urlsplit(self.path).path
            if role == 'attacker' and path == '/results':
                length = int(self.headers.get('Content-Length', 0))
                raw = self.rfile.read(length) if length else b''
                try:
                    record = json.loads(raw.decode('utf-8'))
                except (ValueError, UnicodeDecodeError):
                    self.send_error(400, 'Invalid JSON')
                    return
                record['receivedAt'] = datetime.now(timezone.utc).isoformat()
                record['runId'] = run_id
                with RESULTS_LOG.open('a', encoding='utf-8') as f:
                    f.write(json.dumps(record) + '\n')
                self._send(b'{"ok":true}', content_type='application/json; charset=utf-8')
            else:
                self.send_error(404)

        def log_message(self, fmt, *args):
            pass

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                      formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--size', type=int, default=8, help='Grid is size x size (default 8).')
    parser.add_argument('--patterns', default='random:1',
                        help="Comma spec: 'fixtures', 'letters', 'random:K', or a fixture name. "
                             "Default 'random:1' reproduces the original single random pattern.")
    parser.add_argument('--fill', type=float, default=0.5,
                        help='White fraction for random patterns (default 0.5).')
    parser.add_argument('--seed', type=int, default=None,
                        help='Seed random patterns for reproducibility (default: unseeded).')
    args = parser.parse_args()

    if args.size < 1 or args.size > 64:
        raise SystemExit('--size must be between 1 and 64.')

    dataset = build_dataset(args.size, args.patterns, args.fill, args.seed)
    run_id = secrets.token_hex(8)

    patterns_by_id = {}
    manifest_ids = []
    truth_patterns = []
    for label, pixels in dataset:
        pid = secrets.token_hex(6)
        patterns_by_id[pid] = {'label': label, 'pixels': pixels}
        manifest_ids.append(pid)
        truth_patterns.append({'id': pid, 'label': label, 'pixels': pixels})
    default_id = manifest_ids[0]

    # Attacker-visible manifest: ids only, NO labels, NO pixels.
    manifest_json = json.dumps({'runId': run_id, 'size': args.size,
                                'ids': manifest_ids}).encode()

    # Ground truth for the offline grader (labels + pixels).
    truth_path = ROOT / ('truth_%s.json' % run_id)
    truth_path.write_text(json.dumps({'runId': run_id, 'size': args.size,
                                       'patterns': truth_patterns}), encoding='utf-8')

    servers = []
    try:
        for port, role in ((8000, 'attacker'), (8001, 'victim')):
            try:
                servers.append(ThreadingHTTPServer(
                    ('127.0.0.1', port),
                    handler(role, patterns_by_id, default_id, args.size, manifest_json, run_id)))
            except OSError as error:
                if error.errno == errno.EADDRINUSE:
                    raise SystemExit('Port %d is already in use. Stop the other server with '
                                     'Ctrl+C, then retry.' % port) from None
                raise
        for server in servers:
            threading.Thread(target=server.serve_forever, daemon=True).start()
        print('Attacker: http://127.0.0.1:8000', flush=True)
        print('Victim:   http://127.0.0.1:8001', flush=True)
        print('Run ID:   %s' % run_id, flush=True)
        print('Grid:     %dx%d' % (args.size, args.size), flush=True)
        print('Patterns: %d (%s)' % (len(dataset), ', '.join(label for label, _ in dataset)), flush=True)
        print('Truth file:  %s' % truth_path, flush=True)
        print('Results log: %s' % RESULTS_LOG, flush=True)
        print('Ctrl+C to stop. Restart creates a new dataset and a new run ID.', flush=True)
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        for server in servers:
            server.server_close()


if __name__ == '__main__':
    main()
