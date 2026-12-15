#!/usr/bin/env python3
import os
import sys
import csv
import time
import shutil
import difflib
import tomllib
import subprocess
from pathlib import Path, PurePath, PureWindowsPath
from multiprocessing import Pool

EXTRACT_DIR = 'extract'
EXPECTED_DIR = 'expected'
OUTPUT_DIR = 'output'
CMD_BASE = ['-nodraw', '-nosound']
STATUS_RANK = {'expected': 0, 'ok': 0, 'no-expected': 1, 'diff': 2, 'missing': 2,
               'error': 3, 'timeout': 3}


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
        sys.exit('No IWAD: pass --iwad or --iwad-dir.')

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
