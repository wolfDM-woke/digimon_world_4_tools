#!/usr/bin/env python3
r"""triage.py - one row per unmatched function: what differs, what was tried, what to do next.

For decomp projects built with decomp-toolkit (dtk) + objdiff, PowerPC (GameCube / Wii) objects.
Only Python 3.8+ is required. Every other input is optional: when one is missing the tool prints
`tool missing: <what>` once and skips the stages that need it, it never waits or stops on it.

  python3 triage.py --project PATH/TO/DTK_PROJECT [options] [FN ...]
  python3 triage.py card FN    [same options]         one function's row + the first differing lines
  python3 triage.py list [--next P] [--top N] [--out DIR] [--fns-out FILE]   filter the last run (no rebuild)
  python3 triage.py plan [--config plan.json] [--steps a,b] [--top N] [--out DIR]   fn lists + a chain script
  python3 triage.py hits [--out DIR]                  saved runs' suggestions vs what the history log says came after

Inputs (all paths relative to --project unless absolute):
  report     build/<VERSION>/report.json (objdiff-cli report generate; dtk's `ninja` writes it). Required: without it
             there is nothing to triage (`tool missing: objdiff report`, exit 2). --version picks the build folder
             (default: the only one, or the first with a report.json); --report FILE overrides.
  objdiff    objdiff.json (units' target_path / base_path). Missing -> no per-function diff (class / nd / twins).
  objdump    PowerPC binutils objdump: --objdump PATH, else build/binutils/powerpc-eabi-objdump (dtk downloads it),
             else `powerpc-eabi-objdump` on PATH. Missing -> no per-function diff, no twins.
  --drafts DIR   (repeatable) folders of finished drafts named <function>.c: those functions are PENDING (next = land).
  --log CSV      (repeatable) run history, columns function, tool, when (YYYY-MM-DD HH:MM), result (+ anything else).
                 Rows are what a tool did to a function last; result words exact / match / better / gain count as a
                 gain. With a log, a step whose tool already ran on a function without a gain is skipped (unless the
                 tool changed since, see plan.json `files` / `rules_date`).
  --permuter DIR (repeatable) decomp-permuter folders DIR/<function>/ (base.c, target.o, compile.sh): a function that
                 is not in our object (MISSING / NOOBJ) is diffed against its base.c, compiled with the folder's own
                 compile.sh (timeout 120 s each, -j workers). Missing compile.sh / target.o -> that function stays as is.
  --config plan.json   what each next step runs, for `plan` and for tool dates (see PLAN CONFIG below).

Per function (status first, no diff needed):
  PENDING  a draft waits in a --drafts folder       -> land
  NOOBJ    no compiled object for its unit (no source yet, or not built) -> write the unit / build
  MISSING  the unit builds but has no such symbol   -> write the function
  WORK     diffed: target vs our object, instruction by instruction:
    class  EXACT RELOC BRANCH STACK REGS ARGREG CRBIT IMM SYMBOL ARGCOUNT INTRINSIC LOAD OTHER
    nd     differing instructions; tags (OTHER): missing-call, extra-branch, mnemonic, regs, stack, operand, symbol ...
    twin   a matched function with the same instructions: L0 = only symbol names differ, L1 = + numbers
           (next = copy-twin: copy the twin's source and rename)
    next   the first fitting step (see NEXT STEPS), skipping tools the log says already ran without a gain
Every function: size bucket, unit_left (unmatched functions left in its unit: 1 = matching it completes the unit),
prio = value x chance / cost (value = 1 + size/1KB (max 4) + 1.5 for a unit's last gap; chance = rough odds the step
ends in a match; cost = minutes, machine minutes count x0.1).

NEXT STEPS (names are plain words so a plan.json can map them to your tools):
  land, copy-twin, fix-symbol (RELOC/SYMBOL), fix-prototype (ARGREG/ARGCOUNT/CRBIT), fix-constant (IMM),
  fix-types (LOAD, mnemonic-only tags), fix-stack (STACK), permuter-regs (REGS / regs-only tags), fix-branch (BRANCH),
  hand:calls (a call missing / extra), hand:flow (branches only), hand:intrinsic, hand (small), permuter (structural),
  write-function (MISSING), build-unit (NOOBJ)

Outputs (--out, default PROJECT/build/triage/): triage.tsv, summary.md, todo.tsv (highest prio first),
history/triage_<stamp>.tsv.gz (for `hits`), plan/ (from `plan`), hits.md.

PLAN CONFIG (plan.json, optional): {"steps": {"<next step>": {"cmd": "...", "workers": 8, "secs_per_fn": 20,
  "tool": "<name in the history log>", "files": ["tools/x.py"], "rules_date": "YYYY-MM-DD HH:MM"}},
  "before": ["command run once before the chain"], "after": ["command run once after it"]}
  cmd placeholders: {fns} = path of a file with one function per line, {fnargs} = the names inline, {out} = an output
  folder per step. A step whose program is missing is listed, not chained (`tool missing: <program>`).
  files / rules_date: the tool's date (rules_date wins, else the newest git commit of `files`); a no-gain run older than
  that date (by more than 6 h) no longer blocks the step: the tool changed, it is worth another go.

--debug: one line per function (stderr) + stage timings. -j N: parallel objdump workers (default 4).
License: same as the repository.
"""
import collections, concurrent.futures as cf, csv, difflib, glob, gzip, json, os, re, shlex, shutil, subprocess, sys, time

