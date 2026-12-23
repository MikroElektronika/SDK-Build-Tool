'''
Boards and MCU cards of mikroSDK, for build.py.

A pin the MCU does not have is a warning and not a failure: headers of MCU cards are shared by several MCUs, and
projects build as long as they do not use that pin.

The whole mikroSDK is built for the board, as NECTO Studio does for a setup, and then a project that includes board.h
and uses every pin the board and MCU card headers define. board.h is only compiled by projects, so building mikroSDK
alone would not notice a mistake in it, and a macro with a wrong pin is only noticed where it is used.

NECTO offers a board whose MCU mikroSDK does not support for bare metal only. There is no HAL for these, so the board
is built and linked for bare metal, and its headers are compiled with empty pin definitions.
'''

import json
import re
import shutil
from collections import defaultdict
from pathlib import Path

import common


def install_mikrosdk(commit, folder, data):
    '''mikroSDK of the commit in place of the installed one, which has no boards. Returns its folder.'''
    shutil.rmtree(folder, ignore_errors=True)
    source = common.fetch_mikrosdk(commit, folder)
    target = data / 'packages' / 'sdk' / 'mikroSDK_v2' / 'src'
    # In the repository the manifest has a placeholder for the version
    manifest = (target / 'manifest.json').read_bytes()
    shutil.rmtree(target)
    shutil.move(source, target)
    (target / 'manifest.json').write_bytes(manifest)
    # A card package installs mcu_card.h in a folder with the name of the MCU's definition file
    for header in list((target / 'bsp' / 'board' / 'include' / 'mcu_cards').glob('*/mcu_card.h')):
        header.rename(header.with_suffix('.source'))
    return target


def extract(items, sdk, compiler, env, out_dir):
    '''{uid of the build: setup file} and the missing definition files.'''
    import build
    found, lost, output = defaultdict(list), {}, ''
    for bare in sorted({item['bare'] for item in items}):
        setups, missing, text = build.run_extract(compiler, env, bare, build.WORK / f'setups_{"bare" if bare else "sdk"}')
        output += text
        lost.update((common.normal(Path(line).stem), line) for line in missing)
        for path, setup in setups:
            target = setup['target']
            found[bare, target['board']['uid'], target['mcu']['uid']].append((target['display']['uid'] != 'NO_DISPLAY', path))
    if not found and not lost:
        build.nothing_extracted(output, out_dir)
    result = {}
    for item in items:
        # Without a display where the board can be used like that, else with its first one
        choices = sorted(found.get((item['bare'], item['board'], item['mcu']), []))
        if choices:
            result[item['uid']] = choices[0][1]
            install_card(choices[0][1], sdk)
    return result, lost


def read(setup):
    data = json.loads(Path(setup).read_text(encoding='utf-8'))
    return data, data['build_system']['settings']


def card_folder(setup, sdk):
    '''(folder of the card, name of the MCU's folder in it) or None.'''
    data, settings = read(setup)
    card = settings.get('_MSDK_MCU_CARD_NAME_')
    if not card:
        return None
    return sdk / 'bsp' / 'board' / 'include' / 'mcu_cards' / card.lower(), settings['MCU_NAME']


def install_card(setup, sdk):
    card = card_folder(setup, sdk)
    if card and (card[0] / 'mcu_card.source').is_file():
        (card[0] / card[1]).mkdir(exist_ok=True)
        shutil.copyfile(card[0] / 'mcu_card.source', card[0] / card[1] / 'mcu_card.h')


def headers(setup, sdk):
    '''The headers of the board: board.h and what it brings in. A missing one has no file.'''
    _, settings = read(setup)
    include = sdk / 'bsp' / 'board' / 'include'
    board = common.sdk_boards(sdk).get(settings.get('_MSDK_BOARD_NAME_', ''))
    found = {'board.h': board / 'board.h' if board else None}
    card = card_folder(setup, sdk)
    if card:
        found['mcu_card.h'] = card[0] / card[1] / 'mcu_card.h'
    text = found['board.h'].read_text(encoding='utf-8', errors='replace') if board and found['board.h'].is_file() else ''
    if '"shield.h"' in text:
        found['shield.h'] = include / 'shields' / (settings.get('_MSDK_SHIELD_') or 'none').lower() / 'shield.h'
    return found


def missing_files(item, setup, sdk):
    '''What mikroSDK does not have for this board, or an empty text.'''
    _, settings = read(setup)
    for name, path in headers(setup, sdk).items():
        if path is None:
            return f"mikroSDK has no board.cmake for {settings.get('_MSDK_BOARD_NAME_')}"
        if not path.is_file():
            return f"mikroSDK has no {name} for this board: {path.relative_to(sdk / 'bsp' / 'board' / 'include')}"
    return ''


def pins(text):
    '''{macro: pin} for the macros a header maps to a pin.'''
    return dict(re.findall(r'^[ \t]*#[ \t]*define[ \t]+(\w+)[ \t]+\(?(GPIO_\w+|HAL_PIN_NC)\b', text, re.M))


def missing_pins(log):
    '''The pins a build failed for, because the MCU does not have them. Empty when it failed for something else.'''
    names = []
    for line in log.split('\n'):
        if re.search(r'undeclared|undefined identifier', line, re.IGNORECASE):
            names += re.findall(r'\bGPIO_\w+', line)[:1]
    return list(dict.fromkeys(names))


PIN_WARNING = 'Uses pins the MCU does not have: '


def project_writer(setup, sdk):
    '''
    A function that turns NECTO's empty project into the check of this board. guarded: without the pins
    the MCU does not have, to see if the board can be used apart from them.
    '''
    data, _ = read(setup)
    bare = data['sdk']['isBareMetal']
    files = headers(setup, sdk)
    names = {}
    for path in files.values():
        names.update(pins(path.read_text(encoding='utf-8', errors='replace')))

    def write(cmake, guarded=False):
        folder = cmake.parent
        text = cmake.read_text(encoding='utf-8')
        if bare:
            stubs = folder / 'stubs'
            stubs.mkdir()
            for name in ('hal_target.h', 'mikrobus.h', 'dip_socket.h', 'pim_socket.h'):
                (stubs / name).write_text('', encoding='utf-8')
            folders = ' '.join(f'"{path.parent}"' for path in files.values())
            text += f'\ntarget_include_directories(core_check PRIVATE {folders} "{stubs}")\n'
            main = '#include "board.h"\n\nint main(void)\n{\n    return 0;\n}\n'
        else:
            text = text.replace('find_package(MikroC.Core REQUIRED)', 'find_package(MikroSDK.Board REQUIRED)\n'
                                'find_package(MikroSDK.Driver.GPIO.Out REQUIRED)\n'
                                'target_link_libraries(core_check PUBLIC MikroSDK.Board MikroSDK.Driver.GPIO.Out)\n\n'
                                'find_package(MikroC.Core REQUIRED)', 1)
            # One statement for each pin: the error names the macro, and 8-bit MCUs need no room for a table
            uses = '\n'.join((f'#if defined({name}) && defined({pin})' if guarded else f'#ifdef {name}') + f'\n    pin = (hal_pin_name_t){name};\n#endif' for name, pin in names.items())
            main = f'#include "drv_digital_out.h"\n#include "board.h"\n\nstatic volatile hal_pin_name_t pin;\n\nint main(void)\n{{\n{uses}\n    return 0;\n}}\n'
        cmake.write_text(text, encoding='utf-8')
        (folder / 'main.c').write_text(main, encoding='utf-8')
    return write
