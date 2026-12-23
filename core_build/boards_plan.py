'''
Decides which boards and MCU cards of mikroSDK are built, and splits them into jobs.

  python core_build/boards_plan.py --out plan

Reads the workflow inputs from the environment (BOARDS, KIND, COMPILER, COVERAGE, MIKROSDK, NECTO, DATABASE,
DATABASE_BRANCH) and writes the same plan.json and matrix as plan.py. Every build has "board", "mcu" (the card for an
MCU card) and "bare": true when mikroSDK does not support the MCU, so NECTO offers the board for bare metal only.
'''

import argparse
import fnmatch
import json
import os
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

import common
import plan as core_plan
from plan import Selection

# The compiler a board is built with when one is enough: the first of these that supports its MCU
PREFERRED = ['gcc_arm_none_eabi', 'xpack-riscv-none-embed-gcc', 'rx-elf-gcc', 'llvm-rl78-elf', 'mchp_xc8', 'mchp_xc16',
             'mchp_xc32', 'clang-llvm', 'clang-llvm-riscv', 'mikrocarm', 'mikrocpic', 'mikrocdspic', 'mikrocpic32', 'mikrocavr']
ONE_COMPILER = 'One per board'
# Seconds of the wall clock for one build with the whole mikroSDK / a bare metal one, on a 4 core runner
SECONDS = {False: 25.0, True: 5.0}


def load(db_path):
    '''[{uid, name, vendor, config, main, mcus}], {MCU or card: {...}}'''
    db = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    cards = {uid: device for uid, device in db.execute('SELECT uid, device_uid FROM DeviceDetails WHERE is_mcu_card = 1')}
    devices = {}
    for uid, vendor, support, definition, package in db.execute(
            'SELECT uid, vendor, sdk_support, def_file, installer_package FROM Devices'):
        devices[uid] = {'uid': uid, 'vendor': vendor or 'Unknown', 'sdk': bool(support), 'card': uid in cards,
                        'chip': uid, 'packages': _json(package), 'compilers': []}
    for device in devices.values():
        if device['card']:
            # No package of its own and not supported by mikroSDK: a card of the older mikroC SDKs only
            device['legacy'] = not device['packages'] and not device['sdk']
            # The tool takes the core package of a card from the MCU on it
            device['chip'] = cards[device['uid']] or device['chip']
            device['packages'] = devices.get(device['chip'], device)['packages']
    for compiler, uid in db.execute('SELECT DISTINCT compiler_uid, device_uid FROM CompilerToDevice ORDER BY compiler_uid'):
        if uid in devices:
            devices[uid]['compilers'].append(compiler)
    pairs = defaultdict(set)
    for board, uid in db.execute('SELECT board_uid, device_uid FROM BoardToDevice'):
        if uid in devices:
            pairs[board].add(uid)
    # Boards of the older mikroC SDKs only: mikroSDK has no files for them
    linked = defaultdict(set)
    for sdk, uid in db.execute('SELECT sdk_uid, board_uid FROM SDKToBoard'):
        linked[uid].add(sdk.startswith('mikrosdk_v2'))
    boards = []
    for uid, name, vendor, config, soldered, default in db.execute(
            'SELECT uid, name, vendor, sdk_config, soldered_device, default_device FROM Boards ORDER BY uid'):
        if uid.upper().startswith(('GENERIC', 'CUSTOM_BOARD')) or linked[uid] == {False}:
            continue
        mcus = sorted(pairs[uid])
        main = next((d for d in (soldered, default) if d in pairs[uid]), None) or (mcus[0] if mcus else None)
        boards.append({'uid': uid, 'name': name or uid, 'vendor': vendor or 'Unknown', 'main': main, 'mcus': mcus,
                       'config': _json(config).get('_MSDK_BOARD_NAME_', '')})
    db.close()
    return boards, devices


