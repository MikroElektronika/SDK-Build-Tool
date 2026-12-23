'''
Builds the MCUs of one job the way NECTO Studio does: NECTO's own recursive_build_tool configures,
builds and installs the core package for a bare metal setup, then an empty NECTO project is linked
with it, so the startup file and the linker script are checked too.

  python core_build/build.py --plan plan/plan.json --job 3 --out result

Needs Linux with sudo (Xvfb and libraries are installed by the workflow). Writes result/results.json and
result/logs/<compiler>/<MCU>.txt for every failed build. A failed build does not fail this script.
'''

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import common

HOME = Path.home()
APP = HOME / 'MikroElektronika'
DATA = HOME / '.MIKROE' / 'NECTOStudio7'
TOOL = APP / 'NECTOStudio' / 'bin' / 'recursive_build_tool'
WORK = HOME / 'core_build'
INSTALLER = 'https://software-update.mikroe.com/NECTOStudio7/{channel}/necto/linux/NECTOInstaller.zip'
BASE_PACKAGES = ['necto_installer', 'necto_application', 'database', 'clocks', 'schemas', 'mikroe_utils_common',
                 'preinit', 'unit_test_lib', 'mikrosdk']
BUILD_TIMEOUT = 240
# More failures than this are not flaky builds: they are not repeated
MAX_RETRIES = 40


def log(text):
    print(f'[{time.strftime("%H:%M:%S")}] {text}', flush=True)


def run(command, timeout, **options):
    '''subprocess.run that also ends the children (cmake, ninja, compilers) on a timeout.'''
    process = subprocess.Popen([str(part) for part in command], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, errors='replace', start_new_session=True, **options)
    try:
        out, err = process.communicate(timeout=timeout)
        return process.returncode, out, err
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        out, err = process.communicate()
        return None, out, err


def install_necto(channel, compiler_package):
    '''NECTO Studio with the compiler, by its command line installer.'''
    WORK.mkdir(parents=True, exist_ok=True)
    common.unpack(common.download(INSTALLER.format(channel=channel), WORK / 'installer.zip'), WORK)
    installer = WORK / 'NECTOInstaller'
    installer.chmod(0o755)
    for attempt in range(1, 4):
        log(f'Installing NECTO Studio ({channel}) and {compiler_package}, attempt {attempt}')
        code, out, err = run([installer, 'installer', '--install-packages', *BASE_PACKAGES, compiler_package, APP, DATA],
                             timeout=1500, cwd=HOME)
        installed = {}
        if (APP / 'installed_packages.json').is_file():
            installed = json.loads((APP / 'installed_packages.json').read_text(encoding='utf-8'))
        if TOOL.is_file() and compiler_package in installed and 'mikrosdk' in installed:
            break
        log(f'Not complete (exit code {code}): {(out + err)[-1500:]}')
    else:
        raise RuntimeError(f'The NECTO installer did not install {compiler_package}')
    # The installer leaves these for NECTO's first start to move. The number in instance_uuid.txt leads the tools
    # to the data folder (NECTOStudio.conf); it is written next to the installer.
    instance = WORK / 'instance_uuid.txt'
    if not instance.is_file():
        raise RuntimeError('The NECTO installer wrote no instance_uuid.txt')
    shutil.move(instance, APP / 'instance_uuid.txt')
    if (APP / 'installer_tmp').is_file():
        (APP / 'installer_tmp').replace(APP / 'installer')
    return {name: installed.get(name, {}).get('version', '') for name in ('necto_application', 'mikrosdk', compiler_package)}


def prepare_libraries():
    '''Ubuntu 24.04 has libtiff.so.6 only, NECTO is linked with libtiff.so.5. Returns the environment for the tool.'''
    folder = WORK / 'lib'
    folder.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, 'LANG': 'C.UTF-8', 'LD_LIBRARY_PATH': str(folder)}
    system = Path('/usr/lib/x86_64-linux-gnu')
    if not (system / 'libtiff.so.5').exists() and (system / 'libtiff.so.6').exists() and not (folder / 'libtiff.so.5').exists():
        (folder / 'libtiff.so.5').symlink_to(system / 'libtiff.so.6')
    _, out, _ = run(['ldd', TOOL], 30, env=env)
    missing = re.findall(r'(\S+) => not found', out)
    if missing:
        raise RuntimeError(f'recursive_build_tool needs libraries this runner does not have: {", ".join(missing)}')
    return env


