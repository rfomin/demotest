#!/usr/bin/env python3
import os
import sys
import csv
import re
import json
import time
import shutil
import hashlib
import difflib
import tomllib
import urllib.parse
import urllib.request
import subprocess
from pathlib import Path, PurePath, PureWindowsPath
from zipfile import ZipFile
from argparse import ArgumentParser
from multiprocessing import Pool

API = 'https://dsdarchive.com/api'
USER_AGENT = 'demotest/1.0'
EXTRACT_DIR = 'extract'
EXPECTED_DIR = 'expected'
OUTPUT_DIR = 'output'
DOWNLOAD_DIR = 'downloads'
CMD_BASE = ['-nodraw', '-nosound']
WAD_SUFFIXES = ('.wad',)
DEH_SUFFIXES = ('.deh', '.bex')
SINGLE_LEVEL = re.compile(r'^(?:Map \d+[a-z]?|E\d+M\d+[a-z]?)$', re.I)
STATUS_RANK = {'expected': 0, 'ok': 0, 'no-expected': 1, 'diff': 2, 'missing': 2,
               'error': 3, 'timeout': 3}
ZDOOM = re.compile(r'\b(gzdoom|lzdoom|qzdoom|zdoom|zandronum|skulltag)\b', re.I)
COMPLEVEL = re.compile(r'cl(\d+)', re.I)
VANILLA_IWADS = {'doom': 3, 'tnt': 4, 'plutonia': 4}

WADS = {}


def request(url, opts):
    for attempt in range(opts.retries):
        time.sleep(opts.delay)
        try:
            req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
            with urllib.request.urlopen(req, timeout=opts.timeout) as stream:
                return stream.read()
        except Exception as error:
            if attempt + 1 >= opts.retries:
                raise
            print('retry %s (%s)' % (url, error))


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
        print('downloaded ' + url)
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


def run_download(opts):
    demos, blocked = select(opts)
    if not demos:
        sys.exit('No demos selected.')

    records = []
    for number, record in enumerate(demos, 1):
        info = record['info']
        short = info['short_name']

        wad_dir = Path(EXTRACT_DIR, 'wad', short)
        if not wad_dir.exists():
            zipname = download(info['file'], opts)
            extract(zipname, wad_dir, WAD_SUFFIXES)
            extract(zipname, wad_dir, DEH_SUFFIXES)
        wads = sorted((p for p in wad_dir.iterdir()
                       if p.suffix.lower() in WAD_SUFFIXES),
                      key=lambda p: -p.stat().st_size)
        wad_dehs = sorted(p.name for p in wad_dir.iterdir()
                          if p.suffix.lower() in DEH_SUFFIXES)
        if not wads:
            print('%s: no wad in the archive' % short)
            continue

        demo_dir = Path(EXTRACT_DIR, 'demo', str(record['id']))
        zipname = download(record['file'], opts)
        lmps = extract(zipname, demo_dir, ('.lmp',))
        demo_dehs = extract(zipname, demo_dir, DEH_SUFFIXES)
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


def result_name(name):
    return PurePath(name).name


def output_path(name):
    return Path(OUTPUT_DIR, result_name(name))


def resolve(name):
    path = Path(name)
    if path.exists():
        return path.resolve()
    fallback = Path(EXTRACT_DIR, path)
    return fallback.resolve() if fallback.exists() else path.resolve()


def find_iwad(directory, name):
    directory = Path(directory)
    path = directory / (name.upper() + '.WAD')
    if path.exists():
        return path.resolve()
    for candidate in directory.iterdir():
        if candidate.stem.lower() == name.lower():
            return candidate.resolve()
    return path.resolve()


def build_command_line(record, iwad):
    cmd = ['-iwad', str(iwad)] + list(CMD_BASE)
    cmd += ['-file', str(resolve(record['wad']))]
    if 'deh' in record:
        cmd += ['-deh', str(resolve(record['deh']))]
    if 'complevel' in record:
        cmd += ['-complevel', str(record['complevel'])]
    cmd += ['-timedemo', str(resolve(record['demo']))]
    if 'statdump' in record:
        cmd += ['-statdump', result_name(record['statdump'])]
    if 'levelstat' in record:
        cmd += ['-levelstat']
    return cmd