DEBUG = 0
SIZE_EDGES = [(64, 'bitty'), (128, 'mini'), (256, 'smol'), (512, 'mid'), (1024, 'mid+'), (2048, 'large'), (4096, 'LARGER'),
              (1 << 60, 'OH LARD HE COMING!')]
MACHINE_WEIGHT, REDO_GRACE_H, SUBPROC_TIMEOUT = 0.1, 6, 120
_missing = set()


def missing(what, why=''):
    """print `tool missing: X` once per run; the caller skips the stage"""
    if what not in _missing:
        _missing.add(what); print('tool missing: %s%s' % (what, (' (' + why + ')') if why else ''), flush=True)


def dbg(msg):
    if DEBUG: print('[triage] ' + msg, file=sys.stderr, flush=True)


def bucket(size):
    return next(n for e, n in SIZE_EDGES if size < e)


# ---------------- inputs ----------------
class Project:
    def __init__(self, o):
        self.root = os.path.abspath(o.get('project') or '.')
        self.path = lambda p: p if os.path.isabs(p) else os.path.join(self.root, p)
        self.report = self._report(o.get('report'), o.get('version'))
        self.units = self._units()
        self.objdump = self._objdump(o.get('objdump'))

    def _report(self, rep, ver):
        if rep: return self.path(rep) if os.path.exists(self.path(rep)) else None
        cands = sorted(glob.glob(os.path.join(self.root, 'build', ver or '*', 'report.json')))
        return cands[0] if cands else None

    def _units(self):
        p = self.path('objdiff.json')
        if not os.path.exists(p):
            missing('objdiff.json', 'no per-function diff, no twins'); return {}
        try:
            return {u['name']: u for u in json.load(open(p)).get('units', [])}
        except Exception as e:
            missing('objdiff.json (unreadable: %s)' % e); return {}

    def _objdump(self, given):
        for c in ([given] if given else []) + [self.path('build/binutils/powerpc-eabi-objdump'),
                                                 self.path('build/binutils/powerpc-eabi-objdump.exe'),
                                                 shutil.which('powerpc-eabi-objdump') or '']:
            if c and os.path.exists(self.path(c)): return self.path(c)
        missing('powerpc-eabi-objdump', 'no per-function diff, no twins; dtk puts one in build/binutils/')
        return None


def load_report(path):
    """{fn: dict(unit, size, pct, addr)} for every function in the report; + {unit: [fn, ...]}"""
    r = json.load(open(path))
    fns, by_unit = {}, collections.defaultdict(list)
    for u in r.get('units', []):
        for f in u.get('functions', []) or []:
            md = f.get('metadata') or {}
            fns[f['name']] = dict(unit=u['name'], size=int(f.get('size') or 0), pct=float(f.get('fuzzy_match_percent') or 0),
                                  addr=md.get('virtual_address', ''))
            by_unit[u['name']].append(f['name'])
    return fns, by_unit


def load_log(paths):
    """{fn: [rows newest first]} from fn_log-style CSVs (function, tool, when, result)"""
    by = collections.defaultdict(dict)
    for p in paths:
        if not os.path.exists(p): missing('history log %s' % p); continue
        try:
            for r in csv.DictReader(open(p, newline='', errors='replace')):
                fn, tool = r.get('function'), r.get('tool')
                if not fn or not tool: continue
                old = by[fn].get(tool)
                if not old or (r.get('when') or '') >= (old.get('when') or ''): by[fn][tool] = r
        except Exception as e:
            missing('history log %s (unreadable: %s)' % (p, e))
    return {fn: sorted(d.values(), key=lambda r: r.get('when') or '', reverse=True) for fn, d in by.items()}


GAIN = ('exact', 'match', 'better', 'gain')


def tool_date(cfg, tool, root, _c={}):
    """newest change of a tool: its rules_date, else the newest git commit of its files ('' when unknown)"""
    if tool in _c: return _c[tool]
    st = next((s for s in (cfg.get('steps') or {}).values() if (s.get('tool') or '') == tool), {})
    d = st.get('rules_date') or ''
    if not d and st.get('files'):
        if not shutil.which('git'): missing('git', 'tool dates from files')
        else:
            for f in st['files']:
                try:
                    x = subprocess.run(['git', 'log', '-1', '--format=%cd', '--date=format-local:%Y-%m-%d %H:%M', '--', f], cwd=root,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=30).stdout.strip()
                    d = max(d, x)
                except Exception as e:
                    dbg('git date %s: %s' % (f, e))
    _c[tool] = d
    return d


def ran_no_gain(h, tool, cfg, root):
    r = next((x for x in h if x.get('tool') == tool), None)
    if not r: return False
    if any(k in (r.get('result') or '').lower() for k in GAIN): return False
    d, w = tool_date(cfg, tool, root), r.get('when') or ''
    if d and w:
        try:
            late = time.mktime(time.strptime(d[:16], '%Y-%m-%d %H:%M')) - time.mktime(time.strptime(w[:16], '%Y-%m-%d %H:%M'))
            if late > REDO_GRACE_H * 3600: return False          # the tool changed since: try again
        except ValueError:
            pass
    return True


# ---------------- disassembly ----------------
HDR = re.compile(r'^[0-9a-f]+ <(.+)>:$')
INS = re.compile(r'^\s*([0-9a-f]+):\t(?:[0-9a-f]{2} ){4}\t(\S+)\s*(.*)$')
RELOC = re.compile(r'^\s*[0-9a-f]+: (R_PPC_\w+)\s+(.*)$')


