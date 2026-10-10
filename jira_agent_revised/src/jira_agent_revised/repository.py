from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, time as datetime_time
from pathlib import Path
from typing import Any

from langchain_core.documents import Document
from langsmith import traceable

from .schemas import StructuredFilters


KNOWN_CITY_PREFIXES = (
    "深圳",
    "珠海",
    "广州",
    "东莞",
    "中山",
    "韶关",
    "成都",
    "上海",
    "西安",
    "佛山",
    "惠州",
    "苏州",
    "杭州",
    "南京",
    "武汉",
    "长沙",
    "重庆",
    "北京",
    "天津",
)

DIRECT_ADMIN_CITIES = {"上海", "重庆", "北京", "天津"}

# Only parse an explicitly labelled site line from description. This intentionally
# avoids inferring site names from arbitrary summary/description text.
SITE_LABEL_RE = re.compile(
    r"现场\s*[:：]\s*(?:\r?\n\s*)?【?([^\r\n】]+)",
    re.IGNORECASE,
)


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _casefold(value: Any) -> str:
    return _text(value).casefold()


def _clean_values(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()

    for value in values:
        normalized = _text(value)
        folded = normalized.casefold()
        if normalized and folded not in seen:
            result.append(normalized)
            seen.add(folded)

    return result


def _as_text_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [_text(item) for item in value if _text(item)]

    text = _text(value)
    return [text] if text else []


def _strip_wrappers(text: str) -> str:
    """Remove common Jira/Markdown wrappers without altering the semantic name."""
    text = text.strip().strip("*").strip()
    text = text.strip("【】[]()（）").strip()
    return re.sub(r"\s+", " ", text)


def _remove_leading_internal_code(text: str) -> str:
    """Remove one leading internal alphabetic code such as G/J/Y/R."""
    return re.sub(r"^[A-Za-z](?=[\u4e00-\u9fff])", "", text)


def _norm_geo(text: str) -> str:
    """Normalize an administrative location for comparison."""
    text = _strip_wrappers(text)
    text = _remove_leading_internal_code(text)
    text = text.replace("省", "").replace("市", "").replace("地区", "")
    return re.sub(r"[\s\-—_·,，/]+", "", text).casefold()


def _norm_customer(text: str) -> str:
    """Normalize customer/site text while preserving meaningful Chinese characters."""
    text = _strip_wrappers(text)
    text = _remove_leading_internal_code(text)
    return re.sub(
        r"[\s\-—_·,，/（）()【】\[\]]+",
        "",
        text,
    ).casefold()


@dataclass(frozen=True)
class NormalizedSite:
    """Canonical representation of a Jira site value."""

    raw: str | None
    province: str | None = None
    city: str | None = None
    customer: str | None = None
    qualifier: str | None = None
    aliases: tuple[str, ...] = field(default_factory=tuple)
    source: str = "unknown"
    confidence: str = "low"

    def searchable_strings(self) -> set[str]:
        """Return normalized aliases used by the structured site matcher."""
        values = {
            value
            for value in (
                self.raw,
                self.province,
                self.city,
                self.customer,
                self.qualifier,
                *self.aliases,
            )
            if value
        }

        if self.city and self.customer:
            values.add(f"{self.city}{self.customer}")
            values.add(f"{self.city.removesuffix('市')}{self.customer}")

        if self.province and self.city and self.customer:
            values.add(f"{self.province}{self.city}{self.customer}")

        return {
            normalized
            for value in values
            if (normalized := _norm_customer(value))
        }


def _parse_test_site(raw: str) -> NormalizedSite:
    """Parse the formal Jira testSite format.

    Example:
        G广东省珠海市 - J嘉立创（先进电子）
    """
    raw = _text(raw)
    if not raw:
        return NormalizedSite(raw=None)

    left, separator, right = raw.partition(" - ")
    if not separator:
        left, separator, right = raw.partition("-")

    left = _remove_leading_internal_code(_strip_wrappers(left))
    right = _remove_leading_internal_code(right.strip().strip('*').strip())

    province: str | None = None
    city: str | None = None

    province_match = re.search(r"([^省]+省)", left)
    if province_match:
        province = province_match.group(1)

    city_matches = re.findall(r"([^省市]+市)", left)
    if city_matches:
        city = city_matches[-1]
    elif left:
        # Some records are less structured. Keep the left side instead of
        # inventing a city that is not actually present in the source data.
        city = left

    qualifier: str | None = None
    customer: str | None = right or None
    if customer:
        qualifier_match = re.search(r"[（(]([^）)]+)[）)]", customer)
        if qualifier_match:
            qualifier = qualifier_match.group(1).strip()
            customer = customer[: qualifier_match.start()].strip()

    aliases: set[str] = set()
    if customer:
        aliases.add(customer)
    if qualifier:
        aliases.add(qualifier)
        if customer:
            aliases.add(f"{customer}{qualifier}")
    if city and customer:
        aliases.add(f"{city}{customer}")
        aliases.add(f"{city.removesuffix('市')}{customer}")
    if province and city and customer:
        aliases.add(f"{province}{city}{customer}")

    return NormalizedSite(
        raw=raw,
        province=province,
        city=city,
        customer=customer,
        qualifier=qualifier,
        aliases=tuple(sorted(aliases)),
        source="basicDetails.testSite",
        confidence="high",
    )


def _parse_description_site(description: str) -> NormalizedSite:
    """Conservatively parse an explicitly labelled site from description.

    This fallback is used only when ``basicDetails.testSite`` is empty. The full
    captured value is retained as the raw source value. We infer a city only from
    a controlled list of obvious city prefixes; no fuzzy correction is performed.
    """
    description = _text(description)
    if not description:
        return NormalizedSite(raw=None)

    match = SITE_LABEL_RE.search(description)
    if not match:
        return NormalizedSite(raw=None)

    raw = _strip_wrappers(match.group(1))
    if not raw:
        return NormalizedSite(raw=None)

    city: str | None = None
    customer = raw

    for prefix in KNOWN_CITY_PREFIXES:
        if not raw.startswith(prefix) or len(raw) <= len(prefix):
            continue

        city = (
            prefix
            if prefix in DIRECT_ADMIN_CITIES
            else f"{prefix}市"
        )
        customer = raw[len(prefix) :].lstrip("市 -—")
        break

    aliases = {raw}
    if customer:
        aliases.add(customer)
    if city and customer:
        aliases.add(f"{city.removesuffix('市')}{customer}")

    return NormalizedSite(
        raw=raw,
        city=city,
        customer=customer or raw,
        aliases=tuple(sorted(aliases)),
        source="description",
        confidence="medium",
    )


def _parse_site_query(query: str) -> tuple[str | None, str | None, str]:
    """Split a natural-language site query into optional city and customer parts."""
    normalized_query = _norm_customer(_strip_wrappers(query))

    for city in KNOWN_CITY_PREFIXES:
        normalized_city = _norm_geo(city)
        if not normalized_query.startswith(normalized_city):
            continue
        if len(normalized_query) <= len(normalized_city):
            continue

        customer = normalized_query[len(normalized_city) :]
        if customer.startswith("市"):
            customer = customer[1:]
        return city, customer, normalized_query

    return None, normalized_query, normalized_query


def _site_matches(site: NormalizedSite, requested: list[str]) -> bool:
    """Match natural-language site constraints against a canonical site record."""
    requested = _clean_values(requested)
    if not requested:
        return True
    if not site.raw:
        return False

    searchable = site.searchable_strings()
    raw_normalized = _norm_customer(site.raw)
    # Province/city alone may describe thousands of sites. They can help split a
    # query, but must not by themselves satisfy a customer-site request such as
    # "广东省深圳市鹏炬".
    broad_geo_aliases = {
        value
        for value in (
            _norm_customer(site.province or ""),
            _norm_customer(site.city or ""),
        )
        if value
    }
    specific_aliases = searchable - broad_geo_aliases
    site_city = _norm_geo(site.city or "")
    site_customer = _norm_customer(site.customer or "")

    for query in requested:
        city, customer, whole = _parse_site_query(query)

        if city:
            if site_city and site_city != _norm_geo(city):
                continue

            if customer and (
                customer in site_customer
                or any(customer in value for value in searchable)
            ):
                return True
            continue

        if whole in raw_normalized:
            return True

        # Alias matching supports formal/customer aliases such as "嘉立创" and
        # "先进电子" without requiring them to be contiguous in the raw code.
        if any(
            whole in value or value in whole
            for value in specific_aliases
            if value
        ):
            return True

    return False


def _parse_datetime(
    value: str | None,
    field_name: str,
    *,
    end_of_day: bool = False,
) -> datetime | None:
    if not value:
        return None

    text = value.strip()
    date_only = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", text))
    normalized = text.replace("Z", "+00:00")

    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        parsed = None

    if parsed is None:
        for date_format in (
            "%Y-%m-%d",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%dT%H:%M",
            "%Y-%m-%dT%H:%M:%S",
        ):
            try:
                parsed = datetime.strptime(text, date_format)
                break
            except ValueError:
                continue

    if parsed is None:
        raise ValueError(
            f"{field_name} has an invalid datetime value: {value!r}. "
            "Use YYYY-MM-DD or an ISO-like datetime."
        )

    if parsed.tzinfo is not None:
        parsed = parsed.replace(tzinfo=None)

    if end_of_day and date_only:
        parsed = datetime.combine(parsed.date(), datetime_time.max)

    return parsed


def _parse_issue_datetime(value: Any) -> datetime | None:
    text = _text(value)
    if not text:
        return None

    try:
        return _parse_datetime(text, "issue time")
    except ValueError:
        return None


def _scalar_exact_match(actual: Any, requested: list[str]) -> bool:
    requested = _clean_values(requested)
    if not requested:
        return True

    actual_folded = _casefold(actual)
    return any(actual_folded == value.casefold() for value in requested)


def _multivalue_exact_match(actual: Any, requested: list[str]) -> bool:
    requested = _clean_values(requested)
    if not requested:
        return True

    actual_values = {_casefold(item) for item in _as_text_list(actual)}
    return any(value.casefold() in actual_values for value in requested)


def _comments_text(issue: dict[str, Any]) -> str:
    comments = issue.get("comments") or []
    parts: list[str] = []

    if not isinstance(comments, list):
        return ""

    for comment in comments:
        if isinstance(comment, str):
            body = comment
        elif isinstance(comment, dict):
            body = (
                comment.get("body")
                or comment.get("content")
                or comment.get("text")
                or ""
            )
        else:
            body = ""

        if _text(body):
            parts.append(_text(body))

    return "\n".join(parts)


def _within_range(
    actual_value: Any,
    lower: datetime | None,
    upper: datetime | None,
) -> bool:
    if lower is None and upper is None:
        return True

    actual = _parse_issue_datetime(actual_value)
    if actual is None:
        return False
    if lower is not None and actual < lower:
        return False
    if upper is not None and actual > upper:
        return False
    return True


class JiraRepository:
    """Load Jira source data and provide normalized deterministic filtering."""

    def __init__(self, path: Path) -> None:
        self.path = path.expanduser().resolve()
        self.issues = self._load()

        self._issue_by_key: dict[str, dict[str, Any]] = {}
        self._issue_by_document_id: dict[str, dict[str, Any]] = {}
        self._document_by_id: dict[str, Document] = {}
        self._document_by_key: dict[str, Document] = {}
        self._site_by_document_id: dict[str, NormalizedSite] = {}
        self._known_site_aliases: dict[str, str] = {}
        self.documents: list[Document] = []

        for source_index, issue in enumerate(self.issues):
            issue_key = _text(issue.get("issueKey"))
            document_id = f"jira-row-{source_index}"
            basic = (
                issue.get("basicDetails")
                if isinstance(issue.get("basicDetails"), dict)
                else {}
            )
            summary = _text(basic.get("summary"))
            description = _text(issue.get("description"))

            normalized_site = _parse_test_site(_text(basic.get("testSite")))
            if not normalized_site.raw:
                normalized_site = _parse_description_site(description)

            semantic_text = f"标题：{summary}\n描述：{description}".strip()
            document = Document(
                id=document_id,
                page_content=semantic_text,
                metadata={
                    "documentId": document_id,
                    "sourceIndex": source_index,
                    "issueKey": issue_key,
                    "summary": summary,
                    "normalizedSiteRaw": normalized_site.raw,
                    "normalizedSiteSource": normalized_site.source,
                },
            )

            self.documents.append(document)
            self._issue_by_document_id[document_id] = issue
            self._document_by_id[document_id] = document
            self._site_by_document_id[document_id] = normalized_site

            if issue_key:
                self._issue_by_key[issue_key] = issue
                self._document_by_key[issue_key] = document

            self._register_site_aliases(normalized_site)


    def _register_site_aliases(self, site: NormalizedSite) -> None:
        """Register conservative aliases while preserving the user's filter breadth."""
        if not site.raw:
            return

        canonical = site.customer or site.raw
        if site.city and site.customer:
            canonical = f"{site.city.removesuffix('市')}{site.customer}"

        values: list[tuple[str, str]] = []
        if site.customer:
            values.append((site.customer, canonical))
        for alias in site.aliases:
            if alias:
                values.append((alias, canonical))
        if site.city and site.customer:
            short_city = site.city.removesuffix('市')
            values.extend(
                [
                    (f"{short_city}{site.customer}", canonical),
                    (f"{site.city}{site.customer}", canonical),
                ]
            )

        for alias, filter_value in values:
            normalized = _norm_customer(alias)
            if normalized:
                self._known_site_aliases.setdefault(normalized, filter_value)

    def resolve_site_filter_value(self, user_query: str) -> str | None:
        """Resolve a simple user expression to a known Jira site alias.

        This is intentionally conservative. It handles bare site names and common
        field wrappers such as ``现场：金博轩`` or ``金博轩相关``. Complex semantic
        queries are left to the planner/retrieval pipeline.
        """
        text = _strip_wrappers(_text(user_query))
        if not text:
            return None

        text = re.sub(r"^(?:测试)?现场\s*[:：=]?\s*", "", text)
        for wrapper in (
            '帮我把',
            '帮我',
            '相关的',
            '相关',
            '过滤出来',
            '筛出来',
            '过滤',
            '筛选',
            'jira',
            'Jira',
            '工单',
            '的',
        ):
            text = text.replace(wrapper, '')
        normalized = _norm_customer(text)
        if not normalized:
            return None
        direct = self._known_site_aliases.get(normalized)
        if direct:
            return direct

        # A follow-up is normally a full sentence rather than a bare site name.
        # Resolve the longest known site alias contained in it; city/province-only
        # values are not registered, so they cannot broaden the request.
        matches = [
            (len(alias), filter_value)
            for alias, filter_value in self._known_site_aliases.items()
            if alias and alias in normalized
        ]
        if not matches:
            return None
        longest = max(length for length, _ in matches)
        resolved = {
            filter_value
            for length, filter_value in matches
            if length == longest
        }
        return next(iter(resolved)) if len(resolved) == 1 else None

    def _load(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            raise FileNotFoundError(
                f"Jira JSON file does not exist: {self.path}"
            )

        raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, list):
            issues = raw
        elif isinstance(raw, dict) and isinstance(raw.get("issues"), list):
            issues = raw["issues"]
        else:
            raise ValueError(
                "Jira JSON root must be a list or an object containing an issues list"
            )

        if any(not isinstance(issue, dict) for issue in issues):
            raise ValueError("Every Jira issue must be a JSON object")

        return issues

    @property
    def source_count(self) -> int:
        return len(self.issues)

    def issue_for_document_id(self, document_id: str) -> dict[str, Any]:
        return self._issue_by_document_id[document_id]

    def issue_for_key(self, issue_key: str) -> dict[str, Any]:
        try:
            return self._issue_by_key[issue_key]
        except KeyError as exc:
            raise KeyError(issue_key) from exc

    def document_for_id(self, document_id: str) -> Document:
        return self._document_by_id[document_id]

    def document_for_key(self, issue_key: str) -> Document:
        return self._document_by_key[issue_key]

    def documents_for_keys(self, issue_keys: list[str]) -> list[Document]:
        return [
            self._document_by_key[key]
            for key in issue_keys
            if key in self._document_by_key
        ]

    def raw_issue_for_document(self, doc: Document) -> dict[str, Any]:
        document_id = str(doc.metadata.get("documentId", doc.id or ""))
        return self.issue_for_document_id(document_id)

    def normalized_site_for_document(self, doc: Document) -> NormalizedSite:
        document_id = str(doc.metadata.get("documentId", doc.id or ""))
        return self._site_by_document_id[document_id]

    def compact_issue(
        self,
        issue_key: str,
        *,
        include_comments: bool = False,
    ) -> dict[str, Any]:
        """Return one issue body for temporary Runtime injection."""
        issue = self.issue_for_key(issue_key)
        basic = (
            issue.get("basicDetails")
            if isinstance(issue.get("basicDetails"), dict)
            else {}
        )
        personnel = (
            issue.get("personnel")
            if isinstance(issue.get("personnel"), dict)
            else {}
        )
        tracking = (
            issue.get("timeTracking")
            if isinstance(issue.get("timeTracking"), dict)
            else {}
        )

        result: dict[str, Any] = {
            "issueKey": issue_key,
            "basicDetails": basic,
            "description": issue.get("description"),
            "personnel": personnel,
            "timeTracking": tracking,
        }
        if include_comments:
            result["comments"] = issue.get("comments", [])

        return result

    @traceable(name="jira.structured_filter", run_type="retriever")
    def filter_documents(
        self,
        filters: StructuredFilters,
        source_documents: list[Document] | None = None,
    ) -> list[Document]:
        """Apply deterministic structured filters to a selected search universe."""
        base_documents = (
            source_documents
            if source_documents is not None
            else self.documents
        )

        created_from = _parse_datetime(filters.createdFrom, "createdFrom")
        created_to = _parse_datetime(
            filters.createdTo,
            "createdTo",
            end_of_day=True,
        )
        updated_from = _parse_datetime(filters.updatedFrom, "updatedFrom")
        updated_to = _parse_datetime(
            filters.updatedTo,
            "updatedTo",
            end_of_day=True,
        )
        last_viewed_from = _parse_datetime(
            filters.lastViewedFrom,
            "lastViewedFrom",
        )
        last_viewed_to = _parse_datetime(
            filters.lastViewedTo,
            "lastViewedTo",
            end_of_day=True,
        )

        for name, lower, upper in (
            ("created", created_from, created_to),
            ("updated", updated_from, updated_to),
            ("lastViewed", last_viewed_from, last_viewed_to),
        ):
            if lower is not None and upper is not None and lower > upper:
                raise ValueError(
                    f"{name} lower bound cannot be later than upper bound"
                )

        result: list[Document] = []
        comment_query = _casefold(filters.comments)

        for doc in base_documents:
            issue = self.raw_issue_for_document(doc)
            basic = (
                issue.get("basicDetails")
                if isinstance(issue.get("basicDetails"), dict)
                else {}
            )
            personnel = (
                issue.get("personnel")
                if isinstance(issue.get("personnel"), dict)
                else {}
            )
            tracking = (
                issue.get("timeTracking")
                if isinstance(issue.get("timeTracking"), dict)
                else {}
            )

            if not _scalar_exact_match(issue.get("issueKey"), filters.issueKey):
                continue
            if not _scalar_exact_match(basic.get("issueType"), filters.issueType):
                continue
            if not _scalar_exact_match(basic.get("status"), filters.status):
                continue
            if not _scalar_exact_match(basic.get("priority"), filters.priority):
                continue
            if not _scalar_exact_match(
                basic.get("resolution"),
                filters.resolution,
            ):
                continue
            if not _multivalue_exact_match(
                basic.get("products"),
                filters.products,
            ):
                continue
            if not _multivalue_exact_match(
                basic.get("labels"),
                filters.labels,
            ):
                continue
            if not _multivalue_exact_match(
                basic.get("fixVersions"),
                filters.fixVersions,
            ):
                continue
            if not _site_matches(
                self.normalized_site_for_document(doc),
                filters.testSite,
            ):
                continue
            if not _scalar_exact_match(
                basic.get("deviceModel"),
                filters.deviceModel,
            ):
                continue
            if not _scalar_exact_match(
                personnel.get("assignee"),
                filters.assignee,
            ):
                continue
            if not _scalar_exact_match(
                personnel.get("reporter"),
                filters.reporter,
            ):
                continue
            if not _scalar_exact_match(
                personnel.get("creator"),
                filters.creator,
            ):
                continue
            if not _within_range(
                tracking.get("created"),
                created_from,
                created_to,
            ):
                continue
            if not _within_range(
                tracking.get("updated"),
                updated_from,
                updated_to,
            ):
                continue
            if not _within_range(
                tracking.get("lastViewed"),
                last_viewed_from,
                last_viewed_to,
            ):
                continue
            if (
                comment_query
                and comment_query not in _comments_text(issue).casefold()
            ):
                continue

            result.append(doc)

        return result
