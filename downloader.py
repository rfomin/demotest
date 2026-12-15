#!/usr/bin/env python3
import sys
import re
import json
import time
import hashlib
import threading
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path, PurePath
from zipfile import ZipFile

API = 'https://dsdarchive.com/api'
USER_AGENT = 'demotest/1.0'
EXTRACT_DIR = 'extract'
DOWNLOAD_DIR = 'downloads'
DEH_SUFFIXES = ('.deh', '.bex')
SINGLE_LEVEL = re.compile(r'^(?:Map \d+[a-z]?|E\d+M\d+[a-z]?)$', re.I)
ZDOOM = re.compile(r'\b(gzdoom|lzdoom|qzdoom|zdoom|zandronum|skulltag)\b', re.I)
COMPLEVEL = re.compile(r'cl(\d+)', re.I)
VANILLA_IWADS = {'doom': 3, 'tnt': 4, 'plutonia': 4}

WADS = {}


class RateLimiter:
    def __init__(self, delay):
        self.delay = delay
        self.lock = threading.Lock()
        self.next = 0.0

    def wait(self):
        if self.delay <= 0:
            return
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next)
            self.next = at + self.delay
        if at > now:
            time.sleep(at - now)


def request(url, opts):
    for attempt in range(opts.retries):
        opts.limiter.wait()
        try:
            req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
            with urllib.request.urlopen(req, timeout=opts.timeout) as stream:
                return stream.read()
        except Exception as error:
            if attempt + 1 >= opts.retries:
                raise
            print('retry %s (%s)' % (url, error))
            time.sleep(max(opts.delay, 0.5) * (2 ** attempt))


def api(path, opts, **params):
    query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    url = '%s/%s?%s' % (API, path, query) if query else '%s/%s' % (API, path)
    cache = Path(DOWNLOAD_DIR, 'api', hashlib.sha1(url.encode()).hexdigest() + '.json')
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(request(url, opts))
    return json.loads(cache.read_text())


def download(url, opts):
    name = '_'.join(Path(urllib.parse.urlparse(url).path).parts[-3:])
    path = Path(DOWNLOAD_DIR, name)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(request(url, opts))
    return path


def wad_info(short, opts):
    if short not in WADS:
        try:
            WADS[short] = api('wads/' + urllib.parse.quote(short, safe=''), opts)
        except Exception as error:
            print('wad %s: %s' % (short, error))
            WADS[short] = {}
    return WADS[short]


def extract(zipname, target, suffixes):
    names = []
    with ZipFile(zipname) as zf:
        for member in zf.namelist():
            name = PurePath(member).name
            if member.endswith('/') or not name.lower().endswith(suffixes):
                continue
            target.mkdir(parents=True, exist_ok=True)
            with zf.open(member) as stream:
                with open(Path(target, name), 'wb') as out:
                    out.write(stream.read())
            names.append(name)
    return names


def date_of(record):
    return (record.get('date') or record.get('upload_date') or '')[:10]


def upload_of(record):
    return (record.get('upload_date') or record.get('date') or '')[:10]


def complevel_of(record, info):
    match = COMPLEVEL.search(record.get('engine') or '')
    if match:
        return int(match.group(1))
    return VANILLA_IWADS.get(info.get('iwad', ''), 2)


def is_multilevel(level):
    return bool(level) and not SINGLE_LEVEL.match(level)


def skip_reason(record, opts):
    if ZDOOM.search(record.get('engine') or ''):
        return 'zdoom'
    date = date_of(record)
    if opts.date_to and date and date > opts.date_to:
        return 'too new'
    if opts.date_from and date and date < opts.date_from:
        return 'too old'
    level = record.get('level') or ''
    if opts.multilevel and not is_multilevel(level):
        return 'single level'
    if opts.level and level.casefold() not in {
            value.strip().casefold() for value in opts.level}:
        return 'level'
    return None


def select(opts):
    wanted = [int(v) for value in opts.complevel for v in value.split(',') if v.strip()]
    # Demos are always paged by id: many entries of the global feed carry no play
    # date and DSDA ignores a date order for them. Newest first, except when only
    # the upper bound is given: then oldest first stops paging at that bound.
    sort = 'id:asc' if opts.date_to and not opts.date_from else 'id:desc'
    print('feed: %s, order: %s, limit: %d demo(s), page size: 200'
          % (', '.join(opts.wad) if opts.wad else 'all wads', sort, opts.limit))
    filters = []
    if wanted:
        filters.append('complevel ' + ','.join(str(v) for v in wanted))
    if opts.date_from or opts.date_to:
        filters.append('date %s..%s' % (opts.date_from or '', opts.date_to or ''))
    if opts.level:
        filters.append('level ' + ', '.join(opts.level))
    if opts.multilevel:
        filters.append('multilevel only')
    if filters:
        print('filters: ' + ', '.join(filters))

    demos, blocked = [], {}
    for short in opts.wad or [None]:
        page, pages = 1, 0
        while len(demos) < opts.limit and pages < opts.max_pages:
            data = api('demos', opts, wad=short, page=page, per=200, sort_by=sort)
            entries = data['demos']
            if not entries:
                break
            pages += 1
            values = sorted(v for v in (upload_of(r) for r in entries) if v)
            # Newest first can stop early: a demo is never recorded after it was
            # uploaded, so once a whole page predates the lower bound, nothing
            # older can match. Oldest first has no such guarantee, because an old
            # recording may be uploaded at any time, so it is bounded by --limit.
            if (sort == 'id:desc' and opts.date_from and values
                    and values[-1] < opts.date_from):
                print('stop: page %d is older than %s' % (page, opts.date_from))
                break

            kept, page_blocked = 0, {}
            for record in entries:
                if len(demos) >= opts.limit:
                    break
                reason = skip_reason(record, opts)
                if reason:
                    blocked[reason] = blocked.get(reason, 0) + 1
                    page_blocked[reason] = page_blocked.get(reason, 0) + 1
                    continue
                info = wad_info(record['wad'], opts)
                if not info.get('file'):
                    blocked['no wad'] = blocked.get('no wad', 0) + 1
                    page_blocked['no wad'] = page_blocked.get('no wad', 0) + 1
                    continue
                level = complevel_of(record, info)
                if wanted and level not in wanted:
                    key = 'cl%d' % level
                    blocked[key] = blocked.get(key, 0) + 1
                    page_blocked[key] = page_blocked.get(key, 0) + 1
                    continue
                record['info'], record['level'] = info, level
                demos.append(record)
                kept += 1

            print('page %d/%d: %d demos, %d kept, %d selected%s'
                  % (page, data['total_pages'], len(entries), kept, len(demos),
                     '' if not page_blocked else
                     ' (skipped: ' + ', '.join('%s %d' % item
                                               for item in sorted(page_blocked.items())) + ')'))
            if page >= data['total_pages']:
                break
            page += 1
        if len(demos) >= opts.limit:
            print('stop: limit of %d demo(s) reached' % opts.limit)
        elif pages >= opts.max_pages:
            print('stop: page limit of %d reached' % opts.max_pages)
    return demos, blocked


