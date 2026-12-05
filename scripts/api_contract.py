"""前后端 API 契约闸门。

单一事实来源：FastAPI 生成的 OpenAPI。
  - `docs/openapi.json` 是提交到仓库的契约快照，后端改动导致漂移会失败；
  - 静态扫描 `web/app.js` 里的 `api(...)` 与下载 `href`，核对路径、方法、
    query 参数名和 JSON body 顶层字段；
  - 不启动服务、不联网，适合每次改代码后和 CI 中运行。

用法：
  python scripts/api_contract.py            # 校验
  python scripts/api_contract.py --write    # 后端契约变更后更新快照
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 契约检查不需要真实模型；避免本地/CI 因缺少 key 在 import 阶段失败
os.environ.setdefault("DEEPSEEK_API_KEY", "contract-check-dummy")

import server  # noqa: E402  (导入后 FastAPI app 可用)

APP_JS = ROOT / "web" / "app.js"
OPENAPI_SNAPSHOT = ROOT / "docs" / "openapi.json"
HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}


@dataclass(frozen=True)
class FrontendCall:
    method: str
    path: str
    raw_path: str
    line: int
    query_keys: tuple[str, ...] = ()
    body_keys: tuple[str, ...] | None = None
    source: str = "api"


@dataclass(frozen=True)
class BackendOperation:
    method: str
    path: str
    raw_path: str
    query_keys: frozenset[str]
    body_keys: frozenset[str] | None


# ---------------------------------------------------------------- 通用扫描


def _scan_balanced(source: str, start: int, opener: str, closer: str) -> int:
    """从 start 处的 opener 开始找匹配的 closer，跳过字符串与模板字符串。"""
    depth = 0
    quote: str | None = None
    escaped = False
    index = start
    while index < len(source):
        char = source[index]
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            index += 1
            continue
        if char in ("'", '"', "`"):
            quote = char
        elif char == opener:
            depth += 1
        elif char == closer:
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return -1


def _split_top_level(text: str, delimiter: str = ",") -> list[str]:
    parts: list[str] = []
    start = 0
    stack: list[str] = []
    quote: str | None = None
    escaped = False
    index = 0
    while index < len(text):
        char = text[index]
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            index += 1
            continue
        if char in ("'", '"', "`"):
            quote = char
        elif char in "([{":
            stack.append(char)
        elif char in ")]}":
            if stack:
                stack.pop()
        elif char == delimiter and not stack:
            parts.append(text[start:index])
            start = index + 1
        index += 1
    parts.append(text[start:])
    return parts


def _unquote(text: str) -> str | None:
    value = text.strip()
    if len(value) < 2:
        return None
    if value[0] in ("'", '"', "`") and value[-1] == value[0]:
        return value[1:-1]
    return None


def _normalize_path(path: str) -> str:
    raw = str(path or "").split("#", 1)[0].split("?", 1)[0]
    raw = re.sub(r"\{[^/{}]+\}", "{}", raw)
    raw = re.sub(r"\$\{[^{}]*\}", "{}", raw)
    if not raw.startswith("/"):
        raw = "/" + raw
    if len(raw) > 1:
        raw = raw.rstrip("/")
    return raw


def _query_keys(path: str) -> tuple[str, ...]:
    if "?" not in path:
        return ()
    query = path.split("?", 1)[1]
    keys: list[str] = []
    for part in query.split("&"):
        key = part.split("=", 1)[0].strip()
        if key and "${" not in key and key not in keys:
            keys.append(key)
    return tuple(keys)


def _body_keys(options: str) -> tuple[str, ...] | None:
    match = re.search(r"body\s*:\s*JSON\.stringify\s*\(", options)
    if match is None:
        return ()
    open_index = match.end() - 1
    close_index = _scan_balanced(options, open_index, "(", ")")
    if close_index < 0:
        return None
    inner = options[open_index + 1 : close_index].strip()
    if not inner.startswith("{"):
        return None
    brace_end = _scan_balanced(inner, 0, "{", "}")
    if brace_end < 0:
        return None
    obj = inner[1:brace_end]
    keys: list[str] = []
    for part in _split_top_level(obj, ","):
        part = part.strip()
        if not part or part.startswith("..."):
            continue
        key_match = re.match(
            r"^(?:['\"]([^'\"]+)['\"]|([A-Za-z_$][\w$]*))\s*(?::|$)",
            part,
        )
        if key_match is None:
            continue
        key = key_match.group(1) or key_match.group(2)
        if key and key not in keys:
            keys.append(key)
    return tuple(keys)


def _iter_api_calls(source: str) -> Iterable[FrontendCall]:
    for match in re.finditer(r"\bapi\s*\(", source):
        prefix = source[max(0, match.start() - 40) : match.start()]
        if re.search(r"(?:async\s+)?function\s*$", prefix):
            continue
        open_index = match.end() - 1
        close_index = _scan_balanced(source, open_index, "(", ")")
        if close_index < 0:
            continue
        args = source[open_index + 1 : close_index]
        parts = _split_top_level(args, ",")
        literal = _unquote(parts[0]) if parts else None
        if literal is None:
            continue
        options = parts[1] if len(parts) > 1 else ""
        method_match = re.search(r"method\s*:\s*['\"]([A-Za-z]+)['\"]", options)
        if method_match is not None:
            method = method_match.group(1).upper()
        elif re.search(r"method\s*:", options):
            method = "*"
        else:
            method = "GET"
        yield FrontendCall(
            method=method,
            path=_normalize_path(literal),
            raw_path=literal,
            line=source.count("\n", 0, match.start()) + 1,
            query_keys=_query_keys(literal),
            body_keys=_body_keys(options),
            source="api",
        )


def _iter_download_links(source: str) -> Iterable[FrontendCall]:
    for match in re.finditer(r'href="(/[^"]+)"', source):
        raw = match.group(1)
        if not raw.startswith("/workspace/"):
            continue
        yield FrontendCall(
            method="GET",
            path=_normalize_path(raw),
            raw_path=raw,
            line=source.count("\n", 0, match.start()) + 1,
            query_keys=_query_keys(raw),
            body_keys=(),
            source="href",
        )


# ---------------------------------------------------------------- OpenAPI 契约


def _resolve_schema(spec: dict, schema: dict | None) -> dict:
    if not isinstance(schema, dict):
        return {}
    if "$ref" in schema:
        name = str(schema["$ref"]).rsplit("/", 1)[-1]
        return _resolve_schema(spec, (spec.get("components", {}).get("schemas", {}) or {}).get(name))
    for key in ("allOf", "oneOf", "anyOf"):
        options = schema.get(key)
        if isinstance(options, list) and options:
            for option in options:
                if isinstance(option, dict) and option.get("type") != "null":
                    return _resolve_schema(spec, option)
            return _resolve_schema(spec, options[0])
    return schema


def _operation_body_keys(spec: dict, operation: dict) -> frozenset[str] | None:
    request_body = operation.get("requestBody") or {}
    content = request_body.get("content") or {}
    schema = content.get("application/json", {}).get("schema")
    if not isinstance(schema, dict):
        return None
    resolved = _resolve_schema(spec, schema)
    properties = resolved.get("properties")
    if not isinstance(properties, dict):
        return None
    return frozenset(str(key) for key in properties)


def _backend_operations(spec: dict) -> list[BackendOperation]:
    result: list[BackendOperation] = []
    for raw_path, methods in (spec.get("paths") or {}).items():
        if not isinstance(methods, dict):
            continue
        for method, operation in methods.items():
            if method.lower() not in HTTP_METHODS or not isinstance(operation, dict):
                continue
            query = {
                str(item.get("name"))
                for item in (operation.get("parameters") or [])
                if isinstance(item, dict) and item.get("in") == "query"
            }
            result.append(
                BackendOperation(
                    method=method.upper(),
                    path=_normalize_path(raw_path),
                    raw_path=raw_path,
                    query_keys=frozenset(query),
                    body_keys=_operation_body_keys(spec, operation),
                )
            )
    return result


def _frontend_calls(source: str | None = None) -> list[FrontendCall]:
    text = APP_JS.read_text(encoding="utf-8") if source is None else source
    calls = [*_iter_api_calls(text), *_iter_download_links(text)]
    return sorted(calls, key=lambda item: (item.line, item.method, item.path))


def check_contract() -> list[str]:
    spec = server.api.openapi()
    operations = _backend_operations(spec)
    by_key = {(item.method, item.path): item for item in operations}
    by_path: dict[str, list[BackendOperation]] = {}
    for item in operations:
        by_path.setdefault(item.path, []).append(item)

    problems: list[str] = []
    for call in _frontend_calls():
        route = by_key.get((call.method, call.path))
        if route is None and call.method == "*":
            candidates = by_path.get(call.path) or []
            if candidates:
                route = candidates[0]
        if route is None:
            alternatives = sorted({item.method for item in by_path.get(call.path, [])})
            if alternatives:
                problems.append(
                    f"app.js:{call.line} {call.source} {call.method} {call.raw_path}: "
                    f"method mismatch; backend has {', '.join(alternatives)}"
                )
            else:
                problems.append(
                    f"app.js:{call.line} {call.source} {call.method} {call.raw_path}: "
                    "no matching backend route"
                )
            continue
        unexpected_query = [
            key for key in call.query_keys if key not in route.query_keys
        ]
        if unexpected_query:
            problems.append(
                f"app.js:{call.line} {call.method} {call.raw_path}: "
                f"query params not declared by backend: {', '.join(unexpected_query)}"
            )
        if call.body_keys is not None and route.body_keys is not None:
            unexpected_body = [
                key for key in call.body_keys if key not in route.body_keys
            ]
            if unexpected_body:
                problems.append(
                    f"app.js:{call.line} {call.method} {call.raw_path}: "
                    f"JSON body fields not declared by backend: {', '.join(unexpected_body)}"
                )
    return problems


# ---------------------------------------------------------------- OpenAPI 快照


def _dump_spec(spec: dict) -> str:
    return json.dumps(spec, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _diff(expected, actual, path: str = "$", output: list[str] | None = None) -> list[str]:
    output = output if output is not None else []
    if len(output) >= 20:
        return output
    if type(expected) is not type(actual):
        output.append(f"{path}: type {type(expected).__name__} -> {type(actual).__name__}")
        return output
    if isinstance(expected, dict):
        for key in sorted(set(expected) | set(actual)):
            if key not in expected:
                output.append(f"{path}.{key}: added")
            elif key not in actual:
                output.append(f"{path}.{key}: removed")
            else:
                _diff(expected[key], actual[key], f"{path}.{key}", output)
            if len(output) >= 20:
                break
        return output
    if isinstance(expected, list):
        if len(expected) != len(actual):
            output.append(f"{path}: length {len(expected)} -> {len(actual)}")
        for index, (left, right) in enumerate(zip(expected, actual)):
            if len(output) >= 20:
                break
            _diff(left, right, f"{path}[{index}]", output)
        return output
    if expected != actual:
        output.append(f"{path}: {expected!r} -> {actual!r}")
    return output


def check_openapi_snapshot() -> list[str]:
    spec = server.api.openapi()
    if not OPENAPI_SNAPSHOT.exists():
        return [f"missing contract snapshot: {OPENAPI_SNAPSHOT.relative_to(ROOT)}"]
    try:
        expected = json.loads(OPENAPI_SNAPSHOT.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return [f"cannot read {OPENAPI_SNAPSHOT}: {exc}"]
    return _diff(expected, spec)


def write_openapi_snapshot() -> Path:
    OPENAPI_SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
    OPENAPI_SNAPSHOT.write_text(_dump_spec(server.api.openapi()), encoding="utf-8")
    return OPENAPI_SNAPSHOT


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check frontend/backend API contract")
    parser.add_argument(
        "--write",
        action="store_true",
        help="write docs/openapi.json from the current FastAPI app",
    )
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    if args.write:
        path = write_openapi_snapshot()
        print(f"wrote {path.relative_to(ROOT)}")
        return 0

    problems = [*check_openapi_snapshot(), *check_contract()]
    if problems:
        print("API contract check failed:")
        for problem in problems[:40]:
            print(f"  - {problem}")
        if len(problems) > 40:
            print(f"  ... and {len(problems) - 40} more")
        print("\nIf the backend contract changed intentionally, run:")
        print("  python scripts/api_contract.py --write")
        return 1

    calls = _frontend_calls()
    operations = _backend_operations(server.api.openapi())
    if not args.quiet:
        print(
            f"API contract OK: {len(calls)} frontend calls, "
            f"{len(operations)} backend operations, snapshot in sync."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
