from __future__ import annotations

import ast
import builtins
import inspect
import math
import sys
from functools import lru_cache
from threading import RLock
import types
from dataclasses import dataclass
from typing import Any, Dict, Tuple

from .live.universal_incremental import inspect_incremental_source, make_incremental_strategy_class

import numpy as np
import pandas as pd


class DynamicStrategySecurityError(ValueError):
    pass


class DynamicStrategyLoadError(ValueError):
    pass


BANNED_IMPORTS = {
    "os", "sys", "subprocess", "socket", "requests", "urllib", "http", "ftplib",
    "shutil", "pathlib", "glob", "pickle", "marshal", "ctypes", "importlib", "builtins",
}

ALLOWED_IMPORT_ROOTS = {"pandas", "numpy", "math", "datetime", "statistics", "__future__", "dataclasses", "typing"}
# One project-owned implementation module is explicitly exposed to DB source.
# Do NOT add the whole `strategies` root: that would let pasted code import any
# project strategy or bypass the restricted dynamic-source boundary.
TRUSTED_STRATEGY_IMPORTS = {
    "strategies.v96_native_runtime": {"V96NativeIncrementalStrategy"},
}

BANNED_CALL_NAMES = {
    "open", "eval", "exec", "compile", "input", "help", "dir", "globals", "locals", "vars",
    "__import__", "getattr", "setattr", "delattr", "breakpoint", "memoryview",
}

BANNED_ATTR_NAMES = {
    "__dict__", "__class__", "__bases__", "__mro__", "__subclasses__", "__globals__",
    "__code__", "__closure__", "__getattribute__", "__setattr__", "__delattr__",
}

ALLOWED_BUILTINS: dict[str, Any] = {
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "dict": dict,
    "enumerate": enumerate,
    "float": float,
    "int": int,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "min": min,
    "pow": pow,
    "range": range,
    "reversed": reversed,
    "round": round,
    "set": set,
    "slice": slice,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "zip": zip,
    "object": object,
    "super": super,
    "staticmethod": staticmethod,
    "classmethod": classmethod,
    "__build_class__": builtins.__build_class__,
    "Exception": Exception,
    "ValueError": ValueError,
    "TypeError": TypeError,
}


class _DynamicBaseStrategy:
    """Minimal safe BaseStrategy exposed to dynamic DB strategies."""

    def __init__(self, df, **kwargs):
        self.df = df.copy()

    def generate(self):
        raise NotImplementedError("Strategy must implement generate()")


_SAFE_BASE_STRATEGY_MODULE = types.ModuleType("base_strategy")
_SAFE_BASE_STRATEGY_MODULE.BaseStrategy = _DynamicBaseStrategy


def _safe_import(name: str, globals: Any = None, locals: Any = None, fromlist: tuple[str, ...] = (), level: int = 0) -> Any:
    # Explicitly support the project's harmless strategy base import used by static
    # strategies when the same source is attached through the Dynamic DB editor.
    if level == 1 and str(name) == "base_strategy":
        return _SAFE_BASE_STRATEGY_MODULE

    exact_name = str(name)
    if level == 0 and exact_name in TRUSTED_STRATEGY_IMPORTS:
        requested = set(fromlist or ())
        if not requested or not requested.issubset(TRUSTED_STRATEGY_IMPORTS[exact_name]):
            raise ImportError(f"Import from trusted module '{name}' is restricted")
        return builtins.__import__(name, globals, locals, fromlist, level)
    root = exact_name.split(".", 1)[0]
    if root not in ALLOWED_IMPORT_ROOTS:
        raise ImportError(f"Import '{name}' is not allowed in strategy code")
    return builtins.__import__(name, globals, locals, fromlist, level)


