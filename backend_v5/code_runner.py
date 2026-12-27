"""Restricted Python runner for the Drn AI tools panel.

This is intentionally not a general-purpose shell. Imports, attributes, file
access, networking, reflection and dynamic evaluation are not exposed.
"""
from __future__ import annotations
import ast
import io
import multiprocessing as mp
try:
    import resource
except ImportError:  # pragma: no cover - Android/Linux provides resource
    resource = None
import time
from typing import Any

_ALLOWED_NODES = {
    ast.Module, ast.Expr, ast.Assign, ast.AnnAssign, ast.AugAssign,
    ast.Name, ast.Load, ast.Store, ast.Constant, ast.List, ast.Tuple,
    ast.Dict, ast.Set, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare,
    ast.If, ast.For, ast.While, ast.Break, ast.Continue, ast.Pass,
    ast.Call, ast.IfExp, ast.Subscript, ast.Slice, ast.ListComp,
    ast.SetComp, ast.DictComp, ast.comprehension, ast.JoinedStr,
    ast.FormattedValue, ast.FunctionDef, ast.arguments, ast.arg,
    ast.Return, ast.keyword, ast.operator, ast.unaryop, ast.boolop,
    ast.cmpop, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv,
    ast.Mod, ast.Pow, ast.USub, ast.UAdd, ast.Not, ast.And, ast.Or,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In,
    ast.NotIn, ast.Is, ast.IsNot, ast.GeneratorExp, ast.Starred,
}

_SAFE_BUILTINS = {
    "abs": abs, "all": all, "any": any, "bool": bool, "dict": dict,
    "enumerate": enumerate, "float": float, "int": int, "len": len,
    "list": list, "max": max, "min": min, "pow": pow, "print": print,
    "range": range, "round": round, "set": set, "sorted": sorted,
    "str": str, "sum": sum, "tuple": tuple, "zip": zip,
}

class CodeRejected(ValueError):
    pass

def validate_python(source: str) -> ast.Module:
    if not isinstance(source, str) or not source.strip():
        raise CodeRejected("کدی برای اجرا ارسال نشده است.")
    if len(source.encode("utf-8")) > 20000:
        raise CodeRejected("حداکثر حجم کد ۲۰ کیلوبایت است.")
    try:
        tree = ast.parse(source, mode="exec")
    except SyntaxError as exc:
        raise CodeRejected(f"خطای نحوی در خط {exc.lineno}: {exc.msg}") from exc
    for node in ast.walk(tree):
        if type(node) not in _ALLOWED_NODES:
            raise CodeRejected(f"این ساختار در محیط امن مجاز نیست: {type(node).__name__}")
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            raise CodeRejected("نام‌های داخلی پایتون مجاز نیستند.")
        if isinstance(node, ast.Constant) and not isinstance(node.value, (str, int, float, bool, type(None))):
            raise CodeRejected("این نوع مقدار مجاز نیست.")
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id not in _SAFE_BUILTINS:
                # Calls to functions declared in the same submitted program are allowed.
                declared = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
                if node.func.id not in declared:
                    raise CodeRejected(f"تابع {node.func.id} در فهرست مجاز نیست.")
            elif not isinstance(node.func, ast.Name):
                raise CodeRejected("فراخوانی متدها و ویژگی‌های اشیا مجاز نیست.")
    return tree

def _worker(source: str, conn):
    try:
        if resource is not None:
            resource.setrlimit(resource.RLIMIT_CPU, (3, 3))
            memory_limit = 256 * 1024 * 1024
            if hasattr(resource, "RLIMIT_AS"):
                resource.setrlimit(resource.RLIMIT_AS, (memory_limit, memory_limit))
    except Exception:
        pass
    output = io.StringIO()
    env: dict[str, Any] = {"__builtins__": _SAFE_BUILTINS, "print": lambda *a, **k: print(*a, file=output, **k)}
    try:
        tree = validate_python(source)
        exec(compile(tree, "<drn-ai-code>", "exec"), env, env)
        result = env.get("result")
        text = output.getvalue()
        if result is not None:
            text += ("" if not text or text.endswith("\n") else "\n") + str(result)
        conn.send({"ok": True, "output": text[:60000]})
    except BaseException as exc:
        conn.send({"ok": False, "error": f"{type(exc).__name__}: {exc}"[:3000], "output": output.getvalue()[:10000]})
    finally:
        conn.close()

def run_python(source: str, timeout_seconds: float = 4.0) -> dict[str, Any]:
    validate_python(source)
    ctx = mp.get_context("spawn")
    parent, child = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_worker, args=(source, child), daemon=True)
    started = time.monotonic()
    process.start()
    child.close()
    process.join(timeout_seconds)
    if process.is_alive():
        process.terminate()
        process.join(1)
        return {"ok": False, "error": "زمان اجرای کد از حد مجاز بیشتر شد.", "output": "", "duration_ms": int((time.monotonic()-started)*1000)}
    if parent.poll():
        result = parent.recv()
    else:
        result = {"ok": False, "error": "اجرای کد بدون نتیجه پایان یافت.", "output": ""}
    parent.close()
    result["duration_ms"] = int((time.monotonic()-started)*1000)
    return result