def call_port(args):
    index, source_port, record, opts = args
    # -levelstat writes levelstat.txt into the current directory, so every demo
    # needs a working directory of its own.
    work = Path('work', str(index))
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)

    iwad = (find_iwad(opts.iwad_dir, record.get('iwad') or 'doom2')
            if opts.iwad_dir else opts.iwad_path)
    cmd = [str(source_port)] + build_command_line(record, iwad)
    start = time.monotonic()
    log = ''
    try:
        result = subprocess.run(cmd, cwd=work, capture_output=True,
                                timeout=opts.demo_timeout)
        exit_code = result.returncode
        output = (result.stdout + result.stderr).decode(errors='replace').splitlines()
        log = output[-1].strip() if output else ''
    except subprocess.TimeoutExpired:
        exit_code = 'timeout'
    seconds = round(time.monotonic() - start, 1)

    produced = {}
    for key in ('levelstat', 'statdump'):
        if key not in record:
            continue
        # both are written into the working directory: -levelstat always as
        # levelstat.txt, -statdump to the name given on the command line
        source = Path(work, 'levelstat.txt' if key == 'levelstat'
                      else result_name(record[key]))
        target = output_path(record[key])
        produced[key] = source.exists()
        if produced[key]:
            shutil.copyfile(source, target)

    shutil.rmtree(work, ignore_errors=True)
    return {'index': index, 'exit_code': exit_code, 'seconds': seconds,
            'produced': produced, 'log': log}


def compare(name):
    expected_path = Path(EXPECTED_DIR, result_name(name))
    actual_path = output_path(name)
    if not expected_path.exists():
        return 'no-expected', []
    if not actual_path.exists():
        return 'missing', []

    # Ignore whitespace (diff -w)
    def normalize(line):
        return ''.join(line.split())

    expected = [normalize(line) for line in expected_path.read_text().splitlines()]
    actual = [normalize(line) for line in actual_path.read_text().splitlines()]

    diff = list(difflib.unified_diff(expected, actual, lineterm=''))
    if diff:
        return 'diff', diff
    return 'ok', []


def run_program(opts):
    source_port = PurePath(opts.port)
    if type(source_port) is PureWindowsPath:
        source_port = source_port.with_suffix('.exe')
    source_port = Path(source_port).resolve()
    if not source_port.exists():
        sys.exit('Doom port is not found: %s' % source_port)

    config_path = Path(opts.config).resolve()
    with open(config_path, 'rb') as stream:
        config = tomllib.load(stream)
    records = config['demo']
    print('port: %s, config: %s, demos: %d' % (source_port, config_path, len(records)))

    if opts.iwad:
        iwad = resolve(opts.iwad)
        if not iwad.exists():
            sys.exit('IWAD is not found: %s' % iwad)
        opts.iwad_path = str(iwad)
    elif opts.iwad_dir:
        iwad_dir = Path(opts.iwad_dir).resolve()
        if not iwad_dir.is_dir():
            sys.exit('IWAD directory is not found: %s' % iwad_dir)
        opts.iwad_dir = str(iwad_dir)
        opts.iwad_path = ''
    else:
        if not Path(EXTRACT_DIR, 'miniwad.wad').exists():
            if not Path('miniwad.zip').exists():
                sys.exit('No IWAD: pass --iwad or --iwad-dir, or put miniwad.zip here.')
            extract('miniwad.zip', Path(EXTRACT_DIR), WAD_SUFFIXES)
        opts.iwad_path = str(Path(EXTRACT_DIR, 'miniwad.wad').resolve())

    os.environ['SDL_VIDEODRIVER'] = 'dummy'
    os.environ['DOOMWADDIR'] = str(Path(EXTRACT_DIR).resolve())
    Path(OUTPUT_DIR).mkdir(exist_ok=True)
    Path('work').mkdir(exist_ok=True)
    if os.name == 'nt':
        # Ports built inside a sandbox carry a low integrity label, so they run
        # at that level and may only write into directories labelled the same.
        subprocess.run(['icacls', 'work', '/setintegritylevel', '(OI)(CI)Low'],
                       capture_output=True)
    if opts.expected:
        Path(EXPECTED_DIR).mkdir(exist_ok=True)

    rows, problems, recorded = [None] * len(records), 0, 0
    if opts.expected:
        print('recording the reference output in %s' % Path(EXPECTED_DIR).resolve())

    with Pool(processes=opts.jobs) as pool:
        tasks = [(n, source_port, record, opts) for n, record in enumerate(records)]
        for done, result in enumerate(pool.imap_unordered(call_port, tasks), 1):
            record = records[result['index']]
            checks = [key for key in ('levelstat', 'statdump') if key in record]
            causes, diff_lines, reports = [], 0, []

            if result['exit_code'] == 'timeout':
                causes.append('timeout')
            elif result['exit_code'] != 0:
                causes.append('error')

            for key in checks:
                if opts.expected:
                    target = Path(EXPECTED_DIR, result_name(record[key]))
                    if result['produced'].get(key):
                        shutil.copyfile(output_path(record[key]), target)
                        recorded += 1
                    else:
                        causes.append('missing')
                elif not result['produced'].get(key):
                    causes.append('missing')
                else:
                    status, diff = compare(record[key])
                    causes.append(status)
                    if diff:
                        diff_lines += len(diff)
                        reports.append('name: %s\n%s' % (record[key], '\n'.join(diff)))

            status = max(causes, key=STATUS_RANK.get) if causes else (
                'expected' if opts.expected else 'ok')
            if status not in ('ok', 'expected', 'no-expected'):
                problems += 1

            rows[result['index']] = [
                record.get('id', ''), record['demo'],
                record.get('wad_short', record['wad']),
                record.get('complevel', ''), '+'.join(checks), status,
                result['exit_code'], diff_lines, result['seconds']]

            print('[%d/%d] %s (%s) %s %.1fs'
                  % (done, len(records), result_name(record['demo']),
                     result_name(record['wad']), status, result['seconds']),
                  flush=True)
            for report in reports:
                print(report)
            if status == 'error' and result['log']:
                print('    ' + result['log'])

    table = Path(OUTPUT_DIR, source_port.stem + '.csv')
    with table.open('w', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['id', 'demo', 'wad', 'complevel', 'checks', 'status',
                         'exit_code', 'diff_lines', 'seconds'])
        writer.writerows(rows)

    print('%s: %d demos, %d problems%s' % (table.resolve(), len(rows), problems,
          ', %d expected files' % recorded if opts.expected else ''))
    if problems:
        sys.exit(1)