def prepare_compiler(compiler):
    '''XC compilers: their licence manager must be setuid root.'''
    if compiler.startswith('mchp_xc'):
        number = compiler.removeprefix('mchp_xc')
        for xclm in (DATA / 'packages' / 'compilers').glob(f'xc{number}/**/bin/xclm'):
            subprocess.run(['sudo', 'chown', 'root:root', str(xclm)], check=True)
            subprocess.run(['sudo', 'chmod', '4755', str(xclm)], check=True)
            log(f'{xclm} is setuid root')


def prepare_database(source_dir, sdk_version, uids):
    '''
    NECTO's database, reduced to the MCUs of this job and the GENERIC boards. The tool goes through every board
    and copies the whole file for every build, so this is what keeps a build at a few seconds.
    '''
    target = DATA / 'databases' / 'necto_db.db'
    for folder in ('queries', 'queries_v2'):
        if (source_dir / folder).is_dir():
            shutil.copytree(source_dir / folder, target.parent / folder, dirs_exist_ok=True)
    shutil.copyfile(source_dir / 'necto_db.db', target)
    db = sqlite3.connect(target)
    db.execute('CREATE TEMP TABLE Wanted (uid TEXT PRIMARY KEY)')
    db.executemany('INSERT INTO Wanted VALUES (?)', [(uid,) for uid in uids])
    db.execute("CREATE TEMP TABLE Generic AS SELECT uid FROM Boards WHERE uid LIKE 'GENERIC\\_%' ESCAPE '\\'")
    db.execute('DELETE FROM Devices WHERE uid NOT IN (SELECT uid FROM Wanted)')
    db.execute('DELETE FROM Boards WHERE uid NOT IN (SELECT uid FROM Generic)')
    for (table,) in db.execute("SELECT name FROM main.sqlite_master WHERE type = 'table'").fetchall():
        columns = {row[1] for row in db.execute(f'PRAGMA main.table_info("{table}")')}
        for column, wanted in (('device_uid', 'Wanted'), ('board_uid', 'Generic')):
            if column in columns and table != 'DeviceDetails':
                db.execute(f'DELETE FROM main."{table}" WHERE {column} NOT IN (SELECT uid FROM {wanted})')
    db.execute('DELETE FROM DeviceDetails WHERE uid NOT IN (SELECT uid FROM Wanted)')

    # The tool takes the newest SDK marked as installed; NECTO marks it when it starts, the installer does not
    row = db.execute("SELECT uid FROM SDKs WHERE name LIKE 'mikroSDK%' AND version = ? AND uid LIKE 'mikrosdk\\_v%' ESCAPE '\\'",
                     (sdk_version,)).fetchone()
    if not row:
        raise RuntimeError(f'mikroSDK {sdk_version} (installed by NECTO) is not in the database')
    db.execute('UPDATE SDKs SET installed = (uid = ?)', row)
    # An MCU that is not linked to this SDK would be left out without a word. For bare metal it does not matter.
    db.execute('INSERT OR IGNORE INTO SDKToDevice (sdk_uid, device_uid) SELECT ?, uid FROM Wanted', row)
    db.execute('INSERT OR IGNORE INTO SDKToBoard (sdk_uid, board_uid) SELECT ?, uid FROM Generic', row)
    db.commit()
    db.execute('VACUUM')
    db.close()


def install_core_packages(names, metadata):
    '''The packages as they are in the core_packages releases now, indexed or not. Returns {name: error}.'''
    errors = {}

    def install(name):
        entry = metadata[name]
        target = Path(entry['install_location'].replace('%APPLICATION_DATA_DIR%', str(DATA)))
        archive = common.download(common.package_url(entry), WORK / 'packages' / f'{name}.7z')
        shutil.rmtree(target, ignore_errors=True)
        common.unpack(archive, target)
        archive.unlink()

    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        futures = {pool.submit(install, name): name for name in names}
        for future in concurrent.futures.as_completed(futures):
            if future.exception():
                errors[futures[future]] = str(future.exception())
    return errors


