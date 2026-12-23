'''
One report from the results of all jobs.

  python core_build/report.py --plan plan/plan.json --results results --out report [--notify]

Writes results.json (read by "failed:<run>"), results.csv, summary.md (GitHub job summary) and message.md, and
with --notify posts message.md to the Mattermost webhook in MATTERMOST_WEBHOOK_URL.
'''

import argparse
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

# Mattermost cuts a post at 16383 characters
MAX_MESSAGE = 14000
TITLES = {'boards': 'BSP and MCU card build'}
STAGES = {'board': 'mikroSDK files', 'database': 'database', 'package': 'package', 'setup': 'setup', 'core': 'core build', 'link': 'linking'}


def collect(plan, folder):
    '''Every planned build with its result. A job that left no results gives "skipped" builds.'''
    jobs = {}
    for path in Path(folder).rglob('results.json'):
        data = json.loads(path.read_text(encoding='utf-8'))
        jobs[data['job']] = data
    results, problems, versions = list(plan['impossible']), [], defaultdict(set)
    for job in plan['jobs']:
        data = jobs.get(job['id'])
        if data is None:
            error = 'The job ended without results'
            results += [{**item, 'status': 'skipped', 'error': error} for item in job['builds']]
        else:
            error = data['error']
            results += data['results']
            for name, version in data['versions'].items():
                versions[name].add(version)
        if error:
            problems.append(f"{plan['compilers'].get(job['compiler'], job['compiler'])} {job['part']}/{job['parts']}: {error}")
    return results, problems, {name: ', '.join(sorted(v)) for name, v in versions.items()}


def cause(result):
    '''The error without what differs between MCUs, to group the same mistake.'''
    text = result.get('error') or 'Unknown'
    text = re.sub(re.escape(result['uid']), '<MCU>', text, flags=re.IGNORECASE)
    text = re.sub(re.escape(result['uid'].replace('-', '_')), '<MCU>', text, flags=re.IGNORECASE)
    text = re.sub(r'(\.\w+):\d+(?::\d+)?', r'\1', text)
    text = re.sub(r'0x[0-9a-fA-F]+', '0x…', text)
    text = re.sub(r'\b\d+ bytes', '… bytes', text)
    return re.sub(r'\s+', ' ', text).strip()[:220]


def escape(text):
    '''For a table cell or a line of a Mattermost message.'''
    return re.sub(r'([|*_~\[\]#<>])', r'\\\1', text.replace('`', "'"))


def code(text):
    return '`' + text.replace('`', "'").replace('|', '¦') + '`'


def table(rows, header):
    '''Pass / fail table. rows: [(name, Counter)]'''
    lines = [f'| {header} | Passed | Failed | Not built |', '|:--|--:|--:|--:|']
    for name, count in rows:
        failed = f"**{count['fail']}**" if count['fail'] else '0'
        lines.append(f"| {escape(name)} | {count['pass']} | {failed} | {count['skipped']} |")
    return lines


def count_by(results, key):
    groups = defaultdict(Counter)
    for result in results:
        groups[key(result)][result['status']] += 1
    return sorted(groups.items(), key=lambda item: (-item[1]['fail'], -item[1]['skipped'], item[0]))


def group_failures(results):
    '''[(cause, stage, {compiler}, [MCU])], the most frequent first.'''
    groups = defaultdict(list)
    for result in results:
        if result['status'] == 'fail':
            groups[cause(result), result.get('stage', '')].append(result)
    found = [(text, stage, sorted({r['compiler'] for r in items}), sorted({r['uid'] for r in items}), len(items))
             for (text, stage), items in groups.items()]
    return sorted(found, key=lambda group: (-group[4], group[0]))


def names(items, limit):
    shown = ', '.join(items[:limit])
    return shown + (f' and {len(items) - limit} more' if len(items) > limit else '')


def selection_text(options):
    parts = [code(re.sub(r'\s+', ' ', options['mcus'])[:200])] if options['mcus'] else []
    if options['vendor']:
        parts.append(options['vendor'])
    return ' · '.join(parts + [x for x in (options.get('kind'), options['compiler'], options['coverage']) if x])


def stage_name(plan, stage):
    if plan['options'].get('type') == 'boards' and stage in ('core', 'link'):
        return {'core': 'mikroSDK build', 'link': 'using the board'}[stage]
    return STAGES.get(stage, stage or '')