def write_config(records, path):
    lines = []
    for record in records:
        lines.append('[[demo]]')
        for key, value in record.items():
            lines.append('%s = %s' % (key, value if isinstance(value, int) else json.dumps(value)))
        lines.append('')
    Path(path).write_text('\n'.join(lines))


def prepare_wad(short, url, opts):
    wad_dir = Path(EXTRACT_DIR, 'wad', short)
    if not wad_dir.exists():
        zipname = download(url, opts)
        extract(zipname, wad_dir, ('.wad',))
        extract(zipname, wad_dir, DEH_SUFFIXES)
    return short


def prepare_demo(record, opts):
    demo_dir = Path(EXTRACT_DIR, 'demo', str(record['id']))
    zipname = download(record['file'], opts)
    lmps = extract(zipname, demo_dir, ('.lmp',))
    demo_dehs = extract(zipname, demo_dir, DEH_SUFFIXES)
    return lmps, demo_dehs


def run_tasks(tasks, jobs):
    if not tasks:
        return {}
    results = {}
    futures = {}
    pool = ThreadPoolExecutor(max_workers=jobs)
    try:
        for label, function, args in tasks:
            futures[pool.submit(function, *args)] = label
        for done, future in enumerate(as_completed(futures), 1):
            label = futures[future]
            results[label] = future.result()
            print('[%d/%d] %s' % (done, len(tasks), label), flush=True)
    except BaseException:
        for future in futures:
            future.cancel()
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    pool.shutdown()
    return results


def run_program(opts):
    opts.limiter = RateLimiter(opts.delay)
    demos, blocked = select(opts)
    if not demos:
        sys.exit('No demos selected.')

    wad_tasks = {}
    for record in demos:
        info = record['info']
        wad_tasks.setdefault(info['short_name'], info['file'])
    tasks = []
    for short, url in sorted(wad_tasks.items()):
        if not Path(EXTRACT_DIR, 'wad', short).exists():
            tasks.append(('wad ' + short, prepare_wad, (short, url, opts)))
    for record in demos:
        tasks.append(('demo %s' % record['id'], prepare_demo, (record, opts)))
    results = run_tasks(tasks, opts.jobs)

    records = []
    for number, record in enumerate(demos, 1):
        info = record['info']
        short = info['short_name']

        wad_dir = Path(EXTRACT_DIR, 'wad', short)
        wads = sorted((p for p in wad_dir.iterdir()
                       if p.suffix.lower() == '.wad'),
                      key=lambda p: -p.stat().st_size)
        wad_dehs = sorted(p.name for p in wad_dir.iterdir()
                          if p.suffix.lower() in DEH_SUFFIXES)
        if not wads:
            print('%s: no wad in the archive' % short)
            continue

        demo_dir = Path(EXTRACT_DIR, 'demo', str(record['id']))
        lmps, demo_dehs = results['demo %s' % record['id']]
        if not lmps:
            print('%s: no demo in the archive' % record['file'])
            continue

        for demo in sorted(lmps):
            out = {
                'id': record['id'],
                'wad_short': short,
                'wad': (wad_dir / wads[0].name).as_posix(),
                'iwad': info.get('iwad', ''),
                'complevel': record['level'],
                'demo': (demo_dir / demo).as_posix(),
            }
            if demo_dehs:
                out['deh'] = (demo_dir / demo_dehs[0]).as_posix()
            elif wad_dehs:
                out['deh'] = (wad_dir / wad_dehs[0]).as_posix()
            name = '%s_%s' % (short, record['id'])
            if len(lmps) > 1:
                name += '_' + PurePath(demo).stem
            if opts.checks in ('levelstat', 'both'):
                out['levelstat'] = name + '.levelstat.txt'
            if opts.checks in ('statdump', 'both'):
                out['statdump'] = name + '.statdump.txt'
            records.append(out)
            print('[%d/%d] %s %s %s %s %s' % (number, len(demos), record['id'], short,
                                              demo, record['category'], record['level']))

    write_config(records, opts.config)
    print('config: %s (%d demos)' % (Path(opts.config).resolve(), len(records)))
    if blocked:
        print('skipped: ' + ', '.join('%s %d' % item for item in sorted(blocked.items())))