def extract_setups(compiler, env, out_dir):
    '''{MCU uid: setup file} written by the tool, marked as bare metal.'''
    folder = WORK / 'setups'
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    code, out, err = run([TOOL, 'extract', '-c', compiler, '-i', folder, '-k', 'true', '-b', 'false', '-r', '.+'], 1800, env=env)
    setups = {}
    for path in folder.glob('*.json'):
        setup = json.loads(path.read_text(encoding='utf-8'))
        # -k true lists the MCUs without mikroSDK support, but the setups are written as "not bare metal"
        setup['sdk']['isBareMetal'] = True
        path.write_text(json.dumps(setup), encoding='utf-8')
        setups[setup['target']['mcu']['uid']] = path
    missing = folder / 'missingDefs.txt'
    lost = missing.read_text(encoding='utf-8').split('\n') if missing.is_file() else []
    log(f'{len(setups)} setups extracted (exit code {code}), {len([x for x in lost if x])} without a definition file')
    if not setups and not any(lost):
        (out_dir / 'extract.log').write_text(f'{out}\n===== stderr\n{err}', encoding='utf-8')
        raise RuntimeError('recursive_build_tool extracted no setup at all (see extract.log in the artifact of this job)')
    return setups, {common.normal(Path(line).stem): line for line in lost if line}


def make_project(folder):
    '''NECTO's empty project. The tool writes the startup file and linker script next to its output folder:
    links put them where the project looks for them (.meproject/setup), as NECTO Studio does.'''
    project, output = folder / 'project', folder / 'out'
    output.mkdir(parents=True)
    template = DATA / 'templates' / 'project_templates' / '0_mikrosdk2'
    for name in ('CMakeLists.txt', 'main.c'):
        (project / '.meproject' / 'setup').mkdir(parents=True, exist_ok=True)
        text = (template / name).read_text(encoding='utf-8')
        # mikroC projects also link mikroSDK's sprint library, which a bare metal setup does not have
        text = re.sub(r'if \(\$\{TOOLCHAIN_LANGUAGE\} MATCHES "MikroC"\)\s*target_compile_options\([^)]*lib_sprint\.a[^)]*\)\s*endif\(\)', '', text)
        (project / name).write_text(text.replace('${PROJECT_NAME}', 'core_check')
                                    .replace('${PROJECT_TYPE_VALUE}', 'standard'), encoding='utf-8')
    for name in ('FileLinker', 'FileStartup'):
        (project / '.meproject' / 'setup' / name).mkdir()
        (output / name).symlink_to(project / '.meproject' / 'setup' / name)
    return project / 'CMakeLists.txt', output


def parse_output(out):
    '''(passed or None, stage, text) of a build. The exit code says nothing: the tool may crash when it ends.'''
    decoder, reports, position = json.JSONDecoder(), [], 0
    while (position := out.find('{', position)) >= 0:
        try:
            value, end = decoder.raw_decode(out, position)
        except ValueError:
            position += 1
            continue
        if isinstance(value, dict) and 'status' in value:
            reports.append(value)
        position = max(end, position + 1)
    stage = 'link' if 'Build SDK success!' in out else 'core'
    if not reports:
        return None, stage, out
    failed = [r for r in reports if r['status'] != 'pass']
    if failed:
        return False, stage, max((str(r.get('fail_reason') or '') for r in failed), key=len)
    return True, stage, ''


