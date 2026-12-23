'''
Decides what is built and splits it into jobs that fit GitHub's limits.

  python core_build/plan.py --out plan

Reads the workflow inputs from the environment (MCUS, VENDOR, COMPILER, COVERAGE, NECTO, DATABASE,
DATABASE_BRANCH), writes plan/plan.json with every job, and the job matrix to GITHUB_OUTPUT.
'''

import argparse
import datetime
import fnmatch
import io
import json
import math
import os
import re
import sys
import urllib.request
import zipfile
from collections import defaultdict
from pathlib import Path

import common

# A matrix may hold 256 jobs; a job may run 6 hours. Jobs are planned for about JOB_MINUTES of building
# (the NECTO installation comes on top), larger ones only when that would need more than MAX_JOBS jobs.
MAX_JOBS = 240
JOB_MINUTES = 40
# Seconds one build takes from the wall clock of a 4 core runner that builds 4 MCUs at a time
SECONDS_PER_BUILD = 3.0
SLOW_COMPILERS = {'mikrocdspic': 6.0, 'mikrocpic32': 6.0}
COVERAGE = {'Every MCU': 0, '3 MCUs per package': 3, '1 MCU per package': 1}


class Selection(Exception):
    '''The inputs select nothing or cannot be read.'''


def split_tokens(text):
    '''Comma, semicolon, white space or new line separated; /regular expressions/ stay whole.'''
    return [token for token in re.findall(r'/(?:\\.|[^/])+/|[^\s,;]+', text or '') if token]


def select(text, devices, metadata, vendor='', recent=None, failed=None):
    '''
    Returns ([device], {compiler: {uids}} or None, [tokens without a match]).
    recent(hours) -> package names uploaded in that time; failed(run_id) -> {(uid, compiler)}.
    '''
    tokens = split_tokens(text)
    if not tokens:
        if not vendor:
            raise Selection('Nothing to build: fill in the MCUs field or pick a vendor. Write ALL to build every MCU.')
        tokens = ['ALL']
    if vendor:
        devices = [d for d in devices if d['vendor'].casefold() == vendor.casefold()]
    by_name = defaultdict(list)
    for device in devices:
        for name in {common.normal(device['uid']), common.normal(device['name'])}:
            by_name[name].append(device)
    package_names = {p for d in devices for p in d['packages'].values() if isinstance(p, str)}
    vendors = {common.normal(d['vendor']).replace(' ', ''): d['vendor'] for d in devices}

    chosen, only, unmatched, unrestricted = {}, set(), [], set()
    for token in tokens:
        kind, _, value = token.partition(':')
        kind = kind.lower() if value else ''
        found, pairs = [], None
        if token.upper() == 'ALL':
            found = devices
        elif token.startswith('/') and token.endswith('/') and len(token) > 2:
            try:
                pattern = re.compile(token[1:-1], re.IGNORECASE)
            except re.error as error:
                raise Selection(f'{token} is not a valid regular expression: {error}') from error
            found = [d for d in devices if pattern.search(d['uid']) or pattern.search(d['name'])]
        elif kind == 'updated':
            hours = parse_hours(value)
            names = recent(hours) & package_names
            pairs = {(d['uid'], c) for d in devices for c in d['compilers'] if d['packages'].get(c) in names}
        elif kind == 'failed':
            if not value.isdigit():
                raise Selection(f'{token}: write the number of a run, e.g. failed:51291117621')
            known = {d['uid'] for d in devices}
            pairs = {pair for pair in failed(value) if pair[0] in known}
        elif kind == 'core':
            found = [d for d in devices if value.upper() in d['core'].upper().split('/')]
        elif kind in ('vendor', 'family', 'package'):
            found = _by_kind(kind, value, devices)
        elif kind:
            raise Selection(f'{token}: unknown filter "{kind}:". Known: vendor, family, package, core, updated, failed.')
        else:
            found = _by_name(token, devices, by_name, package_names, vendors)
        if pairs is not None:
            uids = {uid for uid, _ in pairs}
            found = [d for d in devices if d['uid'] in uids]
            only |= pairs
        else:
            unrestricted |= {d['uid'] for d in found}
        if not found:
            unmatched.append(token)
        chosen.update((d['uid'], d) for d in found)
    if not chosen:
        raise Selection('No MCU matches: ' + ', '.join(unmatched) + (f' (vendor {vendor})' if vendor else ''))
    allowed = lambda uid, compiler: uid in unrestricted or (uid, compiler) in only
    return [chosen[uid] for uid in sorted(chosen)], allowed, unmatched