def disasm_obj(arg):
    """objdump -dr one object -> {symbol: [[mnemonic, operands, reloc], ...]} ({} on any failure)"""
    objdump, obj = arg
    if not obj or not os.path.exists(obj): return obj, None
    try:
        r = subprocess.run([objdump, '-dr', '-EB', '-mpowerpc', '-M', 'broadway', obj], stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, text=True, timeout=SUBPROC_TIMEOUT, errors='replace')
    except subprocess.TimeoutExpired:
        dbg('objdump timed out: %s' % obj); return obj, {}
    except Exception as e:
        dbg('objdump %s: %s' % (obj, e)); return obj, {}
    out, cur = {}, None
    for l in r.stdout.split('\n'):
        m = HDR.match(l)
        if m: cur = out.setdefault(m.group(1), []); continue
        if cur is None: continue
        m = INS.match(l)
        if m: cur.append([m.group(2), re.sub(r'\s+<[^>]*>', '', m.group(3)).strip(), '']); continue
        m = RELOC.match(l)
        if m and cur: cur[-1][2] = m.group(2).strip()
    return obj, out


REG = re.compile(r'\b(?:r|f|cr)\d+\b')
ARGS = {'r%d' % i for i in range(3, 11)} | {'f%d' % i for i in range(1, 9)}
INTR = re.compile(r'^(mfmsr|mtmsr|mfspr|mtspr|sync|isync|mftb|dcb\w+|icbi|eieio|mfsr|mtsr|tw|twi|sc|rfi|ps_\w+|psq_\w+)$')
LOADS = re.compile(r'^l(wz|bz|hz|ha|fs|fd|wzx|bzx|hzx|fsx|fdx|wzu|mw)$')


def norm(i, regs=True, stack=True, branch=True, rel=True, imm=True, cr=True):
    mn, op, r = i
    if not cr and mn in ('crset', 'crclr', 'creqv', 'crxor'): mn, op = 'CR', ''
    if not imm and not mn.startswith('b'): op = re.sub(r'(?<![\w])-?(0x[0-9a-f]+|\d+)(?![\w])', 'N', op)
    if not branch and mn.startswith('b') and mn != 'bl': mn, op = 'B', ''
    if mn.startswith('b') and not r: op = re.sub(r'\b[0-9a-f]+$', 'L', op)
    if not stack: op = re.sub(r'-?\d+\(r1\)', 'S(r1)', op) if '(r1)' in op else (re.sub(r',-?\d+$', ',S', op) if mn == 'stwu' else op)
    if not regs: op = REG.sub('R', op)
    return '%s %s %s' % (mn, op, r if rel else ('REL' if r else ''))


def first_write(ins):
    w = {}
    for k, (mn, op, _) in enumerate(ins):
        if mn.startswith(('st', 'cmp', 'b', 'mt')) and mn not in ('mtlr', 'mtctr'): continue
        d = op.split(',')[0].strip() if op else ''
        if re.match(r'^(r|f)\d+$', d): w.setdefault(d, k)
    return w


def tags(a, b, sm):
    t = set()
    kind = lambda m: 'load' if LOADS.match(m) else 'store' if m.startswith('st') else 'call' if m == 'bl' else \
        'branch' if m.startswith('b') else 'move' if m in ('mr', 'li', 'lis', 'fmr', 'addi') else 'alu'
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == 'equal': continue
        for x, y in zip(a[i1:i2], b[j1:j2]):
            if x[0] != y[0]: t.add('mnemonic')
            else:
                if REG.sub('R', x[1]) == REG.sub('R', y[1]) and x[1] != y[1]: t.add('regs')
                elif x[1] != y[1]: t.add('stack' if '(r1)' in x[1] or x[0] == 'stwu' else 'operand')
                if x[2] != y[2]: t.add('symbol')
        for x in a[i1 + (j2 - j1):i2]: t.add('missing-' + kind(x[0]))
        for y in b[j1 + (i2 - i1):j2]: t.add('extra-' + kind(y[0]))
    return sorted(t)


def classify(a, b):
    """(class, nd, first differing line pair, tags) of target a vs ours b"""
    if a == b: return 'EXACT', 0, '', []
    sm = difflib.SequenceMatcher(None, [norm(x) for x in a], [norm(x) for x in b], autojunk=False)
    nd = sum(max(i2 - i1, j2 - j1) for t, i1, i2, j1, j2 in sm.get_opcodes() if t != 'equal')
    first = next(('%s | %s' % (' '.join(a[i1]).strip() if i1 < len(a) else '-', ' '.join(b[j1]).strip() if j1 < len(b) else '-')
                  for t, i1, i2, j1, j2 in sm.get_opcodes() if t != 'equal'), '')
    same = lambda **k: [norm(x, **k) for x in a] == [norm(x, **k) for x in b]
    if same(rel=False): return 'RELOC', nd, first, []
    if same(branch=False): return 'BRANCH', nd, first, []
    if same(stack=False): return 'STACK', nd, first, []
    if same(regs=False) or same(regs=False, stack=False):
        fw = first_write(a)
        for k, (x, y) in enumerate(zip(a, b)):
            if x != y and any(fw.get(r, 1 << 30) >= k for r in set(REG.findall(x[1])) & ARGS): return 'ARGREG', nd, first, []
        return 'REGS', nd, first, []
    if same(cr=False): return 'CRBIT', nd, first, []
    if same(imm=False) or same(imm=False, regs=False): return 'IMM', nd, first, []
    if same(imm=False, regs=False, rel=False): return 'SYMBOL', nd, first, []
    ops = [o for o in sm.get_opcodes() if o[0] != 'equal']
    if len(ops) == 1 and ops[0][0] in ('insert', 'delete') and max(ops[0][2] - ops[0][1], ops[0][4] - ops[0][3]) == 1:
        t, i1, i2, j1, j2 = ops[0]
        x = a[i1] if t == 'delete' else b[j1]; nxt = a[i2:] if t == 'delete' else b[j2:]
        if x[0] in ('li', 'mr', 'addi', 'lis', 'fmr', 'lfs') and any(y[0] == 'bl' for y in nxt[:6]): return 'ARGCOUNT', nd, first, []
    ma, mb = collections.Counter(x[0] for x in a), collections.Counter(x[0] for x in b)
    if any(INTR.match(m) and ma[m] > mb[m] for m in ma): return 'INTRINSIC', nd, first, []
    da, db = ma - mb, mb - ma
    if (da or db) and all(LOADS.match(m) for m in list(da) + list(db)):
        sa = [norm(x, regs=False) for x in a if not LOADS.match(x[0])]
        sb = [norm(x, regs=False) for x in b if not LOADS.match(x[0])]
        if sa == sb or difflib.SequenceMatcher(None, sa, sb, autojunk=False).ratio() > 0.95: return 'LOAD', nd, first, []
    return 'OTHER', nd, first, tags(a, b, sm)


