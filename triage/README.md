# triage

One row per unmatched function: what differs from the target, what was already tried, and what to do next.
For decomp projects built with [decomp-toolkit](https://github.com/encounter/decomp-toolkit) + objdiff (PowerPC:
GameCube / Wii). One file, Python 3.8+ only, no packages.

Every input except the objdiff report is optional. When one is missing the tool prints `tool missing: <what>` once
and skips only the stages that need it. It never waits on a missing tool (every subprocess has a timeout).

## Run

```
python3 triage.py --project path/to/your/dtk/project
python3 triage.py --project P --permuter path/to/decomp-permuter/nonmatchings --drafts path/to/finished_drafts \
                  --log history.csv --config plan.json -j 8 --debug
```

Output (default `<project>/build/triage/`):
- `triage.tsv`: every unmatched function: size bucket, match %, status, difference class, differing instructions
  (`nd`), difference tags, twin, functions left in its unit, what was tried, next step, why, priority.
- `todo.tsv`: the same rows, highest priority first (priority = value x chance / cost; a unit's last unmatched
  function counts extra).
- `summary.md`: size buckets per status, next-step counts, difference classes and tags, twins, top 25 to do.
- `history/`: a copy of each full run, for `hits`.

## What it needs and what each input adds

| input | where it looks | adds | without it |
|---|---|---|---|
| objdiff report | `build/<VERSION>/report.json` or `--report` | the unmatched list, sizes, match % | stops (exit 2) |
| objdiff.json | project root | target / our object per unit | no diff, no twins |
| binutils objdump | `--objdump`, `build/binutils/`, PATH | per-function instruction diff, twins | no diff, no twins |
| `--permuter DIR` | `DIR/<function>/` with base.c, target.o, compile.sh | diffs functions not in your source yet | those stay MISSING |
| `--drafts DIR` | `DIR/<function>.c` | finished drafts = PENDING (next: land) | - |
| `--log CSV` | columns function, tool, when, result | skips tools that already ran without a gain; hit rates | every step suggested |
| `--config plan.json` | see `plan.example.json` | `plan` writes a chain script; tool dates | `plan` writes lists only |

## Statuses and next steps

- PENDING: a finished draft waits -> `land`
- NOOBJ: the unit has no compiled object -> `build-unit`
- MISSING: the unit builds but lacks the function -> `write-function` (or diffed via `--permuter`)
- WORK: diffed. Class EXACT RELOC BRANCH STACK REGS ARGREG CRBIT IMM SYMBOL ARGCOUNT INTRINSIC LOAD OTHER; next one of
  `copy-twin` (a matched function with the same instructions: L0 only names differ, L1 also numbers), `fix-symbol`,
  `fix-prototype`, `fix-constant`, `fix-stack`, `fix-branch`, `fix-types`, `permuter-regs`, `hand:calls` (a call missing
  or extra), `hand:flow` (branches only), `hand:intrinsic`, `hand`, `permuter`.

## Other commands

```
python3 triage.py card FN --project P        one function's row
python3 triage.py list --next hand --top 20   filter the last run; --fns-out FILE writes the names
python3 triage.py plan --config plan.json     per-step function lists + plan/chain.sh (steps whose program is missing
                                              are listed, not chained) + plan.md with time estimates
python3 triage.py hits --log history.csv      each saved run's suggestions vs what the log says happened after
```

Based on the triage tool of the Digimon World 4 decomp, made generic.
