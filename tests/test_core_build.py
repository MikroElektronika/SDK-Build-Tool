import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'core_build'))
import board_check
import boards_plan
import build
import common
import plan
import report


def device(uid, vendor='STMicroelectronics', package='arm_gcc_clang_stm32f4x', core='M4', compilers=('gcc_arm_none_eabi', 'clang-llvm')):
    return {'uid': uid, 'name': uid, 'vendor': vendor, 'family': '', 'core': core,
            'packages': {c: package for c in compilers}, 'compilers': list(compilers)}


DEVICES = [device('STM32F407ZG'), device('STM32F407VG'), device('STM32F103C8', package='arm_gcc_clang_stm32f1x', core='M3'),
           device('EFR32MG24', 'Silicon Labs', 'arm_gcc_clang_efr32mg24b', 'M33')]


def chosen(text, vendor='', **options):
    return [d['uid'] for d in plan.select(text, DEVICES, {}, vendor, **options)[0]]


class Selection(unittest.TestCase):
    def test_tokens(self):
        self.assertEqual(chosen('stm32f407zg'), ['STM32F407ZG'])
        self.assertEqual(chosen('STM32F4'), ['STM32F407VG', 'STM32F407ZG'])
        self.assertEqual(chosen('*ZG, efr32mg24'), ['EFR32MG24', 'STM32F407ZG'])
        self.assertEqual(chosen('/^STM32F(1|4).*[8]$/'), ['STM32F103C8'])
        self.assertEqual(chosen('arm_gcc_clang_stm32f1x'), ['STM32F103C8'])
        self.assertEqual(chosen('SiliconLabs'), ['EFR32MG24'])
        self.assertEqual(chosen('core:m3'), ['STM32F103C8'])
        self.assertEqual(chosen('', 'Silicon Labs'), ['EFR32MG24'])
        self.assertEqual(len(chosen('ALL')), 4)

    def test_errors(self):
        for text in ('', 'NOTHING', 'colour:red', '/(/', 'updated:soon', 'failed:last'):
            with self.assertRaises(plan.Selection, msg=text):
                chosen(text, recent=lambda h: set(), failed=lambda r: set())

    def test_failed_keeps_the_compiler(self):
        devices, allowed, _ = plan.select('failed:7', DEVICES, {}, failed=lambda run: {('STM32F407ZG', 'clang-llvm')})
        builds, _ = plan.build_list(devices, allowed, None, {'arm_gcc_clang_stm32f4x': {'release_tag': 'v1'}}, 0)
        self.assertEqual([(b['uid'], b['compiler']) for b in builds], [('STM32F407ZG', 'clang-llvm')])


class Jobs(unittest.TestCase):
    def test_everything_fits_the_limits(self):
        builds = [{'uid': f'M{i}', 'compiler': c, 'package': f'p{i // 50}'} for c, n in
                  (('gcc_arm_none_eabi', 90000), ('clang-llvm', 90000), ('mikrocdspic', 5)) for i in range(n)]
        jobs = plan.split_jobs(builds)
        self.assertLessEqual(len(jobs), plan.MAX_JOBS)
        self.assertEqual(sum(len(j['builds']) for j in jobs), len(builds))
        self.assertTrue(all(len({b['compiler'] for b in j['builds']}) == 1 for j in jobs))

    def test_missing_package_is_a_failure(self):
        builds, impossible = plan.build_list(DEVICES[:1], lambda u, c: True, None, {}, 0)
        self.assertEqual((builds, len(impossible)), ([], 2))


class Output(unittest.TestCase):
    def test_result(self):
        passed = json.dumps({'status': 'pass'})
        failed = json.dumps({'status': 'fail', 'fail_reason': 'x.c:3:1: error: bad'})
        self.assertEqual(build.parse_output('text {broken ' + passed), (True, 'core', ''))
        self.assertEqual(build.parse_output(f'Build SDK success! {failed}')[:2], (False, 'link'))
        self.assertIsNone(build.parse_output('crash')[0])

    def test_first_error(self):
        self.assertEqual(build.first_error('ok\n/a/b/x.c:3:1: error: bad\nninja: build stopped: subcommand failed.'), 'x.c:3:1: error: bad')
        self.assertEqual(build.first_error("cc1: note: unrecognized command-line option '-W'\nb.h:2:1: error: x"), 'b.h:2:1: error: x')
        self.assertIn('syntax error', build.first_error('/b/ld:/a/m.ld:1: syntax error\ncollect2: error: ld returned 1 exit status\nClickBuilder failed'))
        self.assertIn('LSE', build.first_error('CMake Error at /x/CMakeLists.txt:12 (message):\n\n  LSE missing\n\nConfiguring incomplete'))