def shape(ins, level):
    """twin key: L0 = symbols / branch targets masked, L1 = + every number"""
    return '\n'.join(norm(i, rel=False, imm=(level == 0)) for i in ins)


# ---------------- next step ----------------
def next_step(r, h, cfg, root):
    c, nd, tg = r.get('class', ''), r.get('nd'), set(r.get('tags', '').split())
    ok = lambda step: not ran_no_gain(h, ((cfg.get('steps') or {}).get(step) or {}).get('tool') or step, cfg, root)
    if r['status'] == 'PENDING': return 'land', 'a finished draft waits in a --drafts folder'
    if r.get('twin', '').startswith(('L0', 'L1')) and ok('copy-twin'):
        return 'copy-twin', 'matched twin %s: copy its source, rename' % r['twin']
    if r['status'] == 'NOOBJ': return 'build-unit', 'no compiled object for the unit: write its source / build it'
    if r['status'] == 'MISSING': return 'write-function', 'the unit builds but has no such symbol yet'
    if r['status'] != 'WORK': return 'look', r.get('why', '')
    if c == 'EXACT': return 'land', 'instructions identical: check relocations / data, then land'
    if c in ('RELOC', 'SYMBOL') and ok('fix-symbol'): return 'fix-symbol', 'only symbols differ: wrong extern / name'
    if c in ('ARGREG', 'ARGCOUNT', 'CRBIT') and ok('fix-prototype'): return 'fix-prototype', 'argument registers / count / variadic flag: prototype or call casts'
    if c == 'IMM' and ok('fix-constant'): return 'fix-constant', 'a constant or struct field offset differs'
    if c == 'STACK' and ok('fix-stack'): return 'fix-stack', 'stack layout only: local order / sizes'
    if c == 'BRANCH' and ok('fix-branch'): return 'fix-branch', 'branch shape only: if / loop / switch form'
    if c == 'LOAD' and ok('fix-types'): return 'fix-types', 'load kinds differ: a field / variable type'
    if c == 'INTRINSIC': return 'hand:intrinsic', 'the target has an intrinsic / inline asm instruction ours lacks'
    if (c == 'REGS' or (tg and tg <= {'regs'})) and ok('permuter-regs'): return 'permuter-regs', 'register choice only: permuter / declaration order'
    if tg & {'missing-call', 'extra-call'}: return 'hand:calls', 'a call is missing / extra: an inlined helper or a macro'
    if tg and tg <= {'missing-branch', 'extra-branch', 'operand', 'regs', 'mnemonic'} and tg & {'missing-branch', 'extra-branch'}:
        return 'hand:flow', 'control flow differs: if / loop / switch shape'
    if tg and 'mnemonic' in tg and tg <= {'mnemonic', 'regs', 'operand'} and ok('fix-types'):
        return 'fix-types', 'same shape, other instruction kinds: signed / unsigned, width, float vs int'
    if isinstance(nd, int) and nd <= 30: return 'hand', 'small structural difference'
    if ok('permuter'): return 'permuter', 'structural: permuter run (hand fix if it stalls)'
    return 'hand', 'structural; the permuter already ran without a gain'


def chance(r, rates):
    st, nd = r.get('next', ''), r.get('nd')
    nd = nd if isinstance(nd, int) else None
    band = lambda: 0.2 if nd is None else 0.9 if nd <= 5 else 0.6 if nd <= 15 else 0.35 if nd <= 30 else 0.15 if nd <= 100 else 0.05
    if st == 'land': return 0.9
    if st == 'copy-twin': return 0.6 if r.get('twin', '').startswith('L0') else 0.4
    if st in rates and rates[st][0] >= 20: return max(0.01, rates[st][1] / rates[st][0])
    if st.startswith(('hand', 'fix-')): return band()
    if st == 'permuter-regs': return 0.3 * (band() + 0.1)
    if st == 'permuter': return 0.1 * (band() + 0.1)
    if st == 'write-function': return 0.2
    return 0.05


def cost_min(r, cfg):
    st, nd = r.get('next', ''), r.get('nd')
    s = (cfg.get('steps') or {}).get(st) or {}
    if 'secs_per_fn' in s: return MACHINE_WEIGHT * float(s['secs_per_fn']) / 60
    if st in ('land', 'copy-twin'): return 2
    if st.startswith('permuter'): return MACHINE_WEIGHT * 30
    if st in ('write-function', 'build-unit'): return 10 + r['size'] / 64
    return 5 + 1.5 * (nd if isinstance(nd, int) else 30)