def headline(plan, results):
    count = Counter(r['status'] for r in results)
    title = TITLES.get(plan['options'].get('type'), 'Core packages build')
    if plan['error']:
        return ':x:', f'{title} could not start', count
    if count['fail']:
        return ':x:', f"{title}: {count['fail']} of {len(results)} failed", count
    if count['skipped']:
        return ':warning:', f"{title} is not complete: {count['skipped']} of {len(results)} not built", count
    return ':white_check_mark:', f"{title}: all {len(results)} passed", count


def build_message(plan, results, problems, versions, run_url, minutes, causes=8, mcus=12):
    '''The Mattermost post. Short: the details are behind the link.'''
    options = plan['options']
    icon, title, count = headline(plan, results)
    lines = [f'### {icon} {title}', '']
    if plan['error']:
        lines += [escape(plan['error']), '', f'**Selected:** {selection_text(options)}', '', f'[Open the run]({run_url})']
        return '\n'.join(lines) + '\n'
    boards = options.get('type') == 'boards'
    sdk = f"{options.get('mikrosdk')} {options.get('mikrosdk_commit', '')[:7]}"
    uids = {(r.get('kind'), r['uid']) for r in results}
    what = f"{sum(k != 'card' for k, _ in uids)} boards, {sum(k == 'card' for k, _ in uids)} MCU cards" if boards else f'{len(uids)} MCUs'
    database = f"branch {code(options['database_branch'])} ({options['database']})" if options['database_branch'] else options['database']
    lines += [f'**Selected:** {selection_text(options)}',
              f"**Built with:** NECTO {versions.get('necto_application', '?')} ({options['necto']}) · mikroSDK {versions.get('mikrosdk', '?')} "
              f"{'(' + sdk + ')' if boards else '(bare metal)'} · database {database}",
              f"**Result:** {count['pass']} passed, {count['fail']} failed, {count['skipped']} not built "
              f"({what}, {len({r['package'] for r in results if r['package']})} packages, {minutes})", '']
    compilers = count_by(results, lambda r: plan['compilers'].get(r['compiler'], r['compiler']) or 'No compiler')
    lines += table(compilers, 'Compiler') + ['']
    vendors = count_by(results, lambda r: r['vendor'])
    if len(vendors) > 1:
        lines += table(vendors, 'Vendor') + ['']
    failures = group_failures(results)
    if failures:
        lines.append(f'#### Failures by cause ({len(failures)})')
        for text, stage, used, uids, number in failures[:causes]:
            lines.append(f"- **{number}×** {', '.join([stage_name(plan, stage)] + [c for c in used if c])}: {code(text)}")
            lines.append(f'  {names(uids, mcus)}')
        if len(failures) > causes:
            lines.append(f'- … and {len(failures) - causes} more causes in the report')
        lines.append('')
    warned = sorted({r['uid'] for r in results if r.get('warning')})
    if warned:
        lines += [f'#### Built, with a warning ({len(warned)})',
                  f'Their headers use pins the MCU does not have (list on the page of the run): {names(warned, mcus)}', '']
    for note in plan.get('notes', []):
        lines += [f":information_source: {escape(note[:300])}{' …' if len(note) > 300 else ''}", '']
    if problems:
        lines.append('#### Jobs with a problem')
        lines += [f'- {escape(p[:250])}' for p in problems[:5]]
        if len(problems) > 5:
            lines.append(f'- … and {len(problems) - 5} more')
        lines.append('')
    if plan['unmatched']:
        lines += [f":warning: Nothing matches: {', '.join(code(t) for t in plan['unmatched'][:20])}", '']
    lines.append(f'[Open the run, logs and full list]({run_url})')
    run_id = run_url.rstrip('/').split('/')[-1]
    if count['fail'] or count['skipped']:
        lines.append(f'To build only these again, run the workflow with {'boards' if boards else 'MCUs'} = {code("failed:" + run_id)}')
    message = '\n'.join(lines) + '\n'
    if len(message) > MAX_MESSAGE and (causes > 1 or mcus > 2):
        return build_message(plan, results, problems, versions, run_url, minutes, max(1, causes // 2), max(2, mcus // 2))
    return message[:MAX_MESSAGE]


def build_summary(message, results, plan):
    '''The message and the whole list of failed builds, for the page of the run (1 MB at most).'''
    lines = [message, '## All failed builds' if any(r['status'] == 'fail' for r in results) else '']
    size = 0
    rows = [r for r in results if r['status'] == 'fail']
    if rows:
        lines += [f"| {'Board or card' if plan['options'].get('type') == 'boards' else 'MCU'} | Compiler | Package | Step | Error |", '|:--|:--|:--|:--|:--|']
    for r in rows:
        line = f"| {r['uid']} | {r['compiler']} | {r['package']} | {stage_name(plan, r.get('stage'))} | {code(r['error'])} |"
        size += len(line.encode())
        if size > 700_000:
            lines.append(f'\nThe list is cut here: results.csv in the core-build-report artifact has all {len(rows)}.')
            break
        lines.append(line)
    warned = [r for r in results if r.get('warning')]
    if warned:
        lines += ['', '## Built, with a warning', '| Board or card | MCU | Warning |', '|:--|:--|:--|']
        lines += [f"| {r['uid']} | {r.get('mcu', '')} | {escape(r['warning'][:400])} |" for r in warned[:1000]]
    for note in plan.get('notes', []):
        lines += ['', escape(note)]
    return '\n'.join(lines).replace(':x:', '❌').replace(':white_check_mark:', '✅').replace(':warning:', '⚠️').replace(':information_source:', 'ℹ️') + '\n'


def post(url, text):
    '''True when Mattermost took the message. The webhook address never gets into the log.'''
    body = json.dumps({'text': text}).encode()
    for attempt in range(1, 4):
        try:
            request = urllib.request.Request(url, data=body, headers={
                # Mattermost's proxy refuses the default name of Python's urllib
                'Content-Type': 'application/json', 'User-Agent': 'core-build'})
            with urllib.request.urlopen(request, timeout=60):
                return True
        except urllib.error.HTTPError as error:
            print(f'Mattermost: HTTP {error.code} {error.read()[:300].decode(errors="replace")}')
            if error.code < 500 and error.code != 429:
                return False
        except (OSError, ValueError) as error:
            print(f'Mattermost: {type(error).__name__}')
        time.sleep(5 * attempt)
    return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--plan', required=True)
    parser.add_argument('--results', default='results')
    parser.add_argument('--out', default='report')
    parser.add_argument('--started', type=float, default=0, help='start of the run, seconds since 1970')
    parser.add_argument('--notify', action='store_true')
    args = parser.parse_args()
    plan_path = Path(args.plan)
    if plan_path.is_file():
        plan = json.loads(plan_path.read_text(encoding='utf-8'))
    else:
        plan = {'options': {'type': os.environ.get('REPORT_TYPE', '')} | dict.fromkeys(('mcus', 'vendor', 'compiler', 'coverage', 'necto', 'database', 'database_branch'), ''),
                'jobs': [], 'impossible': [], 'unmatched': [], 'compilers': {}, 'error': 'The planning step failed: see the run.'}
    plan.setdefault('compilers', {})
    results, problems, versions = collect(plan, args.results)
    seconds = time.time() - args.started if args.started else 0
    minutes = f'{int(seconds // 3600)} h {int(seconds % 3600 // 60)} min' if seconds >= 3600 else f'{int(seconds // 60)} min'
    run_url = os.environ.get('RUN_URL', 'https://github.com/MikroElektronika/SDK-Build-Tool/actions')

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    message = build_message(plan, results, problems, versions, run_url, minutes)
    (out / 'message.md').write_text(message, encoding='utf-8')
    (out / 'results.json').write_text(json.dumps({'options': plan['options'], 'versions': versions, 'problems': problems,
                                                  'results': results}, indent=1), encoding='utf-8')
    with open(out / 'results.csv', 'w', newline='', encoding='utf-8') as file:
        writer = csv.writer(file)
        writer.writerow(['Name', 'Vendor', 'Compiler', 'Package', 'Status', 'Step', 'Seconds', 'Error or note', 'Board', 'Board MCU'])
        for r in sorted(results, key=lambda r: (r['status'] == 'pass', r['vendor'], r['uid'], r['compiler'])):
            writer.writerow([r['uid'], r['vendor'], r['compiler'], r['package'], r['status'], r.get('stage', ''),
                             r.get('seconds', ''), r.get('error') or r.get('warning') or r.get('note', ''), r.get('board', ''), r.get('mcu', '')])
    summary = build_summary(message, results, plan)
    (out / 'summary.md').write_text(summary, encoding='utf-8')
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as file:
            file.write(summary)
    print(message)

    ok = True
    if args.notify:
        url = os.environ.get('MATTERMOST_WEBHOOK_URL', '').strip()
        if not url:
            print('::warning::The secret MATTERMOST_CORE_PACKAGES_INFO is not set in this repository: no Mattermost message was sent.')
        elif post(url, message):
            print('Mattermost notified.')
        else:
            print('::error::Mattermost did not take the message.')
            ok = False
    bad = plan['error'] or any(r['status'] != 'pass' for r in results)
    return 0 if ok and not bad else 1


if __name__ == '__main__':
    sys.exit(main())