class _StrategySafetyVisitor(ast.NodeVisitor):
    def visit_Import(self, node: ast.Import) -> Any:
        for alias in node.names:
            root = alias.name.split(".", 1)[0]
            if root in BANNED_IMPORTS or root not in ALLOWED_IMPORT_ROOTS:
                raise DynamicStrategySecurityError(f"Import '{alias.name}' is not allowed")
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> Any:
        module = node.module or ""
        # Permit only the known, minimal project base strategy relative import.
        if node.level == 1 and module == "base_strategy":
            imported = {alias.name for alias in node.names}
            if imported != {"BaseStrategy"}:
                raise DynamicStrategySecurityError("Only BaseStrategy may be imported from .base_strategy")
            self.generic_visit(node)
            return

        if node.level == 0 and module in TRUSTED_STRATEGY_IMPORTS:
            imported = {alias.name for alias in node.names}
            if not imported or not imported.issubset(TRUSTED_STRATEGY_IMPORTS[module]):
                raise DynamicStrategySecurityError(f"Imports from trusted module '{module}' are restricted")
            self.generic_visit(node)
            return
        root = module.split(".", 1)[0]
        if root in BANNED_IMPORTS or root not in ALLOWED_IMPORT_ROOTS:
            raise DynamicStrategySecurityError(f"Import from '{module}' is not allowed")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> Any:
        func = node.func
        if isinstance(func, ast.Name) and func.id in BANNED_CALL_NAMES:
            raise DynamicStrategySecurityError(f"Call to '{func.id}' is not allowed")
        if isinstance(func, ast.Attribute) and func.attr in BANNED_CALL_NAMES:
            raise DynamicStrategySecurityError(f"Call to '.{func.attr}' is not allowed")
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> Any:
        # Allow the conventional super().__init__(...) call used by strategies that
        # inherit the safe BaseStrategy shim. Other dunder attribute access remains blocked.
        if (
            node.attr == "__init__"
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "super"
        ):
            self.generic_visit(node)
            return
        if node.attr in BANNED_ATTR_NAMES or (node.attr.startswith("__") and node.attr.endswith("__")):
            raise DynamicStrategySecurityError(f"Access to attribute '{node.attr}' is not allowed")
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> Any:
        if node.id in BANNED_CALL_NAMES:
            raise DynamicStrategySecurityError(f"Use of '{node.id}' is not allowed")
        self.generic_visit(node)


def _validated_strategy_ast(source_code: str) -> tuple[ast.Module, list[str]]:
    # Source length is not a resource budget. Keep the complete source and every
    # security check; process isolation/memory limits belong to the worker host.
    source = (source_code or "").strip()

    if not source:
        raise DynamicStrategyLoadError(
            "No strategy source code attached"
        )

    try:
        tree = ast.parse(source, mode="exec")
    except SyntaxError as exc:
        raise DynamicStrategyLoadError(
            f"Syntax check failed: {exc}"
        ) from exc

    _StrategySafetyVisitor().visit(tree)

    classes = [
        node.name
        for node in tree.body
        if isinstance(node, ast.ClassDef)
    ]

    if not classes:
        raise DynamicStrategyLoadError(
            "Strategy code must define a class with a generate(self) method"
        )

    return tree, classes


def validate_dynamic_strategy_source(source_code: str) -> dict[str, Any]:
    try:
        _, classes = _validated_strategy_ast(source_code)
    except (MemoryError, RecursionError) as exc:
        raise DynamicStrategyLoadError(
            "Strategy validation exhausted available memory or compiler recursion capacity"
        ) from exc
    return {"ok": True, "classes": classes}


def _find_strategy_class(namespace: dict[str, Any]) -> type:
    # A custom source may use `from .base_strategy import BaseStrategy` and
    # define `class CustomVersion(BaseStrategy): ...`.  Never select that imported
    # base: it also exposes generate(), but its method is not implemented.
    def is_authored_strategy(value: Any) -> bool:
        return (
            inspect.isclass(value)
            and value is not _DynamicBaseStrategy
            and value.__module__ == "dynamic_strategy"
            and callable(getattr(value, "generate", None))
            and "generate" in value.__dict__
        )

    preferred = namespace.get("Strategy")
    if is_authored_strategy(preferred):
        return preferred

    candidates = [value for value in namespace.values() if is_authored_strategy(value)]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise DynamicStrategyLoadError(
            "Multiple executable strategy classes found. Rename the intended class to Strategy."
        )
    raise DynamicStrategyLoadError(
        "No executable strategy class found. Define class Strategy or a class with its own generate(self)."
    )


def _filter_init_params(strategy_class: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        signature = inspect.signature(strategy_class.__init__)
    except (TypeError, ValueError):
        return dict(params)

    parameters = signature.parameters
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values()):
        return dict(params)

    allowed = {
        name
        for name, param in parameters.items()
        if name not in {"self", "df"}
        and param.kind in {inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY}
    }
    return {key: value for key, value in params.items() if key in allowed}


_META_PARAM_KEYS = {
    "source_code", "strategy_type", "market", "timeframe", "entry_rules", "exit_rules",
    "confirmation_rules", "risk_rules", "invalidation_rules", "trade_management_rules", "notes",
    "performance_metrics", "runtime_config", "default_runtime_config", "runtime_config_schema", "engine_mode",
    "source_code_sha256", "live_history_bars", "required_history_bars",
    "live_incremental_enabled", "live_incremental_parity_verified",
    "live_incremental_extended_parity_verified",
    "live_incremental_approved_source_sha256", "live_incremental_adapter_id",
    "live_incremental_contract", "live_incremental_extended_parity_report", "source_file_relative_path",
}