# ---------------- run ----------------
COLS = ['fn', 'unit', 'size', 'bucket', 'pct', 'status', 'class', 'nd', 'tags', 'twin', 'unit_left', 'tried', 'next', 'why',
        'prio', 'chance', 'first_diff']


def opts(a, keys, flags=()):
    o, rest = {}, []
    i = 0
    while i < len(a):
        k = a[i]
        if k in keys:
            o.setdefault(k.lstrip('-'), []).append(a[i + 1]); i += 2
        elif k in flags:
            o[k.lstrip('-')] = True; i += 1
        else:
            rest.append(k); i += 1
    one = {k: v[-1] if isinstance(v, list) else v for k, v in o.items()}
    return o, one, rest


KEYS = ('--permuter', '--project', '--version', '--report', '--objdump', '--drafts', '--log', '--config', '--out', '-j', '--min-size',
        '--max-size', '--steps', '--top', '--next', '--fns-out')


def setup(a):
    global DEBUG
    multi, o, rest = opts(a, KEYS, ('--debug',))
    if o.get('debug'): DEBUG = 1
    P = Project(o)
    out = P.path(o.get('out') or os.path.join('build', 'triage'))
    cfg = {}
    if o.get('config'):
        try: cfg = json.load(open(P.path(o['config'])))
        except Exception as e: missing('plan config %s (%s)' % (o['config'], e))
    return P, o, multi, rest, out, cfg


def run(a):
    P, o, multi, want, out, cfg = setup(a)
    if not P.report:
        missing('objdiff report', 'build/<VERSION>/report.json: build the project (dtk ninja) or pass --report'); sys.exit(2)
    T0, times = time.time(), {}
    fns, by_unit = load_report(P.report)
    unm = {f: m for f, m in fns.items() if m['pct'] < 100}
    left = collections.Counter(m['unit'] for m in unm.values())
    mins, maxs = int(o.get('min-size', 0)), int(o.get('max-size', 1 << 60))
    sel = {f: m for f, m in unm.items() if (not want or f in want) and mins <= m['size'] <= maxs}
    drafts = set()
    for d in multi.get('drafts', []):
        if not os.path.isdir(P.path(d)): missing('drafts folder %s' % d); continue
        drafts |= {os.path.basename(f)[:-2] for f in glob.glob(os.path.join(P.path(d), '*.c'))}
    H = load_log([P.path(x) for x in multi.get('log', [])]) if multi.get('log') else {}
    if not multi.get('log'): print('no --log: every step is suggested even if its tool already ran', flush=True)
    print('triage: %d functions in the report, %d unmatched, %d selected' % (len(fns), len(unm), len(sel)), flush=True)
    times['load'] = time.time() - T0
    # disassemble every object we need once (target + ours per unit; all targets for twins)
    t = time.time(); dis = {}
    can_diff = bool(P.units and P.objdump)
    if can_diff:
        objs = set()
        for u in P.units.values():
            for k in ('target_path', 'base_path'):
                if u.get(k) and (k == 'target_path' or u['name'] in {m['unit'] for m in sel.values()}): objs.add(P.path(u[k]))
        jobs = int(o.get('j', 4)); n = 0
        with cf.ThreadPoolExecutor(jobs) as ex:
            for obj, d in ex.map(disasm_obj, [(P.objdump, x) for x in sorted(objs)]):
                dis[obj] = d; n += 1
                if n % 200 == 0: print('objdump %d/%d' % (n, len(objs)), flush=True)
        if dis and not any(dis.values()): missing('objdump output', 'objdump ran but read no functions'); can_diff = False
    times['objdump'] = time.time() - t
    # twins: matched functions' target shapes
    t = time.time(); twins = {0: {}, 1: {}}
    if can_diff:
        for name, u in P.units.items():
            d = dis.get(P.path(u.get('target_path') or ''), None) or {}
            for f in by_unit.get(name, []):
                if fns[f]['pct'] >= 100 and f in d and len(d[f]) >= 4:
                    for lv in (0, 1): twins[lv].setdefault(shape(d[f], lv), f)
    times['twins'] = time.time() - t
    t = time.time(); rows = []
    for k, (fn, m) in enumerate(sorted(sel.items())):
        r = dict(fn=fn, unit=m['unit'], size=m['size'], bucket=bucket(m['size']), pct=round(m['pct'], 2), unit_left=left[m['unit']],
                 status='WORK', **{'class': ''}, nd='', tags='', twin='', first_diff='')
        h = H.get(fn, [])
        r['tried'] = ' '.join('%s:%s' % (x['tool'], (x.get('result') or '?').split()[0][:12] if x.get('result') else '?') for x in h[:5])
        if fn in drafts: r['status'] = 'PENDING'
        elif can_diff:
            u = P.units.get(m['unit']) or {}
            tgt = (dis.get(P.path(u.get('target_path') or '')) or {}).get(fn)
            base_obj = P.path(u['base_path']) if u.get('base_path') else None
            ours = dis.get(base_obj) if base_obj else None
            if not base_obj or ours is None: r['status'] = 'NOOBJ'
            elif fn not in ours: r['status'] = 'MISSING'
            elif tgt is None: r['status'], r['why'] = 'NOTARGET', 'the target object has no such symbol'
            else:
                c, nd, first, tg = classify(tgt, ours[fn])
                r.update(**{'class': c}, nd=nd, tags=' '.join(tg), first_diff=re.sub(r'\s+', ' ', first)[:140])
            if tgt:
                for lv in (0, 1):
                    tw = twins[lv].get(shape(tgt, lv))
                    if tw and tw != fn: r['twin'] = 'L%d %s' % (lv, tw); break
        else:
            r['status'] = 'NODIFF'
        r['next'], r['why'] = next_step(r, h, cfg, P.root) if r['status'] != 'NODIFF' else ('look', 'no diff tools: see `tool missing` above')
        rows.append(r)
        dbg('%-44s %6d B %-8s %-9s nd %-4s next %s' % (fn[:44], m['size'], r['status'], r['class'], r['nd'], r['next']))
        if (k + 1) % 500 == 0: print('%d/%d' % (k + 1, len(sel)), flush=True)
    times['diff'] = time.time() - t
    if multi.get('permuter'):
        t = time.time(); permuter_stage(rows, [P.path(x) for x in multi['permuter']], P.objdump, int(o.get('j', 4)), twins, H, cfg, P.root)
        times['permuter'] = time.time() - t
    rates = hit_rates(H, cfg)
    for r in rows:
        ch = chance(r, rates); val = 1 + min(r['size'], 4096) / 1024 + (1.5 if r['unit_left'] == 1 else 0)
        r['chance'], r['prio'] = round(ch, 3), round(100 * val * ch / (cost_min(r, cfg) + 0.5), 2)
    os.makedirs(out, exist_ok=True)
    rows.sort(key=lambda r: -r['prio'])
    write_tsv(out + '/triage.tsv', rows, COLS)
    write_tsv(out + '/todo.tsv', [dict(r, rank=k) for k, r in enumerate(rows, 1) if r['chance'] > 0],
              ['rank', 'fn', 'next', 'prio', 'chance', 'size', 'nd', 'unit_left', 'twin', 'status', 'unit', 'why'])
    if not want:
        hd = os.path.join(out, 'history'); os.makedirs(hd, exist_ok=True)
        with open(out + '/triage.tsv', 'rb') as f, gzip.open(os.path.join(hd, 'triage_%s.tsv.gz' % time.strftime('%Y%m%d_%H%M')), 'wb') as g:
            shutil.copyfileobj(f, g)
    summary(rows, out, len(unm))
    times['total'] = time.time() - T0
    print('-> %s (triage.tsv, todo.tsv, summary.md)  [%s]' % (out, ', '.join('%s %.0f s' % kv for kv in times.items())))
    if _missing: print('skipped because missing: ' + '; '.join(sorted(_missing)))


