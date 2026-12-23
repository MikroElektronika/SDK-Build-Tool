'''Shared by plan.py, build.py and report.py: downloads, database access, names.'''

import json
import os
import re
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

GITHUB = 'https://github.com/MikroElektronika'
CORE_REPO = 'MikroElektronika/core_packages'
SDK_REPO = 'MikroElektronika/mikrosdk_v2'
DB_RELEASE = f'{GITHUB}/general_packages/releases/download/general_packages_assets'
DB_RAW = 'https://raw.githubusercontent.com/MikroElektronika/general_packages'
CHANNELS = {'live': 'live', 'development': 'dev', 'experimental': 'experimental'}

COMPILER_GROUPS = {
    'All compilers': None,
    'GCC & Clang': ['gcc_arm_none_eabi', 'clang-llvm', 'xpack-riscv-none-embed-gcc', 'clang-llvm-riscv', 'rx-elf-gcc', 'llvm-rl78-elf'],
    'GCC': ['gcc_arm_none_eabi', 'xpack-riscv-none-embed-gcc', 'rx-elf-gcc'],
    'Clang': ['clang-llvm', 'clang-llvm-riscv', 'llvm-rl78-elf'],
    'XC': ['mchp_xc8', 'mchp_xc16', 'mchp_xc32'],
    'mikroC': ['mikrocarm', 'mikrocpic', 'mikrocpic32', 'mikrocdspic', 'mikrocavr'],
}


def download(url, path, token=None, attempts=5):
    '''Download url to path, with retries. A 4xx answer is final.'''
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, attempts + 1):
        try:
            request = urllib.request.Request(url, headers={'User-Agent': 'core-build'})
            if token:
                # Not sent on to the storage host GitHub redirects to
                request.add_unredirected_header('Authorization', f'Bearer {token}')
            with urllib.request.urlopen(request, timeout=120) as response, open(path, 'wb') as file:
                while block := response.read(1 << 20):
                    file.write(block)
            return path
        except urllib.error.HTTPError as error:
            if error.code < 500 and error.code != 429:
                raise RuntimeError(f'{url}: HTTP {error.code}') from error
            reason = error
        except OSError as error:
            reason = error
        if attempt == attempts:
            raise RuntimeError(f'{url}: {reason}')
        time.sleep(3 * attempt)


def unpack(archive, folder):
    Path(folder).mkdir(parents=True, exist_ok=True)
    result = subprocess.run(['7z', 'x', '-y', f'-o{folder}', str(archive)], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f'Could not unpack {archive}: {(result.stdout + result.stderr)[-500:]}')


def fetch_database(folder, channel, branch=''):
    '''necto_db.db (and NECTO's queries) of a published channel, with the database of a branch on top.'''
    name = f'database_{CHANNELS[channel]}'
    unpack(download(f'{DB_RELEASE}/{name}.7z', Path(folder) / f'{name}.7z'), folder)
    path = Path(folder) / 'necto_db.db'
    (Path(folder) / f'{name}.7z').unlink()
    if branch:
        quoted = urllib.request.quote(branch)
        download(f'{DB_RAW}/{quoted}/utils/databases/{name}/necto_db.db', path)
        for queries in ('queries', 'queries_v2'):
            for file in (Path(folder) / queries).glob('*.sql'):
                try:
                    download(f'{DB_RAW}/{quoted}/utils/databases/{queries}/{file.name}', file)
                except RuntimeError as error:
                    if 'HTTP 404' not in str(error):
                        raise
    if path.read_bytes()[:15] != b'SQLite format 3':
        raise RuntimeError(f'{name} of {branch or "the release"} is not an SQLite database')
    return path


def fetch_core_metadata(folder):
    '''{package name: entry of the published metadata.json}'''
    path = download(f'{GITHUB}/core_packages/releases/latest/download/metadata.json', Path(folder) / 'metadata.json')
    return {item['name']: item for item in json.loads(path.read_text(encoding='utf-8'))}


def fetch_mikrosdk(commit, folder):
    '''The sources of mikroSDK at a commit. Returns their folder.'''
    folder = Path(folder)
    archive = download(f'https://codeload.github.com/{SDK_REPO}/tar.gz/{commit}', folder / 'mikrosdk.tar.gz')
    result = subprocess.run(['tar', '-xzf', str(archive), '-C', str(folder)], capture_output=True, text=True)
    archive.unlink()
    found = [path.parent for path in folder.glob('*/manifest.json')]
    if result.returncode or len(found) != 1:
        raise RuntimeError(f'Could not unpack mikroSDK: {result.stderr[-300:]}')
    return found[0]


def sdk_boards(sdk):
    '''{_MSDK_BOARD_NAME_: folder with board.h} as the board.cmake files of mikroSDK have them.'''
    boards = {}
    for path in sorted((Path(sdk) / 'bsp' / 'board' / 'include' / 'boards').glob('*/board.cmake')):
        text = path.read_text(encoding='utf-8', errors='replace')
        folder = re.search(r'set\s*\(\s*BOARD_PATH\s+"([^"]+)"', text)
        for name in re.findall(r'_MSDK_BOARD_NAME_\}?"?\s+(?:STREQUAL|MATCHES)\s+"([^"]+)"', text):
            boards[name] = Path(sdk) / 'bsp' / 'board' / folder[1] if folder else path.parent
    return boards


def package_url(entry):
    return f"{GITHUB}/core_packages/releases/download/{entry['release_tag']}/{entry['name']}.7z"


def load_devices(db_path):
    '''[{uid, name, vendor, family, core, packages: {compiler: package}, compilers: [...]}], without MCU cards.'''
    db = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    try:
        compilers = {}
        for device, compiler in db.execute('SELECT device_uid, compiler_uid FROM CompilerToDevice ORDER BY compiler_uid'):
            compilers.setdefault(device, []).append(compiler)
        devices = []
        for uid, name, vendor, family, config, core_info, packages in db.execute(
                'SELECT uid, name, vendor, family_uid, sdk_config, core_info, installer_package FROM Devices '
                'WHERE uid NOT IN (SELECT uid FROM DeviceDetails WHERE is_mcu_card = 1) ORDER BY uid'):
            core = _json(config).get('CORE_NAME') or '/'.join(
                str(item.get('core_name_define')) for item in (_json(core_info) or []) if isinstance(item, dict))
            devices.append({'uid': uid, 'name': name or uid, 'vendor': vendor or 'Unknown', 'family': family or '',
                            'core': core or '', 'packages': _json(packages) or {}, 'compilers': compilers.get(uid, [])})
        return devices
    finally:
        db.close()


def compiler_names(db_path):
    db = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    try:
        return {uid: (name, package) for uid, name, package in db.execute('SELECT uid, name, installer_package FROM Compilers')}
    finally:
        db.close()


def _json(text):
    try:
        return json.loads(text) if text else {}
    except ValueError:
        return {}


def normal(name):
    '''Def files and package tags spell "AT32F423K8U7_4", the database "AT32F423K8U7-4".'''
    return re.sub(r'\s+', ' ', name.strip()).upper().replace('_', '-')


def set_output(**values):
    path = os.environ.get('GITHUB_OUTPUT')
    for key, value in values.items():
        if path:
            with open(path, 'a', encoding='utf-8') as file:
                file.write(f'{key}={value}\n')
        else:
            print(f'{key}={value[:300] if isinstance(value, str) else value}')
