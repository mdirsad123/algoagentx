"""Which module-level feature functions transitively read signal columns?

A function is memo-safe if neither it nor any module function it calls refers
to Position / strategy_stop_loss / strategy_target / signal_reason / attrs and
it only receives frames or arrays derived from candle columns.
"""
import ast
import sys

sys.path.insert(0, "/work/scripts/nas100_v424_research")
from _common import read_source  # noqa: E402

SIGNAL = {"Position", "strategy_stop_loss", "strategy_target", "signal_reason", "attrs"}
tree = ast.parse(read_source())
funcs = {}
for node in tree.body:
    if isinstance(node, ast.FunctionDef):
        funcs[node.name] = node  # later definitions shadow earlier ones, as at runtime


def direct(node):
    calls, sig = set(), set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
            calls.add(n.func.id)
        if isinstance(n, ast.Constant) and n.value in SIGNAL:
            sig.add(n.value)
        if isinstance(n, ast.Attribute) and n.attr in SIGNAL:
            sig.add(n.attr)
    return calls, sig


info = {k: direct(v) for k, v in funcs.items()}


def closure(name, seen=None):
    seen = seen or set()
    if name in seen or name not in info:
        return set()
    seen.add(name)
    calls, sig = info[name]
    out = set(sig)
    for c in calls:
        out |= closure(c, seen)
    return out


for name in ("_v14bank_make_bank", "_v15bank_make_bank", "_v17bank_make_bank", "_v24_minimal_bank", "v26_bank",
             "_v27_bank", "build_features", "extended_features", "gen_features", "compute_extra",
             "_v16features_feature_data", "_v28_context", "calc_features"):
    if name in funcs:
        args = [a.arg for a in funcs[name].args.args]
        print(f"{name:28s} line={funcs[name].lineno:5d} args={args} signal_refs={sorted(closure(name)) or 'NONE'}")

MEMO = ("_v14bank_make_bank", "_v15bank_make_bank", "_v17bank_make_bank", "_v24_minimal_bank", "_v27_bank", "gen_features")


def mutates_arg(name, seen=None):
    """Does the function (or a module callee receiving the arg) assign into its frame argument?"""
    fn = funcs[name]
    arg = fn.args.args[0].arg
    hits = []
    for n in ast.walk(fn):
        targets = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, (ast.AugAssign, ast.AnnAssign)) else []
        for t in targets:
            base = t
            while isinstance(base, (ast.Subscript, ast.Attribute)):
                base = base.value
            if isinstance(base, ast.Name) and base.id == arg and t is not base:
                hits.append(n.lineno)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) \
                and n.func.value.id == arg and n.func.attr in {"insert", "pop", "drop", "rename", "set_index", "sort_values", "reset_index", "update"}:
            if any(k.arg == "inplace" for k in n.keywords) or n.func.attr in {"insert", "pop", "update"}:
                hits.append(n.lineno)
    return hits


for name in MEMO:
    print(f"{name:22s} input_mutation_lines={mutates_arg(name) or 'NONE'} callees={sorted(c for c in info[name][0] if c in funcs)}")
