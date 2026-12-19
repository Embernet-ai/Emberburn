"""
Computed-tag expressions run through an AST whitelist, never eval().

Three things are proved here:
  1. every expression the repo ships or documents gives exactly the result the
     old eval() gave (the reference below is that old call, kept only to compare
     against trusted corpus strings),
  2. every escape that an empty-builtins eval() allowed is refused, and
  3. the CVE-2022-25304 mitigation in opcua_server.py is untouched by all this.

Run: python test_expressions.py   (prints N/N, exits non-zero on any failure)
"""

import json
import logging
import math
import re
import sys
from pathlib import Path

import publishers
from publishers import DataTransformationPublisher, ExpressionError

ROOT = Path(__file__).parent
results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(("PASS  " if ok else "FAIL  ") + name + (f"   {detail}" if detail and not ok else ""))


pub = DataTransformationPublisher({}, logging.getLogger("test_expressions"))
pub.logger.setLevel(logging.CRITICAL)
FUNCS = pub.safe_functions


def legacy_eval(expression, context):
    # The pre-4.9.2 evaluator, verbatim. Used ONLY on the trusted corpus below.
    return eval(expression, {'__builtins__': {}, **FUNCS, **context})


# --- 1. equivalence on every real expression ---------------------------------

CORPUS = [
    "(Temperature + SetPoint) / 2",
    "FlowRate + SecondaryFlow",
    "abs(Temperature - SetPoint)",
    "Temperature * 1.8 + 32",
    "(Pressure * 0.145038)",
    "Voltage * Current * PowerFactor",
    "max(Temp1, Temp2, Temp3)",
    "round(FlowRate * 60, 2)",
    "sqrt(Voltage**2 + Current**2)",
    "(Output / Input) * 100 if Input > 0 else 0",
    "(Output / Input) * 100",
    "Temperature if Temperature < 100 else 100",
    "(Pressure1 + Pressure2 + Pressure3) / 3",
    "value * 100",
    "round(sqrt(3) * v * ((ia + ib + ic) / 3) * pf / 1000, 2)",
    "(Pressure - 100) / (1000 - 100)",
    "RunTime / 3600",
    "-42.379 + 2.04901523*Temperature + 10.14333127*Humidity - 0.22475541*Temperature*Humidity",
    "Tag1 + Tag2",
    "NewSensor * 2.5 + OtherTag",
    "kw",
    # each allowed construct, so nothing that works today quietly stops
    "min(a, b) + floor(c) + ceil(c) + log(a) + log10(b) + exp(0) + sin(a) + cos(a) + tan(a)",
    "pow(a, 2) + a ** 2 + -a + +b + abs(-b)",
    "round(a, ndigits=1)",
    "sum([a, b, c])",
    "max((a, b, c))",
    "a % 3 + a // 2",
    "a > 1 and b > 1",
    "a > 100 or b > 1",
    "not (a > b)",
    "1 < a < 100",
    "a < 100 < b",
    "a if a > b else b if b > c else c",
    "a in (1.5, 2.5, 3.5)",
    "a not in [1, 2]",
    "status == 'RUN'",
    "status != 'RUN' or a > 0",
    "flag and a",
    "flag or b",
    "int_a & 6",
    "int_a | 1",
    "int_a ^ 5",
    "int_a << 2",
    "int_a >> 1",
    "~int_a",
    "a is None",
    "a is not None",
    "None",
    "True and 5",
    "1e3 + 2.5e-2",
    "  a + b  ",
    "a +\n b",
    "2 ** 0.5",
    "(a)",
    "-a ** 2",
    "a / 0 if b == 0 else a",
]
# plus every "expression" value found in the shipped configs and docs
for path in list(ROOT.glob("config/*.json")) + [ROOT / "tags_config.json"]:
    try:
        doc = json.loads(path.read_text())
    except Exception:
        continue
    stack = [doc]
    while stack:
        n = stack.pop()
        if isinstance(n, dict):
            if isinstance(n.get("expression"), str):
                CORPUS.append(n["expression"])
            stack.extend(n.values())
        elif isinstance(n, list):
            stack.extend(n)
for path in list((ROOT / "docs").glob("*.md")) + list((ROOT / "documentation").glob("*.md")) + [ROOT / "README.md", ROOT / "test_simulation.py"]:
    CORPUS += re.findall(r'"expression":\s*"([^"]+)"', path.read_text())
CORPUS = list(dict.fromkeys(CORPUS))

