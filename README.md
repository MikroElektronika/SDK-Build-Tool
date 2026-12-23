# Core package, BSP and MCU card build checks

Two workflows, both run by hand, both with a Mattermost message at the end:

* **Build core packages (bare metal)**: described here.
* **Build BSP and MCU cards (mikroSDK)**: see [below](#boards-and-mcu-cards).

## Core packages

Builds the MCUs of [core_packages](https://github.com/MikroElektronika/core_packages) for a **bare metal** setup with
NECTO Studio's own `recursive_build_tool`, and posts the result to Mattermost.

For every MCU and compiler:

1. the core package is configured, built and installed (`def`, `system`, `interrupts`, delays, …);
2. NECTO's empty project is linked with it, using the startup file and linker script NECTO picks for that MCU.

Of a dual core MCU both cores are built, but not linked: the tool keeps their linker scripts to itself.

mikroSDK itself is not built. The packages come from the core_packages **releases**, so new packages can be checked
as soon as they are uploaded, before they are indexed.

## Running it

**Actions → Build core packages (bare metal) → Run workflow**, or:

```
gh workflow run coreBuild.yaml -R MikroElektronika/SDK-Build-Tool -f mcus="STM32F4 GD32F103CBT6"
```

| Input | Meaning |
|:--|:--|
| `mcus` | What to build, see below. Empty: everything of the chosen vendor. |
| `vendor` | Limits the selection to one vendor. |
| `compiler` | All compilers, GCC & Clang (ARM, RISC-V, RX and RL78), GCC, Clang, XC, or mikroC. |
| `coverage` | Every selected MCU, or only 3 or 1 per core package for a quick check. |
| `necto`, `database` | live, development or experimental. |
| `database_branch` | Use the database of a general_packages branch, e.g. one of an open pull request. |
| `notify` | Send the Mattermost message. |

`mcus` takes any number of these, separated by spaces or commas:

| Write | Selects |
|:--|:--|
| `STM32F407ZG` | that MCU |
| `STM32F4` | all MCUs that start with it |
| `STM32F4*ZG`, `/^GD32F(1\|3)/` | a pattern, a regular expression (no spaces in it) |
| `arm_gcc_clang_stm32f4x` | the MCUs of a core package |
| `SiliconLabs` | the MCUs of a vendor (no spaces) |
| `core:M33` | the MCUs with that core |
| `family:…`, `package:…`, `vendor:…` | the same, when a name alone is not clear |
| `updated:12h`, `updated:2d` | the packages uploaded to a release in that time |
| `failed:<run id>` | what did not pass in an earlier run |
| `ALL` | everything |

## Results

* **Mattermost**: numbers by compiler and vendor and the most frequent causes, with a link to the run.
* **Summary** on the page of the run: the same, and every failed build with its error.
* **`core-build-report`** artifact: `results.csv` (every build), `results.json`, and the full log of each failed build.
  GitHub keeps it for 7 days (the maximum set for this repository), so `failed:<run id>` works that long.

The run is red when a build failed or was not done.

## Boards and MCU cards

**Actions → Build BSP and MCU cards (mikroSDK) → Run workflow**. With nothing filled in it builds every board and every
MCU card of the database, each once: a board with its own MCU, a card on a board that takes it, with one compiler.

mikroSDK comes from the chosen branch or tag of [mikrosdk_v2](https://github.com/MikroElektronika/mikrosdk_v2). For every
board NECTO's tool builds the whole mikroSDK, then a project that includes `board.h` (with the MCU card and shield
headers) and uses every pin they define.

* **Failed**: mikroSDK or the project does not build, or a file or database link is missing.
* **Built, with a warning**: a header maps a pin the MCU does not have. Projects that do not use this pin build.
* A board whose MCU has no mikroSDK support is built for bare metal, as NECTO offers it. Its headers are compiled too,
  but its pins cannot be checked: there is no HAL for them.
* Boards of mikroSDK that are not in the database cannot be built by NECTO; the report lists them.

`boards` takes names or parts of names, `*` `?` patterns, `/regular expressions/`, `vendor:Nuvoton`, `mcu:STM32F4`, and
`failed:<run id>`. `coverage: Every MCU` builds a board with every MCU and card it takes, `compiler` also with others.

## Limits

* 256 jobs per run and 6 hours per job: the builds are split into jobs of about 40 minutes, one compiler each. A job
  that comes near the limit stops, and reports the rest as "not built"; `failed:<run id>` continues there.
* 20 jobs at a time for the whole organization: a run uses 15 at most.
* 10 workflow inputs: there are 8 and 9.

## Setup

Secret `MATTERMOST_CORE_PACKAGES_INFO`: the webhook of the channel, as in core_packages. Without it the run works, but
sends no message.

## Code

`core_build/plan.py` and `boards_plan.py` select and split, `core_build/build.py` installs NECTO and builds one job (`board_check.py`: the board
part), and
`core_build/report.py` makes the report. Tests: `python3 -m unittest discover tests`.