def compile_permuter(arg):
    """compile DIR/base.c with DIR/compile.sh -> (fn, target instrs, our instrs, error)"""
    objdump, fn, d = arg
    import tempfile
    o = tempfile.mktemp(suffix='.o')
    try:
        r = subprocess.run(['bash', os.path.join(d, 'compile.sh'), os.path.join(d, 'base.c'), '-o', o], cwd=d, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True, timeout=SUBPROC_TIMEOUT, errors='replace')
        if r.returncode or not os.path.exists(o): return fn, None, None, 'compile failed: ' + r.stdout.strip()[-100:]
        tgt = (disasm_obj((objdump, os.path.join(d, 'target.o')))[1] or {}).get(fn)
        ours = (disasm_obj((objdump, o))[1] or {}).get(fn)
        return fn, tgt, ours, '' if tgt and ours else 'no symbol %s in %s' % (fn, 'target.o' if not tgt else 'the compiled base.c')
    except subprocess.TimeoutExpired:
        return fn, None, None, 'compile timed out'
    except Exception as e:
        return fn, None, None, str(e)[:100]
    finally:
        if os.path.exists(o): os.remove(o)


def permuter_stage(rows, roots, objdump, jobs, twins, H, cfg, root):
    """MISSING / NOOBJ rows with a permuter folder: diff its base.c (status WORK, source permuter)"""
    if not objdump: missing('powerpc-eabi-objdump', 'permuter stage skipped'); return
    if not shutil.which('bash'): missing('bash', 'permuter compile.sh needs it'); return
    todo = []
    for r in rows:
        if r['status'] not in ('MISSING', 'NOOBJ', 'NODIFF'): continue
        for base in roots:
            d = os.path.join(base, r['fn'])
            if all(os.path.exists(os.path.join(d, x)) for x in ('compile.sh', 'base.c', 'target.o')): todo.append((objdump, r['fn'], d)); break
    if not todo: print('permuter: no folder with compile.sh + base.c + target.o for the unmatched functions', flush=True); return
    by = {r['fn']: r for r in rows}; n = bad = 0
    print('permuter: compiling %d base.c (-j %d)' % (len(todo), jobs), flush=True)
    with cf.ThreadPoolExecutor(jobs) as ex:
        for fn, tgt, ours, err in ex.map(compile_permuter, todo):
            r = by[fn]; n += 1
            if err:
                bad += 1; r['why'] = 'permuter: ' + err; dbg('%s: %s' % (fn, err))
            else:
                c, nd, first, tg = classify(tgt, ours)
                r.update(status='WORK', **{'class': c}, nd=nd, tags=' '.join(tg), first_diff=re.sub(r'\s+', ' ', first)[:140])
                r['next'], r['why'] = next_step(r, H.get(fn, []), cfg, root)
                r['why'] += ' (diffed from the permuter base.c)'
            if n % 200 == 0: print('permuter %d/%d' % (n, len(todo)), flush=True)
    print('permuter: %d diffed, %d failed' % (n - bad, bad), flush=True)


