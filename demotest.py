#!/usr/bin/env python3
from argparse import ArgumentParser
import downloader
import runner


def parse_args():
    parser = ArgumentParser(description='Execute demos for Doom port in a batch.')
    commands = parser.add_subparsers(dest='command', required=True)

    dl = commands.add_parser('download', help='Download demos and wads from DSDA.')
    dl.add_argument('--wad', action='append',
        help="Wad short name, repeatable. Default: the global demo feed.")
    dl.add_argument('--limit', default=10, type=int,
        help="Number of demos to select (API pages are not counted).")
    dl.add_argument('--date-to', help="Demos recorded up to this date (YYYY-MM-DD).")
    dl.add_argument('--date-from', help="Demos recorded from this date (YYYY-MM-DD).")
    dl.add_argument('--complevel', action='append', default=[],
        help="Keep these complevels, e.g. 2 or 2,9,11.")
    dl.add_argument('--level', action='append', default=[],
        help="Keep this level, repeatable, e.g. 'Map 01', E1M1, E2M5s, "
             "'Episode 1', D1ALL, D2ALL.")
    dl.add_argument('--multilevel', action='store_true',
        help="Keep only multilevel demos (Episode N, D1ALL, D2ALL).")
    dl.add_argument('--checks', default='levelstat',
                        choices=['levelstat', 'statdump', 'both'])
    dl.add_argument('--jobs', default=4, type=int,
        help="Parallel download jobs.")
    dl.add_argument('--delay', default=0.2, type=float,
        help="Minimum seconds between HTTP request starts.")
    dl.add_argument('--timeout', default=30, type=int, help="Request timeout.")
    dl.add_argument('--retries', default=3, type=int, help="Request attempts.")
    dl.add_argument('--max-pages', default=100, type=int,
        help="Safety cap on API pages scanned (200 demos each).")
    dl.add_argument('--config', default='config.toml')

    run = commands.add_parser('run', help='Execute the config and compare the results.')
    run.add_argument('--port', dest='port', required=True, help="Path to Doom port.")
    run.add_argument('--jobs', dest='jobs', default=1, type=int,
        help="Set the number of jobs.")
    run.add_argument('--config', default='config.toml')
    run.add_argument('--iwad', help="IWAD file for every demo.")
    run.add_argument('--iwad-dir',
        help="Directory with IWADs; every demo picks its own by the iwad field.")
    run.add_argument('--expected', action='store_true',
        help="Store the results in expected/ as the reference.")
    run.add_argument('--demo-timeout', default=600, type=int,
        help="Seconds a single demo may take.")
    return parser.parse_args()


if __name__ == '__main__':
    args = parse_args()
    if args.command == 'download':
        downloader.run_program(args)
    else:
        runner.run_program(args)
