import argparse
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from .desk import HaulDesk
from .fixtures import load_scenario, load_settings, load_trial_scenario, stage_initial, walkthrough
from .roster_trial.demo import run_trial_demo
from .server import Service, credentials
from .storage import Problem


def parser():
    root = argparse.ArgumentParser(prog='branchhaul', description='城市绿废枝条收运召回')
    root.add_argument('--db', default=os.environ.get('SEARCH_DB', 'state/desk.sqlite3'))
    root.add_argument('--settings', type=Path)
    commands = root.add_subparsers(dest='command', required=True)
    demo = commands.add_parser('demo', help='run the local business walkthrough')
    demo.add_argument('--dirty', action='store_true', help='apply a second edition with late and invalid rows')
    trial_demo = commands.add_parser('trial-demo', help='run the night-shift roster trial / rollback / adjudication story')
    serve = commands.add_parser('serve', help='run the HTTP JSON service')
    serve.add_argument('--host', default='127.0.0.1')
    serve.add_argument('--port', type=int, default=8000)
    serve.add_argument('--seed', action='store_true')
    commands.add_parser('seed', help='load the local business register into an empty database')
    commands.add_parser('versions', help='show scheduled and active editions')
    inquiry = commands.add_parser('haul', help='evaluate a haul request')
    inquiry.add_argument('text', nargs='?')
    inquiry.add_argument('--input', type=Path, help='request JSON file containing filters and an optional as-of epoch')
    inquiry.add_argument('--request-id')
    inquiry.add_argument('--actor', default='reader')
    receipt = commands.add_parser('receipt', help='read a decision while its original editions remain valid')
    receipt.add_argument('request_id')
    receipt.add_argument('--actor', default='reader')
    feedback = commands.add_parser('feedback', help='record an action about a presented result')
    feedback.add_argument('input', type=Path)
    feedback.add_argument('--actor', default='reader')
    trial = commands.add_parser('trial', help='run a roster trial comparing online roster and pending draft for appointment batch')
    trial.add_argument('input', type=Path, help='trial document with trial_id, appointments and draft/changes')
    trial.add_argument('--actor', default='reader')
    adjudicate = commands.add_parser('adjudicate', help='adjudicate which changes in a batch can take effect together')
    adjudicate.add_argument('input', type=Path)
    issue = commands.add_parser('issue', help='issue a roster from a fresh, adjudicated trial')
    issue.add_argument('input', type=Path, help='issuance document with trial_id and effective_at')
    trial_report = commands.add_parser('trial-report', help='read a persisted trial report and its binding validity')
    trial_report.add_argument('trial_id')
    trial_readback = commands.add_parser('trial-readback', help='read back issuance and verify recommendations against original appointments')
    trial_readback.add_argument('input', type=Path, help='document with trial_id')
    upload = commands.add_parser('load', help='apply a versioned operational document')
    upload.add_argument('operation', choices=('stage', 'publish', 'restore', 'lexicon', 'restrictions', 'observations',
                                              'trial', 'adjudicate', 'issue', 'trial_read', 'trial_readback'))
    upload.add_argument('input', type=Path)
    return root


def document(file):
    with file.open(encoding='utf-8') as handle:
        return json.load(handle)


def listen(engine, options):
    if options.seed:
        stage_initial(engine, load_scenario())
    logging.basicConfig(level=logging.INFO)
    machine, readers = credentials()
    with Service((options.host,options.port),engine,machine,readers) as endpoint:
        host, port = endpoint.server_address
        print(json.dumps(dict(service='branchhaul',host=host,port=port,status='listening')),flush=True)
        try:
            endpoint.serve_forever()
        except KeyboardInterrupt:
            return


def command(args):
    selected = args.command
    configuration = load_settings(args.settings)
    if selected == 'demo':
        with TemporaryDirectory(prefix='haul-') as location:
            temporary = Path(location).joinpath('readback.sqlite3')
            return walkthrough(HaulDesk(temporary,configuration),args.dirty)
    if selected == 'trial-demo':
        scenario = load_trial_scenario()
        with TemporaryDirectory(prefix='haul-trial-') as location:
            temporary = Path(location).joinpath('trial.sqlite3')
            trial_desk = HaulDesk(temporary, configuration, clock=lambda: scenario['clock'])
            return run_trial_demo(trial_desk, scenario)
    board = HaulDesk(args.db,configuration)
    if selected == 'serve':
        return listen(board,args)
    if selected in ('seed','versions'):
        metrics = {}
        if selected == 'seed':
            metrics['seeded'] = stage_initial(board,load_scenario())
            metrics['editions'] = board.editions()
            return metrics
        return board.editions()
    if selected == 'receipt':
        return board.receipt(args.actor,args.request_id)
    if selected == 'trial-report':
        return board.roster_trial_report(args.trial_id)
    if selected in ('trial','adjudicate','issue','trial-readback'):
        raw = document(args.input)
        if selected == 'trial':
            return board.run_roster_trial(raw)
        if selected == 'adjudicate':
            return board.adjudicate_roster_changes(raw)
        if selected == 'issue':
            return board.issue_roster(raw)
        return board.roster_trial_readback(raw['trial_id'])
    if selected in ('load','feedback') or getattr(args,'input',None):
        raw = document(args.input)
        if selected == 'load':
            return board.manage(args.operation,raw)
        if selected == 'feedback':
            return board.feedback(args.actor,raw)
    else:
        raw = dict(text=args.text,request_id=args.request_id)
    return board.search(raw,args.actor)


def main():
    args = parser().parse_args()
    try:
        out = command(args)
        if out is not None:
            print(json.dumps(out, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    except (ValueError, OSError, sqlite3.Error) as error:
        print(json.dumps({'error': error.code if isinstance(error, Problem) else 'operation_failed',
                          'detail': str(error)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