def extract_dynamic_strategy_params(parameters: dict[str, Any] | None) -> dict[str, Any]:
    params = parameters if isinstance(parameters, dict) else {}
    explicit = params.get("strategy_params")
    if isinstance(explicit, dict):
        return dict(explicit)

    result: dict[str, Any] = {}
    for key, value in params.items():
        if str(key).startswith("_") or key in _META_PARAM_KEYS:
            continue
        if isinstance(value, (str, int, float, bool)) or value is None:
            result[str(key)] = value
    return result


# lru_cache alone allows simultaneous misses for the same source. Serialize
# loading (including temporary sys.modules registration) without locking generate().
_DYNAMIC_LOAD_LOCK = RLock()


@lru_cache(maxsize=64)
def _load_dynamic_strategy_class_cached(source_code: str) -> type:
    tree, _ = _validated_strategy_ast(source_code)
    safe_builtins = dict(ALLOWED_BUILTINS)
    safe_builtins["__import__"] = _safe_import
    namespace: dict[str, Any] = {
        "__builtins__": safe_builtins,
        "__name__": "dynamic_strategy",
        "pd": pd,
        "pandas": pd,
        "np": np,
        "numpy": np,
        "math": math,
    }
    # Compile the exact AST that passed validation rather than parsing a large
    # source a second time. Release it before executing module-level definitions.
    code = compile(tree, "<dynamic_strategy>", "exec")
    del tree

    # dataclasses/typing may inspect sys.modules using the class __module__. Register
    # a short-lived module while executing the sandboxed namespace, then restore it.
    module_name = "dynamic_strategy"
    previous_module = sys.modules.get(module_name)
    dynamic_module = types.ModuleType(module_name)
    dynamic_module.__dict__.update(namespace)
    sys.modules[module_name] = dynamic_module
    try:
        exec(code, dynamic_module.__dict__, dynamic_module.__dict__)
        namespace = dynamic_module.__dict__
    finally:
        if previous_module is None:
            sys.modules.pop(module_name, None)
        else:
            sys.modules[module_name] = previous_module

    klass = _find_strategy_class(namespace)
    # Exact-source pinned native runtime (e.g. NAS100 V4.24): the DB class and
    # its generate() stay unchanged; the runtime adds the native lifecycle and
    # is bridged through the same universal contract below.
    from .live.pinned_native_runtimes import pinned_runtime_for_source
    pinned = pinned_runtime_for_source(source_code)
    if pinned is not None:
        return pinned.build(klass, source_code)
    contract = inspect_incremental_source(source_code)
    if contract["compatible"]:
        # A strategy may expose the lifecycle shape for research/replay while
        # explicitly refusing native runner registration until independent
        # release gates pass. Do not turn such a class into a native bridge.
        if getattr(klass, "NATIVE_INCREMENTAL_RELEASE_ELIGIBLE", True) is False:
            return klass
        return make_incremental_strategy_class(klass)
    return klass


def load_dynamic_strategy_class(source_code: str) -> type:
    # Source text is the cache key. Editing/saving strategy code automatically
    # creates a new cache entry, while unchanged live candles avoid recompiling
    # large strategy modules on every runner invocation.
    source = str(source_code or "").strip()
    with _DYNAMIC_LOAD_LOCK:
        try:
            return _load_dynamic_strategy_class_cached(source)
        except (MemoryError, RecursionError) as exc:
            # Do not retry expensive compilation or fall back to another strategy.
            # SIGKILL cannot be caught here; worker supervision remains required.
            raise DynamicStrategyLoadError(
                "Strategy loading exhausted available memory or compiler recursion capacity"
            ) from exc


def build_dynamic_strategy_entry(
    strategy_id: str | None,
    strategy_name: str | None,
    db_parameters: dict[str, Any] | None,
) -> Tuple[Any, Dict[str, Any], str]:
    params = db_parameters if isinstance(db_parameters, dict) else {}
    source_code = str(params.get("source_code") or "")
    strategy_class = load_dynamic_strategy_class(source_code)
    strategy_params = _filter_init_params(strategy_class, extract_dynamic_strategy_params(params))
    canonical_name = strategy_name or strategy_id or getattr(strategy_class, "__name__", "Dynamic Strategy")
    return strategy_class, strategy_params, str(canonical_name)
