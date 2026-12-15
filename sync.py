#!/usr/bin/env python3
"""Refresh a watched agentgateway model catalog from private inventory routes."""
import argparse
import fcntl
import fnmatch
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

MAX_BYTES = 8 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = build_opener(ProxyHandler({}), NoRedirect())


def fetch(base, provider, key):
    headers = {'Accept': 'application/json'}
    if key:
        headers['Authorization'] = f'Bearer {key}'
    request = Request(f'{base}/upstream/{provider}/v1/models', headers=headers)
    with OPENER.open(request, timeout=15) as response:
        if response.status != 200 or response.headers.get('Content-Range'):
            raise ValueError('expected a complete inventory')
        if re.search(r'\brel\s*=\s*"?next\b', response.headers.get('Link', ''), re.I):
            raise ValueError('paginated inventory not supported')
        body = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError('response too large')
    data = json.loads(body)
    if not isinstance(data, dict) or not isinstance(data.get('data'), list):
        raise ValueError('expected a model list')
    if any(data.get(k) for k in ('has_more', 'hasMore', 'next', 'next_page', 'nextPage', 'next_cursor')):
        raise ValueError('paginated inventory not supported')
    ids = set()
    for row in data['data']:
        name = row.get('id') if isinstance(row, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r'[!-~]{1,512}', name) or '*' in name:
            raise ValueError('invalid model ID')
        ids.add(name)
    if not ids:
        raise ValueError('unexpected empty inventory')
    return ids


def load(path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return default


def publish(path, catalog):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as out:
            tmp = Path(out.name)
            json.dump(catalog, out, indent=2, sort_keys=True)
            out.write('\n')
            out.flush()
            os.fsync(out.fileno())
        tmp.replace(path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def filters(path, providers):
    rules = load(path, {})
    if not isinstance(rules, dict) or set(rules) - set(providers):
        raise ValueError('filters must be keyed by configured provider')
    for rule in rules.values():
        if not isinstance(rule, dict) or set(rule) - {'include', 'exclude'}:
            raise ValueError('expected include/exclude filters')
        for patterns in rule.values():
            if not isinstance(patterns, list) or not all(isinstance(x, str) for x in patterns):
                raise ValueError('filters must be lists of glob strings')
    return rules


def reconcile(path, rules, providers, base, key, dry_run):
    old = load(path, {'providers': {}})
    if not isinstance(old, dict) or set(old) != {'providers'} or not isinstance(old['providers'], dict):
        raise ValueError('not a sync-owned catalog')
    previous = old['providers']
    if set(previous) - set(providers):
        raise ValueError('catalog includes unconfigured providers; use a fresh output file or back up and reset this one')
    for entry in previous.values():
        if (not isinstance(entry, dict) or set(entry) != {'models'}
                or not isinstance(entry['models'], dict)
                or any(value != {} for value in entry['models'].values())):
            raise ValueError('not a sync-owned catalog')
    current = previous.copy()
    failed = False
    for provider in providers:
        before = set(previous.get(provider, {}).get('models', {}))
        try:
            ids = fetch(base, provider, key)
        except (OSError, ValueError, HTTPException) as exc:
            reason = f'HTTP {exc.code}' if isinstance(exc, HTTPError) else type(exc).__name__
            print(f'{provider}: fetch failed ({reason}); retaining {len(before)} models', flush=True)
            failed = True
            continue
        rule = rules.get(provider, {})
        selected = {name for name in ids
                    if any(fnmatch.fnmatchcase(name, pat) for pat in rule.get('include', ['*']))
                    and not any(fnmatch.fnmatchcase(name, pat) for pat in rule.get('exclude', []))}
        current[provider] = {'models': {name: {} for name in selected}}
        print(f'{provider}: {len(selected)} selected, {len(ids - selected)} excluded', flush=True)
        for sign, names in (('+', selected - before), ('-', before - selected)):
            for name in sorted(names):
                print(f'  {sign} {provider}/{name}', flush=True)
    updated = {'providers': current}
    if updated != old and not dry_run:
        publish(path, updated)
        print('Catalog updated', flush=True)
    return 1 if failed else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true')
    mode.add_argument('--watch', action='store_true')
    args = parser.parse_args()
    providers = [x.strip() for x in os.environ.get('SYNC_PROVIDERS', '').split(',')]
    if (any(not re.fullmatch(r'[a-z0-9][a-z0-9._-]*', name) for name in providers)
            or len(providers) != len(set(providers))):
        parser.error('SYNC_PROVIDERS must contain unique comma-separated provider names')
    base = os.environ.get('GATEWAY_URL', 'http://agentgateway:4001').rstrip('/')
    key = os.environ.get('DISCOVERY_API_KEY')
    try:
        interval = int(os.environ.get('SYNC_INTERVAL_SECONDS', '86400'))
    except ValueError:
        parser.error('SYNC_INTERVAL_SECONDS must be an integer')
    if interval < 60:
        parser.error('SYNC_INTERVAL_SECONDS must be at least 60')
    path = Path(os.environ.get('CATALOG_PATH', '/catalog/discovered-models.json'))
    rules_path = Path(os.environ.get('FILTERS_PATH', '/catalog/filters.json'))
    while True:
        try:
            rules = filters(rules_path, providers)
            if args.dry_run:
                code = reconcile(path, rules, providers, base, key, dry_run=True)
            else:
                with path.with_name(path.name + '.lock').open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    code = reconcile(path, rules, providers, base, key, dry_run=False)
        except ValueError as exc:
            # Do not echo JSON parsing details or upstream response bodies.
            detail = str(exc) if not isinstance(exc, json.JSONDecodeError) else 'invalid JSON'
            print(f'Catalog sync failed: {detail}', file=sys.stderr, flush=True)
            code = 2
        except OSError as exc:
            print(f'Catalog sync failed ({type(exc).__name__}); check mounts or concurrent sync',
                  file=sys.stderr, flush=True)
            code = 2
        if not args.watch:
            return code
        time.sleep(interval)


if __name__ == '__main__':
    sys.exit(main())
