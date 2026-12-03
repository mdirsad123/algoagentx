"""List every warmup-gate / right-edge site the native evaluator rewrites."""
import ast
import sys

sys.path.insert(0, "/work/scripts/nas100_v424_research")
from _common import read_source  # noqa: E402

tree = ast.parse(read_source())
consts = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Constant) and type(n.value) is int and n.value == 80000]
attrs = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "LIVE_HISTORY_BARS"]
names = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == "LIVE_HISTORY_BARS"]
defaults = []
for n in ast.walk(tree):
    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for x in n.args.defaults + [k for k in n.args.kw_defaults if k is not None]:
            if isinstance(x, ast.Constant) and x.value == 80000:
                defaults.append((n.name, n.lineno))
print("const80000", len(consts), consts)
print("attr", len(attrs), attrs)
print("name", len(names), names)
print("defaults", defaults)