def parse_args():
    parser = ArgumentParser(description='Execute demos for Doom port in a batch.')
    commands = parser.add_subparsers(dest='command', required=True)

    engine = commands.add_parser('download', help='Download demos and wads from DSDA.')
    engine.add_argument('--wad', action='append',
                        help="Wad short name, repeatable. Default: the global demo feed.")
    engine.add_argument('--limit', default=10, type=int,
                        help="Number of demos to select (API pages are not counted).")
    engine.add_argument('--date-to', help="Demos recorded up to this date (YYYY-MM-DD).")
    engine.add_argument('--date-from', help="Demos recorded from this date (YYYY-MM-DD).")
    engine.add_argument('--complevel', action='append', default=[],
                        help="Keep these complevels, e.g. 2 or 2,9,11.")
    engine.add_argument('--level', action='append', default=[],
                        help="Keep this level, repeatable, e.g. 'Map 01', E1M1, "
                             "E2M5s, 'Episode 1', D1ALL, D2ALL.")
    engine.add_argument('--multilevel', action='store_true',
                        help="Keep only multilevel demos (Episode N, D1ALL, D2ALL).")
    engine.add_argument('--checks', default='levelstat',
                        choices=['levelstat', 'statdump', 'both'])
    engine.add_argument('--delay', default=1.0, type=float,
                        help="Seconds to wait before each request.")
    engine.add_argument('--timeout', default=30, type=int, help="Request timeout.")
    engine.add_argument('--retries', default=3, type=int, help="Request attempts.")
    engine.add_argument('--max-pages', default=100, type=int,
                        help="Safety cap on API pages scanned (200 demos each).")
    engine.add_argument('--config', default='config.toml')

    runner = commands.add_parser('run', help='Execute the config and compare the results.')
    runner.add_argument('--port', dest='port', required=True, help="Path to Doom port.")
    runner.add_argument('--jobs', dest='jobs', default=1, type=int, help="Set the number of jobs.")
    runner.add_argument('--config', default='config.toml')
    runner.add_argument('--iwad', help="IWAD file for every demo. Default: miniwad.wad.")
    runner.add_argument('--iwad-dir',
                        help="Directory with IWADs; every demo picks its own by the iwad field.")
    runner.add_argument('--expected', action='store_true',
                        help="Store the results in expected/ as the reference.")
    runner.add_argument('--demo-timeout', default=600, type=int,
                        help="Seconds a single demo may take.")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    if args.command == 'download':
        run_download(args)
    else:
        run_program(args)