BASE = dict(Temperature=72.5, SetPoint=70.0, FlowRate=12.25, SecondaryFlow=3.5, Pressure=145.0,
            Pressure1=10.0, Pressure2=12.0, Pressure3=14.0, Voltage=480.0, Current=12.5,
            PowerFactor=0.92, Temp1=70.0, Temp2=75.5, Temp3=68.0, Output=40.0, Input=50.0,
            RunTime=7200.0, Humidity=55.0, value=21.5, v=480.0, ia=10.0, ib=11.0, ic=12.0,
            pf=0.9, kw=41.2, Tag1=1.5, Tag2=2.5, NewSensor=4.0, OtherTag=7.0,
            a=3.5, b=7.25, c=2.0, int_a=13, flag=0, status="RUN")
CONTEXTS = [
    BASE,
    dict(BASE, Input=0.0, b=0.0, Temperature=150.0, status="STOP", flag=2, int_a=0),
    dict(BASE, Output=-5.0, a=-2.5, Temperature=-10.0, value=0),
]


def same(x, y):
    if isinstance(x, float) and isinstance(y, float) and math.isnan(x) and math.isnan(y):
        return True
    return type(x) is type(y) and x == y


mismatch = []
compared = 0
for expr in CORPUS:
    for ctx in CONTEXTS:
        try:
            old = ("ok", legacy_eval(expr, ctx))
        except Exception as e:
            old = ("err", type(e).__name__)
        try:
            new = ("ok", pub._evaluate_expression(expr, ctx))
        except Exception as e:
            new = ("err", type(e).__name__)
        compared += 1
        if old[0] != new[0] or (old[0] == "ok" and not same(old[1], new[1])):
            # an expression the old eval refused (NameError on a tag this
            # context does not carry) only has to still be refused
            if not (old[0] == "err" and new[0] == "err"):
                mismatch.append((expr, old, new))
print(f"corpus: {len(CORPUS)} expressions, {compared} evaluations")
check(f"{len(CORPUS)} real expressions give identical results to the old eval", not mismatch, mismatch[:3])

# the corpus must actually have run, not just errored the same way twice
oks = sum(1 for e in CORPUS if all(k in BASE for k in re.findall(r"[A-Za-z_]\w*", e) if k not in FUNCS and k not in ("if", "else", "and", "or", "not", "in", "is", "None", "True", "ndigits")))
check("corpus is not vacuous (most expressions evaluate)", oks >= 40, f"{oks}")

# the same through the real publisher path, slash tag names via aliases
pub2 = DataTransformationPublisher({
    "computed_tags": [{
        "target_tag": "Power/Total_kW",
        "expression": "round(sqrt(3) * v * ((ia + ib + ic) / 3) * pf / 1000, 2)",
        "dependencies": {"v": "Power/Meter_01/V", "ia": "Power/Meter_01/CurrentA",
                         "ib": "Power/Meter_01/CurrentB", "ic": "Power/Meter_01/CurrentC",
                         "pf": "Power/Meter_01/PF"},
        "window_seconds": 60,
    }],
    "transformations": [{"type": "custom", "source_tag": "raw", "target_tag": "scaled",
                         "expression": "value * 100"}],
}, logging.getLogger("t2"))
pub2.logger.setLevel(logging.CRITICAL)
pub2.start()
for name, val in [("Power/Meter_01/V", 480.0), ("Power/Meter_01/CurrentA", 10.0),
                  ("Power/Meter_01/CurrentB", 11.0), ("Power/Meter_01/CurrentC", 12.0),
                  ("Power/Meter_01/PF", 0.9), ("raw", 2.5)]:
    pub2.publish(name, val, timestamp=1000.0)
expected = round(round(math.sqrt(3) * 480.0 * ((10.0 + 11.0 + 12.0) / 3) * 0.9 / 1000, 2), 4)
check("slash tag names, aliases and rolling window through publish()",
      pub2.transformed_cache.get("Power/Total_kW", {}).get("value") == expected,
      pub2.transformed_cache)
check("custom transformation through publish()",
      pub2.transformed_cache.get("scaled", {}).get("value") == 250.0, pub2.transformed_cache)

# --- 2. escapes -------------------------------------------------------------