def hit_rates(H, cfg):
    """{next step: (runs, exact)} from the log, for steps plan.json maps to a tool (and land / permuter by name)"""
    t2s = {(s.get('tool') or k): k for k, s in (cfg.get('steps') or {}).items()}
    out = collections.defaultdict(lambda: [0, 0])
    for h in H.values():
        for r in h:
            st = t2s.get(r.get('tool'))
            if not st: continue
            out[st][0] += 1; out[st][1] += any(k in (r.get('result') or '').lower() for k in ('exact', 'match'))
    return {k: tuple(v) for k, v in out.items()}


def write_tsv(p, rows, cols):
    with open(p, 'w', newline='') as f:
        w = csv.DictWriter(f, cols, delimiter='\t', extrasaction='ignore', lineterminator='\n'); w.writeheader()
        for r in rows: w.writerow(r)


def summary(rows, out, n_unm):
    L = ['# Triage (%s)' % time.strftime('%Y-%m-%d %I:%M %p'), '', '%d unmatched functions, %d in this run.' % (n_unm, len(rows)), '']
    sts = sorted({r['status'] for r in rows})
    bk = collections.defaultdict(collections.Counter); kb = collections.Counter()
    for r in rows: bk[r['bucket']][r['status']] += 1; kb[r['bucket']] += r['size']
    L += ['## Size buckets', '', '| bucket | fns | KB | ' + ' | '.join(sts) + ' |', '|---|---|---|' + '---|' * len(sts)]
    for _, b in SIZE_EDGES:
        if bk[b]: L.append('| %s | %d | %.0f | %s |' % (b, sum(bk[b].values()), kb[b] / 1024, ' | '.join(str(bk[b][s] or '') for s in sts)))
    by = collections.defaultdict(list)
    for r in rows: by[r['next']].append(r)
    L += ['', '## Next step', '', '| next | fns | KB | smallest |', '|---|---|---|---|']
    for k, v in sorted(by.items(), key=lambda kv: -len(kv[1])):
        L.append('| %s | %d | %.0f | %s |' % (k, len(v), sum(r['size'] for r in v) / 1024, ', '.join(r['fn'] for r in sorted(v, key=lambda r: r['size'])[:3])))
    for col, title in (('class', 'Difference class'), ('tags', 'Difference tags (OTHER)')):
        c = collections.Counter(x for r in rows for x in str(r.get(col) or '').split())
        if c: L += ['', '## ' + title, ''] + ['- %s: %d' % kv for kv in c.most_common()]
    tw = collections.Counter(r['twin'][:2] for r in rows if r.get('twin'))
    if tw: L += ['', 'Twins (a matched function with the same instructions): ' + ', '.join('%s %d' % kv for kv in sorted(tw.items()))]
    one = sum(1 for r in rows if r['unit_left'] == 1)
    if one: L += ['', 'Last gap of their unit: %d functions (matching one completes its unit)' % one]
    L += ['', '## To do first (todo.tsv)', '', '| # | fn | next | prio | chance | size | nd |', '|---|---|---|---|---|---|---|']
    L += ['| %d | %s | %s | %s | %s | %d | %s |' % (k, r['fn'], r['next'], r['prio'], r['chance'], r['size'], r['nd'])
          for k, r in enumerate([r for r in rows if r['chance'] > 0][:25], 1)]
    if _missing: L += ['', 'Skipped (tool missing): ' + '; '.join(sorted(_missing))]
    open(out + '/summary.md', 'w').write('\n'.join(L) + '\n')


def load_rows(out):
    p = os.path.join(out, 'triage.tsv')
    if not os.path.exists(p): sys.exit('no %s: run triage first' % p)
    rows = list(csv.DictReader(open(p), delimiter='\t'))
    for r in rows:
        r['size'] = int(r['size'] or 0); r['prio'] = float(r['prio'] or 0); r['chance'] = float(r['chance'] or 0)
    return rows


def card(a):
    P, o, multi, rest, out, cfg = setup(a)
    if not rest: sys.exit('card FN')
    fn = rest[0]
    run(a)          # one function: cheap
    r = next((x for x in load_rows(out) if x['fn'] == fn), None)
    if not r: print('%s: matched or not in the report' % fn); return
    for k in COLS: print('%-10s %s' % (k, r.get(k, '')))


def list_cmd(a):
    P, o, multi, rest, out, cfg = setup(a)
    rows = [r for r in load_rows(out) if not o.get('next') or r['next'].startswith(o['next'])]
    rows = rows[:int(o['top'])] if o.get('top') else rows
    if o.get('fns-out'):
        open(o['fns-out'], 'w').write(''.join(r['fn'] + '\n' for r in rows)); print('%d -> %s' % (len(rows), o['fns-out'])); return
    for r in rows: print('%-44s %6d %-8s %-9s %4s %-14s %7s %s' % (r['fn'][:44], r['size'], r['status'], r['class'], r['nd'], r['next'], r['prio'], r['why'][:60]))
    print('%d functions' % len(rows))


