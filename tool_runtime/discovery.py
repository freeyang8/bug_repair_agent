"""工具发现：关键词检索、精确选择、工具引用、曝光预算。

Registered ≠ Enabled ≠ Exposed：搜索/曝光都只返回已启用工具。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .errors import ToolDisabled
from .lazy import load_schema, resolve_field
from .registry import ToolRegistry
from .types import (
    ExposureResult,
    SearchResult,
    ToolContext,
    ToolDefinition,
    ToolReference,
)

_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]+")
_SELECT_PREFIX = "select:"

DEFAULT_SEARCH_LIMIT = 5
DEFAULT_REFERENCE_BUDGET = 10_000
DEFAULT_EXPOSURE_BUDGET = 25_000


@dataclass
class _IndexEntry:
    definition: ToolDefinition
    name_lower: str
    aliases_lower: tuple[str, ...]
    hint_lower: str
    description_lower: str
    prompt_lower: str


@dataclass
class ToolDiscovery:
    registry: ToolRegistry
    search_limit: int = DEFAULT_SEARCH_LIMIT
    reference_budget: int = DEFAULT_REFERENCE_BUDGET
    exposure_budget: int = DEFAULT_EXPOSURE_BUDGET
    _entries: list[_IndexEntry] = field(default_factory=list, repr=False)
    _index_version: int = -1

    # ---------------------------------------------------------- 索引

    def _build_index(self) -> list[_IndexEntry]:
        version = self.registry.version
        if version == self._index_version:
            return self._entries
        entries = []
        for definition in self.registry.all():
            try:
                description = str(resolve_field(definition, "description") or "")
            except Exception:
                description = ""
            try:
                prompt = str(resolve_field(definition, "prompt") or "") if definition.prompt else ""
            except Exception:
                prompt = ""
            entries.append(
                _IndexEntry(
                    definition=definition,
                    name_lower=definition.name.lower(),
                    aliases_lower=tuple(alias.lower() for alias in definition.aliases),
                    hint_lower=str(definition.search_hint or "").lower(),
                    description_lower=description.lower(),
                    prompt_lower=prompt.lower(),
                )
            )
        self._entries = entries
        self._index_version = version
        return entries

    # ---------------------------------------------------------- 搜索

    @staticmethod
    def _tokenize(query: str) -> list[str]:
        return [token for token in _TOKEN_RE.findall(str(query).lower()) if token]

    def _score(self, entry: _IndexEntry, tokens: list[str], query_lower: str) -> int:
        score = 0
        if query_lower and query_lower == entry.name_lower:
            score += 50
        if query_lower and query_lower in entry.aliases_lower:
            score += 40
        for token in tokens:
            if token == entry.name_lower:
                score += 20
            elif token in entry.aliases_lower:
                score += 15
            elif token and token in entry.hint_lower:
                score += 8
            elif token and token in entry.description_lower:
                score += 4
            elif token and token in entry.prompt_lower:
                score += 2
        return score

    def search(
        self,
        query: str,
        context: ToolContext,
        *,
        limit: int | None = None,
        budget_chars: int | None = None,
    ) -> SearchResult:
        text = str(query or "").strip()
        if not text:
            return SearchResult(query=text)

        if text.lower().startswith(_SELECT_PREFIX):
            return self._select_result(text[len(_SELECT_PREFIX):].strip(), context, query=text)

        tokens = self._tokenize(text)
        query_lower = text.lower()
        max_results = int(limit if limit is not None else self.search_limit)
        budget = int(budget_chars if budget_chars is not None else self.reference_budget)

        scored: list[tuple[int, _IndexEntry]] = []
        disabled = 0
        for entry in self._build_index():
            score = self._score(entry, tokens, query_lower)
            if score <= 0:
                continue
            if not self.registry.is_enabled(entry.definition, context):
                disabled += 1
                continue
            scored.append((score, entry))

        scored.sort(key=lambda item: (-item[0], item[1].definition.priority, item[1].name_lower))
        total = len(scored)

        references: list[ToolReference] = []
        used = 0
        truncated = False
        for _, entry in scored[:max_results]:
            reference = ToolReference(
                name=entry.definition.name,
                registry_tool_id=entry.definition.registry_tool_id,
                description=entry.description_lower[:120],
            )
            size = len(json.dumps(reference.to_dict(), ensure_ascii=False))
            if used + size > budget:
                truncated = True
                break
            references.append(reference)
            used += size

        return SearchResult(
            query=text,
            references=references,
            total=total,
            truncated=truncated or total > len(references),
            chars=used,
            disabled_matches=disabled,
        )

    def _select_result(self, name: str, context: ToolContext, *, query: str) -> SearchResult:
        definition = self.registry.get(name)
        if definition is None:
            return SearchResult(query=query)
        if not self.registry.is_enabled(definition, context):
            return SearchResult(query=query, disabled_matches=1)
        reference = ToolReference(
            name=definition.name,
            registry_tool_id=definition.registry_tool_id,
            description=str(resolve_field(definition, "description") or "")[:120],
        )
        return SearchResult(query=query, references=[reference], total=1, chars=len(str(reference)))

    def select(self, name: str, context: ToolContext) -> ToolReference:
        result = self._select_result(name, context, query=f"{_SELECT_PREFIX}{name}")
        if not result.references:
            if result.disabled_matches:
                raise ToolDisabled(str(name))
            from .errors import ToolNotFound

            raise ToolNotFound(str(name))
        return result.references[0]

    # ---------------------------------------------------------- 引用

    def resolve_reference(self, reference, context: ToolContext) -> ToolDefinition:
        """引用必须重新过一遍启用门控，不能绕过功能开关。"""
        registry_tool_id = (
            reference.get("registry_tool_id")
            if isinstance(reference, dict)
            else getattr(reference, "registry_tool_id", None)
        )
        name = reference.get("name") if isinstance(reference, dict) else getattr(reference, "name", None)

        definition = self.registry.by_id(registry_tool_id) if registry_tool_id else None
        if definition is None and name:
            definition = self.registry.get(name)
        if definition is None:
            from .errors import ToolNotFound

            raise ToolNotFound(str(name or registry_tool_id))
        if not self.registry.is_enabled(definition, context):
            raise ToolDisabled(definition.name)
        return definition

    # ---------------------------------------------------------- 曝光

    def exposure_size(self, definition: ToolDefinition) -> int:
        schema = load_schema(definition)
        payload = {
            "name": definition.name,
            "description": schema.description,
            "input_schema": schema.input_schema,
        }
        return len(json.dumps(payload, ensure_ascii=False))

    def expose(
        self, context: ToolContext, *, budget_chars: int | None = None
    ) -> ExposureResult:
        budget = int(budget_chars if budget_chars is not None else self.exposure_budget)
        definitions = sorted(
            self.registry.enabled(context), key=lambda item: (item.priority, item.name)
        )

        chosen: list[ToolDefinition] = []
        skipped: list[str] = []
        used = 0
        for definition in definitions:
            try:
                size = self.exposure_size(definition)
            except Exception:
                skipped.append(definition.name)
                continue
            if chosen and used + size > budget:
                skipped.append(definition.name)
                continue
            chosen.append(definition)
            used += size

        return ExposureResult(
            definitions=chosen,
            skipped=skipped,
            chars=used,
            budget_chars=budget,
        )

    def references_for(self, definitions) -> list[ToolReference]:
        references = []
        for definition in definitions:
            references.append(
                ToolReference(
                    name=definition.name,
                    registry_tool_id=definition.registry_tool_id,
                    description=str(resolve_field(definition, "description") or "")[:120],
                )
            )
        return references