ESCAPES = [
    "().__class__",
    "().__class__.__mro__",
    "().__class__.__mro__[1].__subclasses__()",
    "().__class__.__base__.__subclasses__()",
    "(1).__class__",
    "'x'.__class__",
    "'x'.join(['a'])",
    "'{0.__class__}'.format(a)",
    "a.__class__",
    "a.real",
    "abs.__call__(1)",
    "abs.__globals__",
    "sqrt.__self__",
    "__import__('os').system('id')",
    "__builtins__",
    "__builtins__['eval']('1')",
    "getattr(a, '__class__')",
    "eval('1')",
    "exec('x = 1')",
    "compile('1', 'x', 'eval')",
    "open('/etc/passwd')",
    "globals()",
    "locals()",
    "vars()",
    "dir()",
    "type(a)",
    "input()",
    "lambda: 1",
    "(lambda x: x)(1)",
    "(lambda: __import__('os'))()",
    "[x for x in (1, 2)]",
    "{x for x in (1, 2)}",
    "{x: x for x in (1, 2)}",
    "(x for x in (1, 2))",
    "[1, 2, 3][0]",
    "{'a': 1}['a']",
    "{'a': 1}",
    "{1, 2}",
    "a[0]",
    "'abc'[0]",
    "a[0:1]",
    "max(*[1, 2])",
    "max(**{'a': 1})",
    "[*a]",
    "f'{a}'",
    "f'{a.__class__}'",
    "(x := 1)",
    "await a",
    "yield",
    "a if b else c.d",
    "1 if True else ().__class__",
    "0 and ().__class__",
    "True or ().__class__",
    "max(a, key=lambda x: x)",
    "max(a, b, key=getattr)",
    "round(a, ndigits=().__class__)",
    "abs(a)(1)",
    "a(1)",
    "__a",
    "_a",
    "round(a, __x=1)",
    "(a).b",
    "a;b",
    "import os",
    "a = 1",
    "",
    "a +",
    "((((",
    "1 << 100000000",
    "9 ** 9 ** 9",
    "pow(9, 10 ** 9)",
    "a" * 5000,
]
allowed_unsafe = []
for expr in ESCAPES:
    try:
        r = pub._evaluate_expression(expr, {"a": 1, "b": 2, "c": 3, "__a": 1, "_a": 1})
        allowed_unsafe.append((expr[:60], r))
    except ExpressionError:
        pass
    except Exception as e:
        # must be refused by the evaluator itself, with a message naming the
        # expression, not by luck further down
        allowed_unsafe.append((expr[:60], f"{type(e).__name__}: {e}"))
check(f"{len(ESCAPES)} escapes and abuses all raise ExpressionError", not allowed_unsafe, allowed_unsafe[:5])

try:
    pub._evaluate_expression("().__class__.__mro__", {})
    named = False
except ExpressionError as e:
    named = "().__class__.__mro__" in str(e)
check("the error names the expression", named)

# nothing in the expression ran: a side effect planted in an unreached branch
canary = []
FUNCS_BACKUP = dict(pub.safe_functions)
pub.safe_functions["boom"] = lambda: canary.append(1)
for expr in ["boom() if False else ().__class__", "boom() + ().__class__"]:
    try:
        pub._evaluate_expression(expr, {})
    except ExpressionError:
        pass
pub.safe_functions.clear()
pub.safe_functions.update(FUNCS_BACKUP)
check("the whole tree is validated before anything runs", canary == [])

# a tag value can never smuggle code: strings stay data
check("a string tag value is data, not code",
      pub._evaluate_expression("s", {"s": "__import__('os')"}) == "__import__('os')")

# eval() is gone from the module
src = (ROOT / "publishers.py").read_text()
code_lines = [l for l in src.splitlines() if re.search(r"(?<![\w.])(eval|exec)\(", l) and not l.lstrip().startswith(("#", '"', "Replaces", "Never"))]
check("publishers.py has no eval( or exec( call", not [l for l in code_lines if "Replaces eval" not in l and "Never eval" not in l], code_lines)

# --- 3. the CVE-2022-25304 mitigation is untouched --------------------------

import subprocess
head = subprocess.run(["git", "-C", str(ROOT), "show", "d94d8c6:opcua_server.py"],
                      capture_output=True, text=True)
def block(text):
    m = re.search(r"def apply_chunk_limits\(.*?\n    return True\n", text, re.S)
    return m.group(0) if m else None


if head.returncode == 0:
    check("apply_chunk_limits() body is byte-identical to the v4.1.10 original (d94d8c6)",
          block(head.stdout) is not None
          and block(head.stdout) == block((ROOT / "opcua_server.py").read_text()))
else:
    print("note: d94d8c6 not in this clone's history, byte comparison skipped")
    check("apply_chunk_limits() present", block((ROOT / "opcua_server.py").read_text()) is not None)

import opcua_server
check("apply_chunk_limits installs the guard on the real library", opcua_server.apply_chunk_limits() is True)
from opcua.common.connection import SecureConnection
check("SecureConnection is guarded", getattr(SecureConnection, "_emberburn_chunk_guard", False) is True)
check("create_server still applies it before any client connects",
      "apply_chunk_limits(" in (ROOT / "opcua_server.py").read_text().split("def create_server", 1)[1])
audit = (ROOT / ".github/workflows/security-audit.yml").read_text()
check("security-audit.yml still ignores only the two opcua ids and runs test_chunk_limits",
      "--ignore-vuln PYSEC-2026-888" in audit and "--ignore-vuln GHSA-mfpj-3qhm-976m" in audit
      and audit.count("--ignore-vuln") == 2 and "python test_chunk_limits.py" in audit)

print(f"\n{sum(results)}/{len(results)}")
sys.exit(0 if all(results) else 1)