def build(uid, setup, env):
    '''One result: status pass / fail, stage, the first error and the whole output.'''
    folder = WORK / 'builds' / re.sub(r'[^\w.-]', '_', uid)
    shutil.rmtree(folder, ignore_errors=True)
    started = time.time()
    try:
        project, output = make_project(folder)
        code, out, err = run([TOOL, 'build', '-j', setup, '-i', output, '-p', project], BUILD_TIMEOUT, env=env)
        passed, stage, text = parse_output(out)
        if passed and not link_inputs_used(setup, folder):
            passed, stage, text = False, 'link', 'error: NECTO generated no linker script or startup file for this MCU'
        if code is None:
            passed, text = False, f'error: no result after {BUILD_TIMEOUT} seconds\n{text}'
        elif passed is None:
            passed, text = False, f'error: recursive_build_tool ended without a result (exit code {code})\n{out}\n{err}'
    except OSError as error:
        passed, stage, text = False, 'core', f'error: {error}'
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    result = {'status': 'pass' if passed else 'fail', 'seconds': round(time.time() - started, 1)}
    if not passed:
        result.update(stage=stage, error=first_error(text), log=text)
    return result


GNU = ('gcc_arm_none_eabi', 'clang-llvm', 'xpack-riscv-none-embed-gcc', 'clang-llvm-riscv', 'rx-elf-gcc', 'llvm-rl78-elf')


def link_inputs_used(setup, folder):
    '''GCC and Clang: without a linker script and a startup file the project still links, but to nothing useful.'''
    toolchain = json.loads(Path(setup).read_text(encoding='utf-8'))['toolchain']['uid']
    if toolchain not in GNU:
        return True
    files = [p for p in (folder / 'project' / '.meproject' / 'setup').rglob('*') if p.is_file()]
    inside = [p for p in folder.rglob('*') if p.is_file() and p.suffix.lower() in ('.ld', '.s')]
    suffixes = {p.suffix.lower() for p in files + inside}
    return {'.ld', '.s'} <= suffixes


ERROR_LINES = re.compile(r'(?:\berror\b\s*(?:\[[^\]]*\])?\s*[:(]|CMake Error|undefined (?:reference|symbol)|multiple definition|'
                         r'syntax error|unrecognized|unresolved|region .* overflowed|will not fit|No such file|cannot find|not found|FAILED)', re.IGNORECASE)
NOISE = re.compile(r'^(?:ninja: build stopped|FAILED:|\s*$)|Configuring incomplete|ld returned \d|linker command failed|'
                   r'subcommand failed|^ClickBuilder failed', re.IGNORECASE)


def first_error(text):
    '''The line that says what went wrong, with the file paths shortened.'''
    lines = [line.strip() for line in text.replace('\r', '').split('\n')]
    for i, line in enumerate(lines):
        if ERROR_LINES.search(line) and not NOISE.search(line):
            # "CMake Error at file:12 (function):" has its message in the next lines
            if re.match(r'CMake Error.*:$', line):
                line = ' '.join([line] + [x for x in lines[i + 1:i + 5] if x][:2])
            return shorten(line)
    rest = [line for line in lines if line and not NOISE.search(line)]
    return shorten(rest[-1]) if rest else 'No output'


def shorten(line):
    line = re.sub(r'(?:/[^\s:"\'()]+)+/([^\s/:"\'()]+)', r'\1', line)
    return re.sub(r'\s+', ' ', line)[:300]