def _json(text):
    try:
        value = json.loads(text or '{}')
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def candidates(boards, devices, kind, every):
    '''
    [{uid, board, mcu, vendor}]: a board with its own MCU, and every MCU card on a board that takes it.
    every: also all other MCUs and cards of every board ("board / MCU").
    '''
    found, card_boards = [], defaultdict(list)
    for board in boards:
        for uid in board['mcus']:
            if devices[uid]['card']:
                card_boards[uid].append(board)
    if kind != 'MCU cards':
        for board in boards:
            found.append({'uid': board['uid'], 'board': board['uid'], 'mcu': board['main'], 'vendor': board['vendor'], 'kind': 'board'})
            if every:
                found += [{'uid': f"{board['uid']} / {uid}", 'board': board['uid'], 'mcu': uid, 'vendor': board['vendor'], 'kind': 'board'}
                          for uid in board['mcus'] if uid != board['main']]
    if kind != 'Boards':
        for uid, device in sorted(devices.items()):
            if device['card'] and not device.get('legacy'):
                # Its own board when a board has it as the default one
                host = min(card_boards[uid], key=lambda b: (b['main'] != uid, b['uid']), default=None)
                found.append({'uid': uid, 'board': host and host['uid'], 'mcu': uid, 'vendor': device['vendor'], 'kind': 'card'})
    return found


def select(text, items, failed=None):
    '''([item], allowed(uid, compiler), [tokens without a match])'''
    tokens = core_plan.split_tokens(text) or ['ALL']
    chosen, only, free, unmatched = {}, set(), set(), []
    for token in tokens:
        kind, _, value = token.partition(':')
        kind = kind.lower() if value else ''
        if token.upper() == 'ALL':
            found = items
        elif token.startswith('/') and token.endswith('/') and len(token) > 2:
            try:
                pattern = re.compile(token[1:-1], re.IGNORECASE)
            except re.error as error:
                raise Selection(f'{token} is not a valid regular expression: {error}') from error
            found = [i for i in items if pattern.search(i['uid'])]
        elif kind == 'failed':
            if not value.isdigit():
                raise Selection(f'{token}: write the number of a run, e.g. failed:51291117621')
            pairs = failed(value)
            only |= pairs
            uids = {uid for uid, _ in pairs}
            found = [i for i in items if i['uid'] in uids]
        elif kind == 'vendor':
            found = [i for i in items if _matches(i['vendor'].replace(' ', ''), value, True)]
        elif kind == 'mcu':
            found = [i for i in items if i['mcu'] and _matches(i['mcu'], value, i['kind'] == 'card' or '_' in i['mcu'])]
        elif kind:
            raise Selection(f'{token}: unknown filter "{kind}:". Known: vendor, mcu, failed.')
        else:
            exact = [i for i in items if common.normal(i['uid']) == common.normal(token)]
            found = exact or [i for i in items if _matches(i['uid'], token, True)]
        if kind != 'failed':
            free |= {i['uid'] for i in found}
        if not found:
            unmatched.append(token)
        chosen.update((i['uid'], i) for i in found)
    if not chosen:
        raise Selection('No board or MCU card matches: ' + ', '.join(unmatched))
    return list(chosen.values()), lambda uid, compiler: uid in free or (uid, compiler) in only or (uid, '') in only, unmatched


def _matches(text, pattern, anywhere):
    '''A * ? pattern for the whole text; else its beginning, or any part of it.'''
    text, pattern = common.normal(text), common.normal(pattern)
    if any(char in pattern for char in '*?'):
        return fnmatch.fnmatchcase(text, pattern)
    return pattern in text if anywhere else text.startswith(pattern)


def build_list(items, allowed, devices, compiler_choice, metadata):
    '''The builds, and what cannot be built as failed results.'''
    builds, impossible = [], []
    group = None if compiler_choice == ONE_COMPILER else common.COMPILER_GROUPS[compiler_choice]
    for item in items:
        def fail(error, stage='database', compiler='', package=''):
            impossible.append({**item, 'compiler': compiler, 'package': package, 'status': 'fail', 'stage': stage, 'error': error})
        if not item['board']:
            fail('The database has no board that takes this MCU card')
            continue
        if not item['mcu']:
            fail('The database has no MCU for this board')
            continue
        device = devices[item['mcu']]
        compilers = [c for c in PREFERRED if c in device['compilers']] + [c for c in device['compilers'] if c not in PREFERRED]
        if compiler_choice == ONE_COMPILER:
            # With a package first: a gap for one compiler is the core package check's to report
            compilers = sorted(compilers, key=lambda c: not device['packages'].get(c))[:1]
            compilers = [c for c in (compilers or []) if allowed(item['uid'], c)]
            if not device['compilers']:
                fail(f"The database has no compiler for {item['mcu']}")
        else:
            compilers = [c for c in compilers if (group is None or c in group) and allowed(item['uid'], c)]
        for compiler in compilers:
            package = device['packages'].get(compiler)
            if not isinstance(package, str) or not package:
                fail(f"The database has no core package for {device['chip']} and this compiler", 'database', compiler)
            elif not metadata.get(package, {}).get('release_tag'):
                fail(f'Core package {package} is in no core_packages release', 'package', compiler, package)
            else:
                builds.append({**item, 'chip': device['chip'], 'bare': not device['sdk'], 'compiler': compiler, 'package': package})
    return builds, impossible