class Boards(unittest.TestCase):
    def setUp(self):
        device = lambda uid, card=False, sdk=True, chip=None: {'uid': uid, 'vendor': 'V', 'sdk': sdk, 'card': card, 'chip': chip or uid,
                                                                'packages': {'gcc_arm_none_eabi': 'p'}, 'compilers': ['clang-llvm', 'gcc_arm_none_eabi']}
        self.devices = {d['uid']: d for d in (device('STM32F4'), device('NEW1', sdk=False), device('CARD_STM32F4', True, chip='STM32F4'))}
        board = lambda uid, main, mcus: {'uid': uid, 'name': uid, 'vendor': 'V', 'main': main, 'mcus': mcus, 'config': uid}
        self.boards = [board('A', 'CARD_STM32F4', ['CARD_STM32F4', 'STM32F4']), board('B', 'NEW1', ['NEW1']), board('C', None, [])]

    def plan(self, text='', kind='Boards and MCU cards', every=False):
        items = boards_plan.candidates(self.boards, self.devices, kind, every)
        chosen, allowed, _ = boards_plan.select(text, items)
        return boards_plan.build_list(chosen, allowed, self.devices, boards_plan.ONE_COMPILER, {'p': {'release_tag': 'v'}})

    def test_every_board_and_card_once(self):
        builds, impossible = self.plan()
        self.assertEqual([(b['uid'], b['board'], b['chip'], b['bare'], b['compiler']) for b in builds],
                         [('A', 'A', 'STM32F4', False, 'gcc_arm_none_eabi'), ('B', 'B', 'NEW1', True, 'gcc_arm_none_eabi'),
                          ('CARD_STM32F4', 'A', 'STM32F4', False, 'gcc_arm_none_eabi')])
        self.assertEqual([i['uid'] for i in impossible], ['C'])
        self.assertIn('A / STM32F4', [b['uid'] for b in self.plan(every=True)[0]])
        self.assertEqual([b['uid'] for b in self.plan('mcu:STM32F4', 'MCU cards')[0]], ['CARD_STM32F4'])

    def test_pins(self):
        self.assertEqual(board_check.pins('#define A1 GPIO_PA1\n #define X 5\n#define NC HAL_PIN_NC // x'), {'A1': 'GPIO_PA1', 'NC': 'HAL_PIN_NC'})
        log = "main.c:9:2: error: 'GPIO_PG4' undeclared (first use); did you mean 'GPIO_PA4'?"
        self.assertEqual(board_check.missing_pins(log), ['GPIO_PG4'])
        self.assertEqual(board_check.missing_pins('fatal error: x.h: No such file'), [])

    def test_jobs_keep_every_build(self):
        builds = [{'uid': str(i), 'compiler': 'c', 'package': 'p', 'bare': i % 2 == 0} for i in range(777)]
        self.assertEqual(sorted(b['uid'] for j in boards_plan.split_jobs(builds) for b in j['builds']), sorted(b['uid'] for b in builds))


class Report(unittest.TestCase):
    def plan(self, count=400):
        builds = [{'uid': f'MCU{i}', 'vendor': f'V{i % 23}', 'compiler': 'clang-llvm', 'package': 'p'} for i in range(count)]
        return {'options': {'mcus': 'A|B `x`', 'vendor': '', 'compiler': 'Clang', 'coverage': 'Every MCU', 'necto': 'live',
                            'database': 'live', 'database_branch': ''}, 'compilers': {}, 'impossible': [], 'unmatched': [], 'error': '',
                'jobs': [{'id': 1, 'compiler': 'clang-llvm', 'part': 1, 'parts': 2, 'builds': builds[:count // 2]},
                         {'id': 2, 'compiler': 'clang-llvm', 'part': 2, 'parts': 2, 'builds': builds[count // 2:]}]}

    def test_lost_job_and_length(self):
        planned = self.plan()
        with tempfile.TemporaryDirectory() as folder:
            results = [{**b, 'status': 'fail', 'stage': 'core', 'error': f'{"long " * 40} cause {i}'} for i, b in enumerate(planned['jobs'][0]['builds'])]
            (Path(folder) / 'results.json').write_text(json.dumps({'job': 1, 'versions': {}, 'error': '', 'results': results}))
            found, problems, versions = report.collect(planned, folder)
        self.assertEqual(sum(r['status'] == 'skipped' for r in found), 200)
        self.assertEqual(len(problems), 1)
        message = report.build_message(planned, found, problems, versions, 'https://x/runs/5', '1 min')
        self.assertLessEqual(len(message), report.MAX_MESSAGE)
        self.assertIn('failed:5', message)

    def test_same_error_is_one_cause(self):
        results = [{'uid': u, 'compiler': 'c', 'status': 'fail', 'stage': 'core', 'error': f'{u.lower()}.c:{n}: error: x'} for u, n in (('AB1', 4), ('CD2', 9))]
        self.assertEqual(len(report.group_failures(results)), 1)


if __name__ == '__main__':
    unittest.main()