def run_builds(items, setups, env, workers, deadline, report):
    '''Builds every item; what is not started at the deadline is left out as "skipped".'''
    results = {}

    def one(item):
        if time.time() > deadline:
            return {'status': 'skipped', 'error': 'Not built: the job came close to its time limit'}
        return build(item['uid'], setups[item['uid']], env)

    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        futures = {pool.submit(one, item): item['uid'] for item in items}
        for future in concurrent.futures.as_completed(futures):
            uid = futures[future]
            results[uid] = future.result()
            report(uid, results[uid], len(results), len(items))
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--plan', required=True)
    parser.add_argument('--job', type=int, required=True)
    parser.add_argument('--out', default='result')
    parser.add_argument('--minutes', type=float, default=330, help='time limit of the whole script')
    parser.add_argument('--skip-install', action='store_true', help='NECTO is installed already (local runs)')
    args = parser.parse_args()
    started = time.time()
    plan = json.loads(Path(args.plan).read_text(encoding='utf-8'))
    job = next(job for job in plan['jobs'] if job['id'] == args.job)
    compiler, items = job['compiler'], job['builds']
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    data = {'job': job['id'], 'compiler': compiler, 'versions': {}, 'results': [], 'error': ''}

    def save(results):
        data['results'] = [{**item, **{k: v for k, v in results[item['uid']].items() if k != 'log'}} if item['uid'] in results
                           else {**item, 'status': 'skipped', 'error': data['error'] or 'Not built'} for item in items]
        data['minutes'] = round((time.time() - started) / 60, 1)
        (out / 'results.json').write_text(json.dumps(data, indent=1), encoding='utf-8')

    results = {}
    try:
        source = WORK / 'database'
        shutil.rmtree(source, ignore_errors=True)
        database = common.fetch_database(source, plan['options']['database'], plan['options']['database_branch'])
        compiler_package = common.compiler_names(database)[compiler][1]
        if args.skip_install:
            installed = json.loads((APP / 'installed_packages.json').read_text(encoding='utf-8'))
            data['versions'] = {n: installed[n]['version'] for n in ('necto_application', 'mikrosdk', compiler_package)}
        else:
            data['versions'] = install_necto(plan['options']['necto'], compiler_package)
        log(f"Installed: {data['versions']}")
        env = prepare_libraries()
        prepare_compiler(compiler)
        prepare_database(source, data['versions']['mikrosdk'], [item['uid'] for item in items])
        common.download(f'{common.GITHUB}/core_packages/releases/latest/download/clocks.json', DATA / 'clocks.json')
        metadata = common.fetch_core_metadata(WORK / 'packages')
        packages = sorted({item['package'] for item in items})
        log(f'Installing {len(packages)} core packages')
        errors = install_core_packages(packages, metadata)
        setups, lost = extract_setups(compiler, env, out)

        ready = []
        for item in items:
            if item['package'] in errors:
                results[item['uid']] = {'status': 'fail', 'stage': 'package', 'error': shorten(errors[item['package']])}
            elif item['uid'] not in setups:
                definition = lost.get(common.normal(item['uid']))
                results[item['uid']] = {'status': 'fail', 'stage': 'setup', 'error':
                                        f"The core package has no definition file {Path(definition).name}" if definition else
                                        'NECTO offers no setup for this MCU and compiler (GENERIC board, SDK or package link missing in the database)'}
            else:
                ready.append(item)

        def report(uid, result, done, total):
            if result['status'] != 'pass':
                log(f"{done}/{total} {result['status'].upper()} {uid}: {result.get('error')}")
                if result.get('log'):
                    folder = out / 'logs' / compiler
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / f'{re.sub(r"[^A-Za-z0-9_.-]", "_", uid)}.txt').write_text(result['log'], encoding='utf-8')
            elif done % 25 == 0 or done == total:
                log(f'{done}/{total} built')
            if done % 50 == 0:
                save({**results, **{uid: result}, **partial})
            partial[uid] = result

        partial = {}
        workers = os.cpu_count() or 2
        deadline = started + args.minutes * 60 - BUILD_TIMEOUT
        log(f'Building {len(ready)} MCUs, {workers} at a time')
        built = run_builds(ready, setups, env, workers, deadline, report)
        again = [item for item in ready if built[item['uid']]['status'] == 'fail']
        if again and len(again) <= MAX_RETRIES:
            log(f'Repeating {len(again)} failed builds, one at a time')
            for uid, result in run_builds(again, setups, env, 1, deadline, report).items():
                if result['status'] == 'pass':
                    built[uid] = {**result, 'repeated': True}
                    (out / 'logs' / compiler / f'{re.sub(r"[^A-Za-z0-9_.-]", "_", uid)}.txt').unlink(missing_ok=True)
        results.update(built)
    except Exception as error:      # the report needs the results of this job in every case
        data['error'] = f'The job stopped: {error}'
        log(data['error'])
        save(results)
        raise
    save(results)
    counts = {s: sum(r['status'] == s for r in data['results']) for s in ('pass', 'fail', 'skipped')}
    log(f"Done in {data['minutes']} minutes: {counts}")


if __name__ == '__main__':
    sys.exit(main())