def parse_hours(value):
    match = re.fullmatch(r'(\d+)([hd])', value.lower())
    if not match or int(match[1]) == 0:
        raise Selection(f'updated:{value}: write hours or days, e.g. updated:12h or updated:2d')
    return int(match[1]) * (24 if match[2] == 'd' else 1)


def _by_kind(kind, value, devices):
    pattern = common.normal(value)
    if not any(char in pattern for char in '*?'):
        pattern = f'*{pattern}*' if kind != 'package' else pattern
    values = {'vendor': lambda d: [d['vendor'].replace(' ', '')], 'family': lambda d: [d['family']],
              'package': lambda d: [p for p in d['packages'].values() if isinstance(p, str)]}[kind]
    return [d for d in devices if any(fnmatch.fnmatchcase(common.normal(v), pattern) for v in values(d))]


def _by_name(token, devices, by_name, package_names, vendors):
    '''An MCU, a package, a vendor, a * ? pattern, or the first letters of MCU names, in that order.'''
    name = common.normal(token)
    if any(char in token for char in '*?'):
        return [d for d in devices if fnmatch.fnmatchcase(common.normal(d['uid']), name)
                or fnmatch.fnmatchcase(common.normal(d['name']), name)
                or any(isinstance(p, str) and fnmatch.fnmatchcase(common.normal(p), name) for p in d['packages'].values())]
    if name in by_name:
        return by_name[name]
    if token.lower() in package_names:
        return [d for d in devices if token.lower() in d['packages'].values()]
    if name in vendors:
        return [d for d in devices if d['vendor'] == vendors[name]]
    return [d for d in devices if common.normal(d['uid']).startswith(name) or common.normal(d['name']).startswith(name)]


def build_list(devices, allowed, compilers, metadata, coverage):
    '''
    [{uid, vendor, compiler, package}] and the MCUs that cannot be built, as failed results:
    a compiler without a core package, or a package that is in no release.
    '''
    builds, impossible = [], []
    for device in devices:
        for compiler in device['compilers']:
            if (compilers is not None and compiler not in compilers) or not allowed(device['uid'], compiler):
                continue
            package = device['packages'].get(compiler)
            item = {'uid': device['uid'], 'vendor': device['vendor'], 'compiler': compiler, 'package': package or ''}
            if not package:
                impossible.append({**item, 'status': 'fail', 'stage': 'database',
                                   'error': 'The database has no core package for this MCU and compiler'})
            elif not metadata.get(package, {}).get('release_tag'):
                impossible.append({**item, 'status': 'fail', 'stage': 'package',
                                   'error': f'Core package {package} is in no core_packages release'})
            else:
                builds.append(item)
    if coverage:
        groups = defaultdict(list)
        for item in builds:
            groups[item['compiler'], item['package']].append(item)
        # Evenly spread over the package, so the first and last MCU are among them
        builds = [group[i] for group in groups.values() for i in spread(len(group), coverage)]
    return builds, impossible


def spread(count, wanted):
    if count <= wanted:
        return list(range(count))
    if wanted == 1:
        return [0]
    return sorted({round(i * (count - 1) / (wanted - 1)) for i in range(wanted)})


def split_jobs(builds, max_jobs=MAX_JOBS, job_minutes=JOB_MINUTES):
    '''Jobs of one compiler each. MCUs of a package stay together where possible.'''
    by_compiler = defaultdict(list)
    for item in sorted(builds, key=lambda b: (b['compiler'], b['package'], b['uid'])):
        by_compiler[item['compiler']].append(item)
    minutes = job_minutes
    while True:
        jobs = []
        for compiler, items in sorted(by_compiler.items()):
            size = max(1, int(minutes * 60 / SLOW_COMPILERS.get(compiler, SECONDS_PER_BUILD)))
            parts = math.ceil(len(items) / size)
            for part in range(parts):
                chunk = items[part * len(items) // parts:(part + 1) * len(items) // parts]
                jobs.append({'id': len(jobs) + 1, 'compiler': compiler, 'part': part + 1, 'parts': parts, 'builds': chunk})
        if len(jobs) <= max_jobs:
            return jobs
        minutes *= 1.25


def api(path, token, raw=False):
    request = urllib.request.Request(f'https://api.github.com/{path}', headers={
        'Accept': 'application/vnd.github+json', 'User-Agent': 'core-build'})
    if token:
        request.add_unredirected_header('Authorization', f'Bearer {token}')
    with urllib.request.urlopen(request, timeout=120) as response:
        data = response.read()
    return data if raw else json.loads(data)


def recent_packages(hours, metadata, token):
    '''Names of the core packages whose release asset was uploaded in the last hours.'''
    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)
    current = {(item.get('release_tag'), name) for name, item in metadata.items()}
    names, page = set(), 1
    while True:
        releases = api(f'repos/{common.CORE_REPO}/releases?per_page=50&page={page}', token)
        for release in releases:
            for asset in release['assets']:
                name = asset['name'].removesuffix('.7z')
                if (release['tag_name'], name) in current and \
                        datetime.datetime.fromisoformat(asset['updated_at'].replace('Z', '+00:00')) >= since:
                    names.add(name)
        if len(releases) < 50:
            return names
        page += 1