def plan(a):
    """fn lists per next step (by prio) + plan/chain.sh for the steps plan.json maps to a command"""
    P, o, multi, rest, out, cfg = setup(a)
    rows = load_rows(out); pd = os.path.join(out, 'plan'); os.makedirs(pd, exist_ok=True)
    steps = cfg.get('steps') or {}
    if not steps: missing('plan config (--config plan.json)', 'only the fn lists, no chain script')
    want = set(filter(None, (o.get('steps') or '').split(',')))
    by = collections.defaultdict(list)
    for r in rows:
        if r['chance'] > 0 and (not want or r['next'] in want): by[r['next']].append(r)
    sh = ['#!/bin/bash', '# made by triage.py plan (%s)' % time.strftime('%Y-%m-%d %I:%M %p'), 'set -u',
          'cd %s || exit 1' % shlex.quote(P.root)] + list(cfg.get('before') or [])
    if cfg.get('after'): sh.append("trap %s EXIT" % shlex.quote('; '.join(cfg['after'])))
    md = ['# Plan (%s)' % time.strftime('%Y-%m-%d %I:%M %p'), '', '| step | fns | est. time | expected matches | chained | list |', '|---|---|---|---|---|---|']
    tot, k = 0, 0
    for st, v in sorted(by.items(), key=lambda kv: -sum(r['prio'] for r in kv[1])):
        if o.get('top'): v = v[:int(o['top'])]
        f = os.path.join(pd, re.sub(r'\W+', '_', st).strip('_') + '_fns.txt')
        open(f, 'w').write(''.join(r['fn'] + '\n' for r in v))
        s = steps.get(st) or {}
        chained = ''
        if s.get('cmd'):
            prog = shlex.split(s['cmd'])[0]
            scripts = [x.strip('"\'') for x in re.findall(r'[\w./\\-]+\.(?:py|sh)\b', s['cmd'])]
            gone = [x for x in scripts if not os.path.exists(P.path(x))]
            if not shutil.which(prog) and not os.path.exists(P.path(prog)): missing(prog, 'step %s not chained' % st)
            elif gone: missing(gone[0], 'step %s not chained' % st)
            else:
                secs = float(s.get('secs_per_fn', 30)) * len(v) / max(1, int(s.get('workers', 1)))
                tot += secs; k += 1; chained = 'yes'
                od = os.path.join(pd, 'out_' + re.sub(r'\W+', '_', st).strip('_'))
                sh += ['', 'echo "=== $(date \'+%%I:%%M %%p\') step %d: %s (%d fns, est %s)"' % (k, st, len(v), dur(secs)),
                       s['cmd'].format(fns=shlex.quote(f), fnargs='$(cat %s)' % shlex.quote(f), out=shlex.quote(od))]
                md.append('| %s | %d | %s | %.1f | yes | %s |' % (st, len(v), dur(secs), sum(r['chance'] for r in v), f)); continue
        md.append('| %s | %d | - | %.1f | %s | %s |' % (st, len(v), sum(r['chance'] for r in v), chained or 'no', f))
    sh += ['', 'echo "CHAIN DONE $(date \'+%I:%M %p\')"', '']
    p = os.path.join(pd, 'chain.sh'); open(p, 'w').write('\n'.join(sh)); os.chmod(p, 0o755)
    md += ['', 'Chained steps: %d, estimated %s. Run: bash %s' % (k, dur(tot), shlex.quote(p))]
    open(os.path.join(pd, 'plan.md'), 'w').write('\n'.join(md) + '\n'); print('\n'.join(md))


def hits(a):
    """each saved run's suggestion per function vs the history log rows after it (or matched since)"""
    P, o, multi, rest, out, cfg = setup(a)
    if not multi.get('log'): missing('history log (--log)', 'hits needs it'); return
    H = load_log([P.path(x) for x in multi['log']])
    unm = None
    if P.report: unm = {f for f, m in load_report(P.report)[0].items() if m['pct'] < 100}
    else: missing('objdiff report', 'matched-since not counted')
    t2s = {(s.get('tool') or k): k for k, s in (cfg.get('steps') or {}).items()}
    stat, seen = collections.defaultdict(collections.Counter), set()
    runs = sorted(glob.glob(os.path.join(out, 'history', 'triage_*.tsv.gz')))
    if not runs: print('no saved runs in %s/history' % out); return
    for p in runs:
        m = re.search(r'(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})', p); when = '%s-%s-%s %s:%s' % m.groups()
        for r in csv.DictReader(gzip.open(p, 'rt'), delimiter='\t'):
            st, fn = r['next'], r['fn']
            c = stat[st]
            if (fn, st) not in seen: seen.add((fn, st)); c['suggested'] += 1
            else: continue
            if unm is not None and fn not in unm: c['matched'] += 1; continue
            later = [x for x in H.get(fn, []) if (x.get('when') or '') > when and t2s.get(x.get('tool'), x.get('tool')) == st]
            if later:
                res = (later[-1].get('result') or '').lower(); c['followed'] += 1
                c['exact' if any(k in res for k in ('exact', 'match')) else 'better' if 'better' in res else 'no gain'] += 1
    L = ['# Hit rates (%d saved runs)' % len(runs), '', '| next | suggested | matched since | tool ran | exact | better | no gain |', '|---|---|---|---|---|---|---|']
    for st, c in sorted(stat.items(), key=lambda kv: -kv[1]['suggested']):
        L.append('| %s | %d | %d | %d | %d | %d | %d |' % (st, c['suggested'], c['matched'], c['followed'], c['exact'], c['better'], c['no gain']))
    open(os.path.join(out, 'hits.md'), 'w').write('\n'.join(L) + '\n'); print('\n'.join(L))


def dur(s):
    s = int(s)
    return '%dh %02dm' % (s // 3600, s % 3600 // 60) if s >= 3600 else '%dm %02ds' % (s // 60, s % 60)


if __name__ == '__main__':
    a = sys.argv[1:]
    if not a or a[0] in ('-h', '--help'): print(__doc__); sys.exit(0)
    cmd = {'card': card, 'list': list_cmd, 'plan': plan, 'hits': hits}.get(a[0])
    try:
        cmd(a[1:]) if cmd else run(a)
    except KeyboardInterrupt:
        sys.exit(130)