def split_jobs(builds, minutes=core_plan.JOB_MINUTES, max_jobs=core_plan.MAX_JOBS):
    '''Jobs of one compiler with about the same amount of work.'''
    by_compiler = defaultdict(list)
    for build in sorted(builds, key=lambda b: (b['compiler'], b['bare'], b['package'], b['uid'])):
        by_compiler[build['compiler']].append(build)
    while True:
        jobs = []
        for compiler, items in sorted(by_compiler.items()):
            total = sum(SECONDS[b['bare']] for b in items)
            parts = max(1, min(len(items), round(total / (minutes * 60) + 0.49)))
            chunks = [items[i::parts] for i in range(parts)]
            jobs += [{'id': len(jobs) + i + 1, 'compiler': compiler, 'part': i + 1, 'parts': parts, 'builds': chunk}
                     for i, chunk in enumerate(chunks)]
        if len(jobs) <= max_jobs:
            return jobs
        minutes *= 1.25


def sdk_commit(ref, token):
    '''The commit of a mikrosdk_v2 branch or tag, so that every job builds the same.'''
    if not re.fullmatch(r'[\w./-]+', ref) or '..' in ref:
        raise Selection(f'mikroSDK branch or tag "{ref}": not a valid name')
    try:
        return core_plan.api(f'repos/{common.SDK_REPO}/commits/{ref}', token)['sha']
    except OSError as error:
        raise Selection(f'mikroSDK has no branch or tag "{ref}" ({error})') from error


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', default='plan')
    out = Path(parser.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    env = lambda name, default='': os.environ.get(name, '').strip() or default
    token = env('GITHUB_TOKEN')
    options = {'type': 'boards', 'mcus': env('BOARDS'), 'vendor': '', 'kind': env('KIND', 'Boards and MCU cards'),
               'compiler': env('COMPILER', ONE_COMPILER), 'coverage': env('COVERAGE', 'One MCU per board'),
               'mikrosdk': env('MIKROSDK', 'master'), 'necto': env('NECTO', 'live'),
               'database': env('DATABASE', 'live'), 'database_branch': env('DATABASE_BRANCH')}
    plan = {'options': options, 'jobs': [], 'impossible': [], 'unmatched': [], 'error': '', 'notes': []}
    try:
        options['mikrosdk_commit'] = sdk_commit(options['mikrosdk'], token)
        try:
            database = common.fetch_database(out / 'db', options['database'], options['database_branch'])
            metadata = common.fetch_core_metadata(out / 'db')
            sdk = common.fetch_mikrosdk(options['mikrosdk_commit'], out / 'sdk')
        except RuntimeError as error:
            raise Selection(f'Could not read the database, the core package list or mikroSDK: {error}') from error
        boards, devices = load(database)
        plan['compilers'] = {uid: name for uid, (name, _) in common.compiler_names(database).items()}
        items = candidates(boards, devices, options['kind'], options['coverage'] == 'Every MCU')
        chosen, allowed, plan['unmatched'] = select(
            options['mcus'], items, lambda run: core_plan.failed_builds(run, token))
        builds, plan['impossible'] = build_list(chosen, allowed, devices, options['compiler'], metadata)
        if not builds and not plan['impossible']:
            raise Selection(f"Nothing of the {len(chosen)} selected boards and MCU cards is supported by {options['compiler']}.")
        plan['jobs'] = split_jobs(builds)
        lost = sorted({n for n in common.sdk_boards(sdk) if 'GENERIC' not in n} - {b['config'] for b in boards} )
        if lost and options['kind'] != 'MCU cards' and len(chosen) == len(items):
            plan['notes'].append(f"{len(lost)} boards of mikroSDK are not in this database, so NECTO cannot build them: {', '.join(lost)}")
    except Selection as error:
        plan['error'] = str(error)
    core_plan.publish(plan, out, 'boards')


if __name__ == '__main__':
    main()