def failed_builds(run_id, token):
    '''(uid, compiler) of the builds that did not pass in an earlier run of this workflow.'''
    repo = os.environ.get('GITHUB_REPOSITORY', 'MikroElektronika/SDK-Build-Tool')
    try:
        artifacts = api(f'repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100&name=core-build-report', token)['artifacts']
        artifact = next(a for a in artifacts if not a['expired'])
        data = api(f"repos/{repo}/actions/artifacts/{artifact['id']}/zip", token, raw=True)
        results = json.loads(zipfile.ZipFile(io.BytesIO(data)).read('results.json'))
    except (OSError, StopIteration, KeyError) as error:
        raise Selection(f'failed:{run_id}: that run has no core-build-report to read ({error or "none found"})') from error
    return {(r['uid'], r['compiler']) for r in results['results'] if r['status'] != 'pass'}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', default='plan')
    out = Path(parser.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    env = lambda name, default='': os.environ.get(name, default).strip()
    token = env('GITHUB_TOKEN')
    options = {'mcus': env('MCUS'), 'vendor': env('VENDOR'), 'compiler': env('COMPILER', 'All compilers'),
               'coverage': env('COVERAGE', 'Every MCU'), 'necto': env('NECTO', 'live'),
               'database': env('DATABASE', 'live'), 'database_branch': env('DATABASE_BRANCH')}
    if options['vendor'].startswith('('):      # "(any vendor)" of the drop-down list
        options['vendor'] = ''
    plan = {'options': options, 'jobs': [], 'impossible': [], 'unmatched': [], 'error': ''}
    try:
        try:
            database = common.fetch_database(out / 'db', options['database'], options['database_branch'])
            metadata = common.fetch_core_metadata(out / 'db')
        except RuntimeError as error:
            raise Selection(f'Could not read the database or the core package list: {error}') from error
        devices = common.load_devices(database)
        names = common.compiler_names(database)
        plan['compilers'] = {uid: name for uid, (name, _) in names.items()}
        chosen, allowed, plan['unmatched'] = select(
            options['mcus'], devices, metadata, options['vendor'],
            recent=lambda hours: recent_packages(hours, metadata, token), failed=lambda run: failed_builds(run, token))
        builds, plan['impossible'] = build_list(
            chosen, allowed, common.COMPILER_GROUPS[options['compiler']], metadata, COVERAGE[options['coverage']])
        if not builds and not plan['impossible']:
            raise Selection(f"None of the {len(chosen)} selected MCUs is supported by {options['compiler']}.")
        plan['jobs'] = split_jobs(builds)
    except Selection as error:
        plan['error'] = str(error)
    publish(plan, out, 'MCUs')


def publish(plan, out, noun):
    '''Writes plan.json and the job matrix, and ends with an error when there is nothing to build.'''
    (out / 'plan.json').write_text(json.dumps(plan), encoding='utf-8')

    matrix = [{'id': job['id'], 'name': f"{plan.get('compilers', {}).get(job['compiler'], job['compiler'])}"
               f"{' ' + str(job['part']) + '/' + str(job['parts']) if job['parts'] > 1 else ''} ({len(job['builds'])} {noun})"}
              for job in plan['jobs']]
    common.set_output(matrix=json.dumps(matrix), jobs=str(len(matrix)))
    if plan['error']:
        print(f"::error::{plan['error']}")
        sys.exit(1)
    if plan['unmatched']:
        print(f"::warning::Nothing matches: {', '.join(plan['unmatched'])}")
    total = sum(len(job['builds']) for job in plan['jobs'])
    print(f"{total} builds in {len(matrix)} jobs, {len(plan['impossible'])} that cannot be built.")
    for job in matrix:
        print(f"  {job['id']:3} {job['name']}")


if __name__ == '__main__':
    main()
