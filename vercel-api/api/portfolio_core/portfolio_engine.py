"""AlphaConsole portfolio facts engine: public sources in, private result out.

Do not route operator_ask.ask/ticker_facts.collect results into this module.
Input accepts identifiers only, not account IDs, quantities, costs or notes.
The selected identifiers themselves are personal: never publish/cache the result
in a shared artifact or send it to an external model. No IO occurs here.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timezone
import hashlib
import json
import re
import sys
import threading
import unicodedata

from .portfolio_evidence import project_portfolio_evidence
from .portfolio_ai_public import project_public_ai_review, validated_contract_sources
from .portfolio_public_sources import (
    PUBLIC_SOURCE_FILES,
    _temporary_public_text_cache,
    project_public_sources,
    project_public_source_coverage,
    project_public_business_overviews,
    safe_public_text,
)
from .portfolio_prices import project_portfolio_prices
from .portfolio_market_context import project_market_context, index_filing_market_context, index_public_news_names
from .portfolio_source_matches import attach_source_matches
from .portfolio_event_lineage import attach_event_lineage
from .portfolio_contract_facts import attach_contract_facts, index_contract_events, select_contract_events
from .portfolio_company_names import add_public_company_names, public_news_name_catalog
from .portfolio_contract_termination import attach_contract_terminations
from .portfolio_capture_archive import retain_captured_documents
from .portfolio_filing_excerpts import index_filing_excerpts, attach_parent_relationships
from .portfolio_business_roles import index_business_roles, attach_business_relationships
from .portfolio_sec_relationships import index_sec_relationships, attach_sec_relationships
from .portfolio_annual_customer_tables import (
    attach_annual_customer_table_relationships,
    index_annual_customer_table_captures,
)
from .portfolio_prepared_business import (
    BUSINESS_SOURCE_FILES as _BUSINESS_SOURCE_FILES,
    SCHEMA as _PREPARED_BUSINESS_SCHEMA,
    MATCHER_VERSION as _PREPARED_MATCHER_VERSION,
    artifact_sha256 as prepared_business_index_sha256,
    checked_business_index,
    implementation_sha256 as _prepared_implementation_sha256,
    publisher_receipt_for as prepared_business_publisher_receipt,
    identity_catalog as _business_identity_catalog,
    compatible_catalog_revision as _compatible_business_revision,
    pack_base_projection,
    checked_base_projection,
    checked_news_index,
    pack_news_index,
    ARTIFACT_MAX_BYTES as _PREPARED_ARTIFACT_MAX_BYTES,
)
from .portfolio_business_incremental import BusinessRowMemo
from . import portfolio_listed_ownership as listed_ownership


MAX_SYMBOLS = 30  # Analysis window, not a limit on a member's stored holdings.
MAX_RESPONSE_DOCUMENTS = 60
MAX_AUTOMATIC_EVIDENCE_CANDIDATES = 40
MAX_AUTOMATIC_EVIDENCE_RELATIONSHIPS = 20
MAX_AUTOMATIC_EVIDENCE_SOURCES = 40
MAX_AUTOMATIC_EVIDENCE_CORRECTIONS = 20
_TICKER = {"KR": re.compile(r"[0-9]{6}\Z"),
           "US": re.compile(r"[A-Z][A-Z0-9]{0,9}(?:[.-][A-Z0-9]{1,2})?\Z")}
_PUBLIC_BUNDLE_REVISION = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_AUTOMATIC_EVIDENCE_FILE = "member_map_auto_evidence.json"
_AUTOMATIC_EVIDENCE_SCOPE = "published-automatic-evidence-catalog"
_PREPARED_STATUSES = frozenset({"accepted", "fallback_unbounded", "fallback_rejected",
                                "fallback_missing", "reuse_cached"})


def _log_prepared_status(status):
    """Emit fixed public-index diagnostics through the endpoint's stderr path."""
    try:
        if status in _PREPARED_STATUSES:
            print(f"portfolio_prepared_business status={status}", file=sys.stderr)
    except Exception:
        pass


class _ProjectedPublicIndexCache:
    """One public bundle only; never stores a caller selection or result."""

    def __init__(self):
        self._lock = threading.Lock()
        self._revision = None
        self._index = None
        self._index_day = None
        self._business_revision = None
        self._business_index = None
        self._base_revision = None
        self._base_template = None
        self._news_revision = None
        self._news_index = None
        self._contract_revision = None
        self._contract_index = None
        self._row_memo = BusinessRowMemo()

    @staticmethod
    def _build(public_documents, _reuse_business=None, _base_companies=None, _reuse_news=None,
               _reuse_contracts=None):
        projected = project_public_sources(public_documents,
            **({"_base_companies": _base_companies} if _base_companies is not None else {}))
        # Projection owns the company/list containers; validated base values
        # stay read-only and selected response values are copied below.
        catalog, archive = retain_captured_documents(public_documents.get(_AUTOMATIC_EVIDENCE_FILE),
            add_public_company_names(public_documents, projected["companies"], _owned_catalog=True),
            _owned_catalog=True)
        by_id = {row["id"]: row for row in catalog}
        auto_evidence = public_documents.get(_AUTOMATIC_EVIDENCE_FILE)
        annual_captures = auto_evidence.get("annual_customer_tables", []) if type(auto_evidence) is dict else []
        try:
            annual_customer_tables = index_annual_customer_table_captures(
                annual_captures, company_catalog=list(by_id.values())
            )
        except (TypeError, ValueError, UnicodeError):
            # The strict evidence projector independently rejects malformed
            # public artifacts; do not fail unrelated portfolio source joins.
            annual_customer_tables = {
                "relations": [], "by_company": [], "sources": [], "holds": [],
                "coverage": {"input": 0, "captures_accepted": 0, "captures_rejected": 1,
                             "customer_cells_examined": 0, "candidate_names": 0,
                             "relationships": 0, "identity_holds": 0,
                             "rejection_reasons": {"capture-rejected": 1}},
            }
        try:
            sec_relationships = index_sec_relationships(
                auto_evidence.get("sec_filing_excerpts", []) if type(auto_evidence) is dict else [],
                list(by_id.values()))
        except (TypeError, ValueError, UnicodeError):
            sec_relationships = index_sec_relationships([], list(by_id.values()))
            sec_relationships["coverage"]["rejection_reasons"] = {"capture-rejected": 1}
        return {
            "by_id": by_id,
            "coverage": projected["coverage"],
            "capture_archive": archive,
            # Localized search/report names are mention hints only. Never add
            # them to the legal-name catalog used for contract-party matching.
            "news_names": (_reuse_news(public_documents, by_id) if _reuse_news is not None
                else index_public_news_names(public_news_name_catalog(public_documents, list(by_id.values())))),
            "business_materials": (_reuse_business(public_documents, by_id)
                if _reuse_business is not None else _business_material_index(public_documents, by_id)),
            "contract_events": (_reuse_contracts(public_documents, by_id) if _reuse_contracts is not None
                else index_contract_events(auto_evidence, list(by_id.values()))),
            "filing_excerpts": index_filing_excerpts(public_documents.get(_AUTOMATIC_EVIDENCE_FILE), list(by_id.values())),
            "annual_customer_tables": annual_customer_tables,
            "sec_relationships": sec_relationships,
            "listed_ownership": listed_ownership.index_listed_ownership(
                public_documents.get(listed_ownership.FILENAME), by_id),
        }

    def _business(self, documents, by_id, prepared_business_index=None, publisher_receipt=None):
        # Called under the existing public-index lock, never with a selection.
        revision = _business_index_revision(documents, by_id)
        if revision is None:
            _log_prepared_status("fallback_unbounded")
            return _business_material_index(documents, by_id, _memo=self._row_memo)
        try:
            cache_key = (revision, date.today().isoformat(), _prepared_implementation_sha256())
        except OSError:
            return _business_material_index(documents, by_id, _memo=self._row_memo)
        if self._business_index is not None and self._business_revision == cache_key:
            # This index was already built/receipt-checked for these exact
            # matcher inputs and UTC day. A new filing need not recheck it.
            _log_prepared_status("reuse_cached")
            return self._business_index
        prepared = checked_business_index(
            prepared_business_index, publisher_receipt, revision, documents, by_id
        ) if prepared_business_index is not None else None
        if prepared is None and prepared_business_index is not None:
            compatible = _compatible_business_revision(
                prepared_business_index, documents, by_id, _business_index_revision
            )
            if compatible is not None:
                prepared = checked_business_index(
                    prepared_business_index, publisher_receipt, compatible, documents, by_id
                )
        if prepared is not None:
            _log_prepared_status("accepted")
            self._business_index = prepared
            self._business_revision = cache_key
            return prepared
        if self._business_index is None or self._business_revision != cache_key:
            if prepared_business_index is not None:
                _log_prepared_status("fallback_rejected")
            built = _business_material_index(documents, by_id, _memo=self._row_memo)
            self._business_index = built
            self._business_revision = cache_key
        else:
            _log_prepared_status("reuse_cached")
        return self._business_index

    def _base(self, artifact, receipt, revision):
        if revision is None:
            return None, None
        try:
            key = (revision, datetime.now(timezone.utc).date().isoformat(),
                   _prepared_implementation_sha256())
        except OSError:
            return None, "fallback"
        if self._base_template is not None and self._base_revision == key:
            return self._base_template, "reuse_cached"
        base = checked_base_projection(artifact, receipt, revision)
        if base is not None:
            self._base_template, self._base_revision = base, key
        return base, "accepted" if base is not None else "fallback"

    def _news(self, documents, by_id, base_revision, artifact=None, receipt=None):
        # News aliases use base-source names and this exact identity catalog,
        # never filings, financial values, caller selections or member state.
        revision = (_revision([base_revision, datetime.now(timezone.utc).date().isoformat(),
                               _business_identity_catalog(by_id)])
                    if base_revision is not None else None)
        if revision is None or self._news_index is None or self._news_revision != revision:
            index = checked_news_index(artifact, receipt, base_revision, by_id)
            if base_revision is not None:
                try:
                    print("portfolio_prepared_news status=" + ("accepted" if index is not None else "fallback"), file=sys.stderr)
                except Exception:
                    pass
            if index is None:
                index = index_public_news_names(public_news_name_catalog(documents, list(by_id.values())))
            if revision is not None:
                self._news_index, self._news_revision = index, revision
            return index
        return self._news_index

    def _contracts(self, documents, by_id):
        # Called under the public-index lock. Bind the exact source rows and
        # public catalog used by the matcher, including document order/metadata
        # and all alias owners. Financial facts and member selections are not
        # inputs. One latest index only, with no response or selection cache.
        revision = _contract_index_revision(documents, by_id)
        if revision is not None and self._contract_index is not None and self._contract_revision == revision:
            return self._contract_index
        index = index_contract_events(documents.get(_AUTOMATIC_EVIDENCE_FILE), list(by_id.values()))
        self._contract_revision = revision
        self._contract_index = index if revision is not None else None
        return index

    def get(self, public_documents, revision, *, prepared_business_index=None,
            publisher_receipt=None, prepared_business_fetcher=None, base_source_revision=None):
        if revision is None:
            with _temporary_public_text_cache():
                return self._build(public_documents)
        if type(revision) is not str or not _PUBLIC_BUNDLE_REVISION.fullmatch(revision):
            raise ValueError("invalid-public-bundle-revision")
        with self._lock:
            filing_day = date.today().isoformat()
            index_day = (filing_day, datetime.now(timezone.utc).date().isoformat())
            if revision != self._revision or self._index is None or index_day != self._index_day:
                if self._index_day is not None and index_day != self._index_day:
                    # Revalidate for local filing and UTC publisher-day boundaries.
                    self._base_revision = None
                    self._base_template = None
                # A cold revision reads the public pair once across concurrent requests.
                if prepared_business_fetcher is not None:
                    prepared_business_index, publisher_receipt = prepared_business_fetcher()
                with _temporary_public_text_cache(filing_day=filing_day):
                    base, base_status = self._base(
                        prepared_business_index, publisher_receipt, base_source_revision)
                    if base_status is not None:
                        try:
                            print("portfolio_prepared_projection status=" + base_status, file=sys.stderr)
                        except Exception:
                            pass
                    # Templates retain only validated public data. Builders own
                    # all mutable containers; nested facts/headers are read-only
                    # here and selected responses keep their existing deepcopy.
                    owned_base = ([{**row, "facts": list(row["facts"]),
                                    "documents": list(row["documents"])} for row in base]
                                  if base is not None else None)
                    self._index = self._build(
                        public_documents,
                        lambda documents, by_id: self._business(
                            documents, by_id, prepared_business_index, publisher_receipt
                        ),
                        _base_companies=owned_base,
                        _reuse_news=lambda documents, by_id: self._news(
                            documents, by_id, base_source_revision, prepared_business_index, publisher_receipt),
                        _reuse_contracts=self._contracts,
                    )
                self._revision = revision
                self._index_day = index_day
            return self._index

    def clear(self):
        with self._lock:
            self._revision = None
            self._index = None
            self._index_day = None
            self._business_revision = None
            self._business_index = None
            self._base_revision = None
            self._base_template = None
            self._news_revision = None
            self._news_index = None
            self._contract_revision = None
            self._contract_index = None
            self._row_memo.clear()


_PROJECTED_PUBLIC_INDEX = _ProjectedPublicIndexCache()


def prepare_public_index(public_documents, revision, *, prepared_business_index=None,
                         publisher_receipt=None, prepared_business_fetcher=None,
                         base_source_revision=None):
    """Prepare only public facts after caller validation; no member data enters.

    The same cache is consumed by analyze_portfolio. The existing trusted
    publisher emits the receipt after its artifact. If either is unavailable,
    the existing source computation runs.
    """
    return _PROJECTED_PUBLIC_INDEX.get(
        public_documents, revision, prepared_business_index=prepared_business_index,
        publisher_receipt=publisher_receipt, prepared_business_fetcher=prepared_business_fetcher,
        base_source_revision=base_source_revision,
    )


def build_prepared_business_index(public_documents):
    """Offline public-only builder; existing source review remains authoritative."""
    business_documents = {name: public_documents[name] for name in _BUSINESS_SOURCE_FILES
                          if name in public_documents}
    with _temporary_public_text_cache():
        projected = project_public_sources(business_documents)
        catalog = add_public_company_names(business_documents, projected["companies"], _owned_catalog=True)
        by_id = {row["id"]: row for row in catalog}
        utc_day = datetime.now(timezone.utc).date().isoformat()
        source_revision = _business_index_revision(business_documents, by_id, utc_day=utc_day)
        if source_revision is None:
            raise ValueError("unbounded-business-index-input")
        news = index_public_news_names(public_news_name_catalog(business_documents, catalog))
        artifact = {"schema": _PREPARED_BUSINESS_SCHEMA,
                "matcher_version": _PREPARED_MATCHER_VERSION,
                "implementation_sha256": _prepared_implementation_sha256(),
                "utc_day": utc_day,
                "source_revision": source_revision,
                "catalog": _business_identity_catalog(by_id),
                "base_projection": pack_base_projection(business_documents),
                "news_names": pack_news_index(news),
                "index": _business_material_index(business_documents, by_id)}
        if artifact["news_names"] is not None and len(json.dumps(
                artifact, sort_keys=True, ensure_ascii=True, separators=(",", ":"),
                allow_nan=False).encode("utf-8")) > _PREPARED_ARTIFACT_MAX_BYTES:
            # The optional speedup must not evict the existing prepared base.
            artifact.pop("news_names")
        return artifact


def _contract_index_revision(documents, by_id):
    """Bound only public inputs consumed by contract/lineage/notice indexing."""
    try:
        if len(by_id) > 50000:
            return None
        artifact = documents.get(_AUTOMATIC_EVIDENCE_FILE)
        if artifact is not None and type(artifact) is not dict:
            return None
        sources = {key: artifact[key] for key in
                   ("contract_facts", "documentFamilies", "contract_terminations")
                   if artifact is not None and key in artifact}
        # The underlying projectors reject oversized/malformed row collections.
        # Do not spend extra hashing work or reuse a prior result on those paths.
        if any(type(rows) is not list or len(rows) > 1000 for rows in sources.values()):
            return None
        catalog, document_count = [], 0
        for row in by_id.values():
            public = {key: row[key] for key in ("id", "name", "source_names") if key in row}
            # The matcher collects documents only for exact KR issuers; all
            # markets still participate in lineage's name-ambiguity checks.
            if re.fullmatch(r"KR:[0-9]{6}", row["id"]):
                public["documents"] = row.get("documents", [])
                document_count += len(public["documents"])
            if document_count > 500000:
                return None
            catalog.append(public)
        return _revision([datetime.now(timezone.utc).date().isoformat(), sources, catalog])
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return None


def _business_index_revision(documents, by_id, *, utc_day=None):
    """Fingerprint only business-matcher inputs; failures keep the old path.

    Financial values, macro/news/AI output and caller selections are not inputs
    to these matchers. Full source projection and all other joins still run.
    The UTC day preserves the reported-role future-filing validation boundary.
    """
    try:
        if len(by_id) > 50000:
            return None  # Bound optimization work, never truncate analysis.
        overview = documents.get("kr_business_overview_public.json")
        if overview is not None:
            rows, meta = overview["rows"], overview["_meta"]
            if type(rows) is not dict or type(meta) is not dict or len(rows) > 5000:
                return None
            overview = {"_meta": {k: meta.get(k) for k in ("generated_at", "count")},
                "rows": {ticker: {k: row.get(k) for k in
                    ("name", "text", "chars", "fiscal_year", "filed_at", "report", "url", "truncated")}
                    for ticker, row in rows.items()}}
        declarations = documents.get("universe_search.json", {}).get("stocks", [])
        declarations = list(declarations.values()) if type(declarations) is dict else declarations
        if type(declarations) is not list or len(declarations) > 50000:
            return None
        identities = [{k: row.get(k) for k in ("id", "market", "name", "source_names")}
                      for row in by_id.values()]
        names = [[row.get(k) for k in ("market", "ticker", "name", "name_ko")]
                 for row in declarations]
        return _revision([utc_day or datetime.now(timezone.utc).date().isoformat(),
                          overview, identities, names])
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return None


def _name_key(value):
    return " ".join(unicodedata.normalize("NFKC", value).lower().split())


def _public_name_trie(documents, by_id):
    """Same exact-name/ambiguity boundary as build-source-filter.cjs.

    Only declared company-market names are aliases. Search keywords, symbols,
    funds and a caller's selected stocks never enter this shared public index.
    """
    aliases = {}
    universe = documents.get("universe_search.json", {})
    rows = universe.get("stocks", [])
    rows = rows.values() if isinstance(rows, dict) else rows
    for row in rows:
        market = row.get("market")
        if market not in {"KR", "KONEX", "US"}:
            continue
        identifier = f"{'KR' if market == 'KONEX' else market}:{row.get('ticker')}"
        if identifier not in by_id:
            continue
        for raw in (row.get("name"), row.get("name_ko")):
            if safe_public_text(raw, 160) is None:
                continue
            alias = _name_key(raw)
            if len(alias) < 3 or not any(char.isalpha() for char in alias):
                continue
            aliases.setdefault(alias, set()).add(identifier)
    trie = {}
    for alias, identifiers in aliases.items():
        node = trie
        for char in alias:
            node = node.setdefault(char, {})
        node[""] = sorted(identifiers)
    return trie


_KOREAN_PARTICLE = re.compile(
    r"(?:에서|에게|으로|은|는|이|가|을|를|의|와|과|에|께|로|도|만|측)"
    r"(?=$|[\s,.;:!?()\[\]{}'\"·/])"
)
_PRODUCT_NAME_CONTEXT = re.compile(r"차종|모델명|제품명|상품명|브랜드명")


def _company_mentions(text, trie, issuer):
    text = _name_key(text)
    matches, ambiguous = set(), set()
    for start in range(len(text)):
        if start and text[start - 1].isalnum():
            continue
        node = trie
        for end in range(start, len(text)):
            node = node.get(text[end])
            if node is None:
                break
            identities = node.get("")
            if not identities or (end + 1 < len(text) and text[end + 1].isalnum()
                                  and not _KOREAN_PARTICLE.match(text, end + 1)):
                continue
            if len(identities) != 1:
                ambiguous.add(text[start:end + 1])
            elif identities[0] != issuer:
                # A product/model may share a translated issuer name. Check
                # its explicit naming sentence only after an exact alias hit.
                sentence_start = max(text.rfind(".", 0, start), text.rfind("!", 0, start), text.rfind("?", 0, start)) + 1
                if not _PRODUCT_NAME_CONTEXT.search(text[sentence_start:start]):
                    matches.add(identities[0])
    return sorted(matches), len(ambiguous)


def _business_material_index(documents, by_id, *, _memo=None):
    """Index the received public excerpt once per bundle, not once per member."""
    business = project_public_business_overviews(documents)
    if _memo is not None:
        _memo.prepare(documents, by_id, business)
    trie = _public_name_trie(documents, by_id) if business["rows"] else {}
    materials, index = {}, {}
    rejected_issuer, without_mentions, ambiguous_only = 0, 0, 0
    for row in business["rows"]:
        issuer = row["issuer_id"]
        if issuer not in by_id:
            rejected_issuer += 1
            continue
        mentions, ambiguous = (
            _memo.mentions(row, lambda: _company_mentions(row["text"], trie, issuer))
            if _memo is not None else _company_mentions(row["text"], trie, issuer))
        if not mentions:
            without_mentions += 1
            ambiguous_only += bool(ambiguous)
            continue
        source = {**row["source"], "artifact_observed_at": None}
        source["revision"] = _revision(source)
        # Keep the existing DART material protocol. Offsets explicitly describe
        # this published excerpt, not positions in the full filing document.
        suffix = _revision(["public-business-overview", issuer, mentions])[:8]
        identifier = f"event:dart:{source['receipt_no']}:0-{len(row['text'])}:{suffix}"
        material = {
            "stable_id": identifier, "kind": "co_mention_candidate", "verified_event": False,
            "participants": [{"id": issuer, "role": "document_issuer"},
                             *[{"id": key, "role": "mentioned_company"} for key in mentions]],
            "source": source,
            "evidence": {"anchor": "사업의 개요 · 공개 발췌문 내 위치", "char_start": 0,
                         "char_end": len(row["text"]), "excerpt": row["text"],
                         "published_excerpt_truncated": row["truncated"],
                         "fiscal_year": row["fiscal_year"]},
        }
        materials[identifier] = material
        for key in (issuer, *mentions):
            index.setdefault(key, []).append(identifier)
    coverage = {**business["coverage"], "indexed_materials": len(materials),
                "unknown_issuer": rejected_issuer, "no_unique_other_company_mention": without_mentions,
                "ambiguous_alias_only": ambiguous_only,
                "companies_with_materials": len(index)}
    return {"materials": materials, "by_company": index, "coverage": coverage,
            "market_context": (_memo.market_context(business) if _memo is not None
                               else index_filing_market_context(business)),
            "reported_roles": index_business_roles(business, list(by_id.values()))}


def _add_business_materials(projection, index, positions, by_id):
    """Only the identifier window is private; the cached source index is not."""
    selected = {f"{row['market']}:{row['ticker']}" for row in positions}
    identifiers = sorted({identifier for key in selected for identifier in index["by_company"].get(key, [])})
    if projection is None:
        if index["coverage"]["missing"]:
            return None
        companies = [{key: by_id[identifier][key] for key in ("id", "ticker", "market", "name")}
                     for identifier in sorted(selected & by_id.keys())]
        projection = {
            "schema": "portfolio-auto-evidence-v1", "status": "available" if companies else "empty",
            "companies": companies, "connected_companies": [], "sources": [], "relationships": [],
            "materials": [], "common_materials": [], "verified_events": [], "corrections": [],
            "coverage": {"requested": len(selected), "matched": len(companies)},
            "_meta": {"source_file": "kr_business_overview_public.json", "automatic_evidence": True,
                      "manual_review_provenance": False, "delivery": "private-response-only",
                      "shared_cache": False, "external_model_calls": 0,
                      "runtime_freshness": "not-automatically-reverified"},
        }
    else:
        projection = deepcopy(projection)
    existing = {row["stable_id"] for row in projection["materials"]}
    sources = {row["id"]: row for row in projection["sources"]}
    for identifier in identifiers:
        if identifier in existing:
            continue
        material = deepcopy(index["materials"][identifier])
        company_ids = sorted(selected & {row["id"] for row in material["participants"]})
        material["portfolio_company_ids"] = company_ids
        material["revision"] = _revision(material)
        projection["materials"].append(material)
        sources.setdefault(material["source"]["id"], material["source"])
        if len(company_ids) >= 2:
            common = {"stable_id": "common-material:" + identifier, "material_id": identifier,
                      "portfolio_company_ids": company_ids, "kind": "shared-source-material",
                      "verified_event": False}
            common["revision"] = _revision(common)
            projection["common_materials"].append(common)
    projection["sources"] = list(sources.values())
    if not index["coverage"]["missing"]:
        projection["coverage"]["business_overviews"] = deepcopy(index["coverage"])
        projection["coverage"]["co_mention_candidates"] = len(projection["materials"])
        projection["coverage"]["common_materials"] = len(projection["common_materials"])
    return projection


def _automatic_evidence_text_is_safe(projection):
    """Reapply the public text boundary before returning automatic excerpts."""
    for company in (*projection.get("companies", []), *projection.get("connected_companies", [])):
        if safe_public_text(company.get("name"), 300) is None:
            return False
    for source in projection.get("sources", []):
        report_name = source.get("report_name")
        if report_name is not None and safe_public_text(report_name, 300) is None:
            return False
    for relationship in projection.get("relationships", []):
        role = relationship.get("evidence", {}).get("role")
        if role is not None and safe_public_text(role, 200) is None:
            return False
        fields = relationship.get("evidence", {}).get("source_row", {}).get("fields", {})
        # Structured receipt/corp/date/percentage fields have strict typed gates;
        # running identifier digits through prose PII heuristics rejects real receipts.
        for key in ("corp_name", "nm", "inv_prm", "relate", "stock_knd"):
            value = fields.get(key)
            if value is not None and safe_public_text(value, 300) is None:
                return False
    for material in projection.get("materials", []):
        evidence = material.get("evidence", {})
        if (
            safe_public_text(evidence.get("anchor"), 100) is None
            or safe_public_text(evidence.get("excerpt"), 2000) is None
        ):
            return False
    return True


def _evidence_record_date(row):
    source = row.get("source", {})
    if type(source) is not dict:
        return ""
    value = source.get("as_of")
    if type(value) is not str:
        return ""
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return ""


def _date_ordered(rows):
    """Newest evidence first, with a stable identifier tie-break."""
    ordered = sorted(
        rows, key=lambda row: row.get("stable_id", row.get("id", ""))
    )
    ordered.sort(key=_evidence_record_date, reverse=True)
    return ordered


def _bound_automatic_evidence(projection):
    """Bound private-response records without claiming the projection is complete."""
    relationships = projection["relationships"]
    materials = projection["materials"]
    retained_relationships = _date_ordered(relationships)[
        :MAX_AUTOMATIC_EVIDENCE_RELATIONSHIPS
    ]
    material_limit = (
        MAX_AUTOMATIC_EVIDENCE_CANDIDATES - len(retained_relationships)
    )
    shared_ids = {row["material_id"] for row in projection["common_materials"]}
    ordered_materials = _date_ordered(materials)
    # Do not bury a source shared by selected stocks under a long tail of
    # single-stock filings. The returned view is still chronological.
    preferred_materials = [row for row in ordered_materials if row["stable_id"] in shared_ids]
    preferred_materials += [row for row in ordered_materials if row["stable_id"] not in shared_ids]
    retained_materials = _date_ordered(preferred_materials[:material_limit])
    retained_material_ids = {row["stable_id"] for row in retained_materials}

    common_by_material = {
        row["material_id"]: row for row in projection["common_materials"]
        if row["material_id"] in retained_material_ids
    }
    common_materials = [
        common_by_material[row["stable_id"]]
        for row in retained_materials
        if row["stable_id"] in common_by_material
    ]
    candidate_source_ids = {
        row["source"]["id"]
        for row in (*retained_relationships, *retained_materials)
    }
    selected_company_ids = {row["id"] for row in projection["companies"]}
    candidate_source_ids.update(
        row["source"]["id"] for row in projection["corrections"]
        if row["issuer"] in selected_company_ids
    )
    retained_sources = _date_ordered([
        row for row in projection["sources"] if row["id"] in candidate_source_ids
    ])[:MAX_AUTOMATIC_EVIDENCE_SOURCES]
    retained_source_ids = {row["id"] for row in retained_sources}
    retained_relationships = [
        row for row in retained_relationships
        if row["source"]["id"] in retained_source_ids
    ]
    retained_materials = [
        row for row in retained_materials
        if row["source"]["id"] in retained_source_ids
    ]
    retained_material_ids = {row["stable_id"] for row in retained_materials}
    common_materials = [
        common_by_material[row["stable_id"]]
        for row in retained_materials
        if row["stable_id"] in common_by_material
    ]
    retained_corrections = [
        row for row in _date_ordered(projection["corrections"])
        if row["source"]["id"] in retained_source_ids
    ][:MAX_AUTOMATIC_EVIDENCE_CORRECTIONS]

    bounded = deepcopy(projection)
    bounded["relationships"] = retained_relationships
    bounded["materials"] = retained_materials
    bounded["common_materials"] = common_materials
    bounded["corrections"] = retained_corrections
    bounded["sources"] = retained_sources
    response_records = {
        "candidate_limit": MAX_AUTOMATIC_EVIDENCE_CANDIDATES,
        "relationship_limit": MAX_AUTOMATIC_EVIDENCE_RELATIONSHIPS,
        "source_limit": MAX_AUTOMATIC_EVIDENCE_SOURCES,
        "correction_limit": MAX_AUTOMATIC_EVIDENCE_CORRECTIONS,
        "ordering": "selected-shared-materials-first-within-cap-then-source-as-of-descending-unknown-last-then-stable-id",
        "relationships": {
            "total": len(relationships),
            "returned": len(retained_relationships),
            "omitted": len(relationships) - len(retained_relationships),
            "truncated": len(retained_relationships) < len(relationships),
        },
        "materials": {
            "total": len(materials),
            "returned": len(retained_materials),
            "omitted": len(materials) - len(retained_materials),
            "truncated": len(retained_materials) < len(materials),
        },
        "common_materials": {
            "total": len(projection["common_materials"]),
            "returned": len(common_materials),
            "omitted": len(projection["common_materials"]) - len(common_materials),
            "truncated": len(common_materials) < len(projection["common_materials"]),
        },
        "corrections": {
            "total": len(projection["corrections"]),
            "returned": len(retained_corrections),
            "omitted": len(projection["corrections"]) - len(retained_corrections),
            "truncated": len(retained_corrections) < len(projection["corrections"]),
        },
        "sources": {
            "total": len(projection["sources"]),
            "returned": len(retained_sources),
            "omitted": len(projection["sources"]) - len(retained_sources),
            "truncated": len(retained_sources) < len(projection["sources"]),
        },
    }
    bounded["coverage"]["response_records"] = response_records
    bounded["revision"] = _revision({
        key: value for key, value in bounded.items() if key != "revision"
    })
    return bounded, response_records


def _automatic_evidence(public_documents, positions, public_index):
    artifact = public_documents.get(_AUTOMATIC_EVIDENCE_FILE)
    business = public_index["business_materials"]
    if artifact is None and business["coverage"]["missing"]:
        return None, {
            "status": "not-supplied",
            "automatic_relationships": {"total": 0, "returned": 0, "omitted": 0, "truncated": False},
            "automatic_materials": {"total": 0, "returned": 0, "omitted": 0, "truncated": False},
            "quotes": {"total": 0, "returned": 0, "omitted": 0, "truncated": False},
            "quote_status": "not-supplied",
        }
    try:
        if artifact is not None and (
            type(artifact) is not dict
            or type(artifact.get("scope")) is not dict
            or artifact["scope"].get("mode") != _AUTOMATIC_EVIDENCE_SCOPE
        ):
            raise ValueError("automatic evidence public scope required")
        projection = None
        if artifact is not None:
            projection = project_portfolio_evidence(
                artifact, positions, current_companies=public_index["by_id"]
            )
        projection = _add_business_materials(projection, business, positions, public_index["by_id"])
        projection = attach_business_relationships(projection, business["reported_roles"], positions)
        projection = attach_sec_relationships(projection, public_index["sec_relationships"], positions)
        projection = attach_parent_relationships(projection, public_index["filing_excerpts"], positions)
        projection = attach_annual_customer_table_relationships(
            projection, public_index["annual_customer_tables"], positions
        )
        if not _automatic_evidence_text_is_safe(projection):
            raise ValueError("automatic evidence text rejected")
        projection, response_records = _bound_automatic_evidence(projection)
    except Exception:
        return None, {
            "status": "rejected",
            "automatic_relationships": {"total": 0, "returned": 0, "omitted": 0, "truncated": False},
            "automatic_materials": {"total": 0, "returned": 0, "omitted": 0, "truncated": False},
            "quotes": {"total": 0, "returned": 0, "omitted": 0, "truncated": False},
            "quote_status": "rejected",
        }
    materials = projection["materials"]
    returned_quotes = sum(
        isinstance(material.get("evidence", {}).get("excerpt"), str)
        for material in materials
    )
    total_quotes = response_records["materials"]["total"]
    return projection, {
        "status": projection["status"],
        "automatic_relationships": response_records["relationships"],
        "automatic_materials": response_records["materials"],
        "quotes": {"total": total_quotes, "returned": returned_quotes,
                   "omitted": total_quotes - returned_quotes,
                   "truncated": returned_quotes < total_quotes},
        "quote_status": "available" if returned_quotes else "no-matching-quotes",
        **({"business_overviews": deepcopy(business["coverage"])} if not business["coverage"]["missing"] else {}),
    }


def validate_positions(positions):
    """No coercion/fuzzy lookup, and never echo rejected private input."""
    if type(positions) is not list or not 1 <= len(positions) <= MAX_SYMBOLS:
        raise ValueError("invalid-portfolio-window")
    out = []
    seen = set()
    for position in positions:
        if type(position) is not dict or set(position) != {"ticker", "market"}:
            raise ValueError("identifier-only-input-required")
        ticker, market = position["ticker"], position["market"]
        if type(ticker) is not str or type(market) is not str:
            raise ValueError("invalid-security-identifier")
        if market not in _TICKER or not _TICKER[market].fullmatch(ticker):
            raise ValueError("invalid-security-identifier")
        key = f"{market}:{ticker}"
        if key not in seen:
            out.append({"id": key, "ticker": ticker, "market": market})
            seen.add(key)
    return out


def _revision(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                    allow_nan=False).encode()).hexdigest()


def _document_revision(document):
    """Read revision covers displayed semantics, never local capture metadata."""
    fingerprint = deepcopy(document)
    fingerprint.pop("revision", None)
    fingerprint.pop("capture_archive", None)
    return _revision(fingerprint)


# Selected-response joins repeat public text checks after index preparation.
# Keep that memo request-local; the context clears it on success or failure.
@_temporary_public_text_cache()
def analyze_portfolio(positions, public_documents, *, public_bundle_revision=None, price_documents=None, change_projection=None):
    """Join a selected window against explicit public-only source projections.

    A shared filing is common material, NOT a confirmed economic event, trading
    relationship or direction of price impact. Sector counts are not money
    weights. No rating, private history or generated investment advice is added.
    """
    requested = validate_positions(positions)
    # The optional local sidecar is never part of the shared public index.
    # Source permissions remain owned by the pure price projector.
    if price_documents is None:
        price_documents = {}
    if (type(price_documents) is not dict
            or set(price_documents) - {"kr_close", "kr_charts", "us_history_meta", "us_history"}):
        raise ValueError("invalid-price-source-set")
    projected = _PROJECTED_PUBLIC_INDEX.get(public_documents, public_bundle_revision)
    by_id = projected["by_id"]
    companies, missing, documents, groups = [], [], {}, {}
    for request in requested:
        company = by_id.get(request["id"])
        if company is None:
            missing.append({**request, "reason": "not-in-supplied-public-sources"})
            continue
        # Deliberately closed projection, even if the upstream contract expands.
        selected = {**request, "name": company["name"],
                    "facts": deepcopy(company.get("facts", [])), "document_ids": []}
        if len(company.get("source_names", [])) > 1:
            selected["source_names"] = deepcopy(company["source_names"])
        sector = company.get("sector")
        if sector:
            selected["sector"] = sector
            groups.setdefault(sector, []).append(request["id"])
        for doc in company.get("documents", []):
            # Only fields produced by the source policy can enter this join.
            key = doc["id"]
            if key not in documents:
                documents[key] = {field: doc[field] for field in
                                  ("id", "title", "url", "as_of", "kind", "source")}
                documents[key]["company_ids"] = []
                if "filing" in doc:
                    documents[key]["filing"] = deepcopy(doc["filing"])
                if doc.get("capture_archive") == 'retained-public-capture':
                    documents[key]["capture_archive"] = doc['capture_archive']
            target = documents[key]
            if request["id"] not in target["company_ids"]:
                target["company_ids"].append(request["id"])
            if key not in selected["document_ids"]:
                selected["document_ids"].append(key)
        companies.append(selected)

    all_document_list = sorted(
        documents.values(), key=lambda row: (row["as_of"], row["id"]), reverse=True
    )
    returned_document_ids = {
        row["id"] for row in all_document_list[:MAX_RESPONSE_DOCUMENTS]
    }
    document_list = [
        row for row in all_document_list if row["id"] in returned_document_ids
    ]
    for company in companies:
        company["document_ids"] = [
            identifier for identifier in company["document_ids"]
            if identifier in returned_document_ids
        ]
    source_match_coverage = attach_source_matches(public_documents, document_list)
    lineage_coverage = attach_event_lineage(public_documents.get(_AUTOMATIC_EVIDENCE_FILE),
                                           document_list, list(by_id.values()))
    contract_coverage = attach_contract_facts(public_documents.get(_AUTOMATIC_EVIDENCE_FILE),
                                             document_list, list(by_id.values()))
    termination_coverage = attach_contract_terminations(public_documents.get(_AUTOMATIC_EVIDENCE_FILE),
                                                        document_list, list(by_id.values()))
    for doc in document_list:
        doc["company_ids"].sort()
        doc["revision"] = _document_revision(doc)
    common = [{"document_id": doc["id"], "company_ids": doc["company_ids"][:],
               "kind": "shared-source-document", "verified_common_event": False}
              for doc in document_list if len(doc["company_ids"]) > 1]
    exposures = [{"sector": sector, "company_ids": sorted(ids),
                  "company_count": len(ids), "measure": "company-count-not-capital-weight"}
                 for sector, ids in sorted(groups.items()) if len(ids) > 1]
    price_projection = project_portfolio_prices([
        {"ticker": request["ticker"], "market": request["market"]}
        for request in requested
    ], **price_documents)
    evidence_projection, automatic_evidence_coverage = _automatic_evidence(
        public_documents,
        [{"ticker": request["ticker"], "market": request["market"]}
         for request in requested],
        projected,
    )
    if (isinstance(public_documents, dict) and isinstance(public_documents.get("portfolio.json"), dict)
            and "dart_catalyst_alerts" in public_documents["portfolio.json"]):
        automatic_evidence_coverage["source_matches"] = source_match_coverage
    market_context = project_market_context(public_documents, companies, list(by_id.values()),
                                           deepcopy(projected["business_materials"]["market_context"]), projected["filing_excerpts"],
                                           news_name_index=projected["news_names"])
    companies_with_documents = sum(bool(company["document_ids"]) for company in companies)
    result = {
        "schema": "alphaconsole-portfolio-v1",
        "companies": companies,
        "documents": document_list,
        "automatic_evidence": evidence_projection,
        "prices": price_projection["quotes"],
        "common_materials": common,
        "sector_groups": exposures,
        "relationships": [],
        "market_context": market_context,
        "contract_events": select_contract_events(projected["contract_events"], [row["id"] for row in requested]),
        "coverage": {
            "requested": len(requested), "matched": len(companies),
            "missing": missing,
            "sources": deepcopy(projected["coverage"]),
            # Preserve the v1 list for already-open clients. The optional AI
            # lane reports absence/rejection separately in coverage.ai_review.
            "missing_source_files": [name for name in PUBLIC_SOURCE_FILES
                                     if name not in ("member_map_ai_candidates.json", "calendar_public.json", "stock_flow_5d.json",
                                                     "us_smart_money_13f.json", "us_investor_portfolios.json", "etf_flow.json",
                                                     listed_ownership.FILENAME)
                                     and name not in public_documents],
            "calendar_reuse": deepcopy(projected["coverage"].get("calendar_reuse", {"missing": True})),
            "flow_reuse": deepcopy(projected["coverage"].get("flow_reuse", {"missing": True})),
            "institutional_reuse": deepcopy(projected["coverage"].get("institutional_reuse", {"missing": True})),
            "etf_reuse": deepcopy(projected["coverage"].get("etf_reuse", {"missing": True})),
            "company_data": [{"id": c["id"],
                              "facts": "available" if c["facts"] else "not-supplied-or-rejected",
                              "documents": "available" if c["document_ids"] else "not-supplied-or-rejected"}
                             for c in companies],
            "company_sources": project_public_source_coverage(
                public_documents, [row["id"] for row in requested]),
            "evidence": {
                "document_links": len(document_list),
                **({"capture_archive": deepcopy(projected['capture_archive'])}
                   if projected['capture_archive']['input'] else {}),
                "document_records": {
                    "limit": MAX_RESPONSE_DOCUMENTS,
                    "ordering": "as-of-descending-then-id",
                    "total": len(all_document_list),
                    "returned": len(document_list),
                    "omitted": len(all_document_list) - len(document_list),
                    "truncated": len(document_list) < len(all_document_list),
                },
                "companies_with_document_links": companies_with_documents,
                **({"event_lineage": lineage_coverage} if isinstance(public_documents.get(_AUTOMATIC_EVIDENCE_FILE), dict)
                   and "documentFamilies" in public_documents[_AUTOMATIC_EVIDENCE_FILE] else {}),
                **({"contract_facts": contract_coverage} if isinstance(public_documents.get(_AUTOMATIC_EVIDENCE_FILE), dict)
                   and "contract_facts" in public_documents[_AUTOMATIC_EVIDENCE_FILE] else {}),
                **({"contract_terminations": termination_coverage} if isinstance(public_documents.get(_AUTOMATIC_EVIDENCE_FILE), dict)
                   and "contract_terminations" in public_documents[_AUTOMATIC_EVIDENCE_FILE] else {}),
                **automatic_evidence_coverage,
            },
            "relationships": "not-established-by-this-source-contract",
            "closing_prices": deepcopy(price_projection["coverage"]),
        },
        "_meta": {"delivery": "private-response-only", "shared_cache": False,
                  "public_projection_cache": "public-bundle-revision-only",
                  "selected_view_limits": {
                      "documents": MAX_RESPONSE_DOCUMENTS,
                      "automatic_candidates": MAX_AUTOMATIC_EVIDENCE_CANDIDATES,
                      "automatic_sources": MAX_AUTOMATIC_EVIDENCE_SOURCES,
                  },
                  "external_model_calls": 0, "operator_private_sources_used": False,
                  "financial_advice": False},
    }
    # Precomputed PUBLIC extraction only. This path cannot invoke a model, read
    # a ledger, or send a member's selection to an external AI provider.
    ai_artifact = public_documents.get("member_map_ai_candidates.json")
    ai_status = "unavailable"
    if ai_artifact is not None:
        try:
            result["ai_review"] = project_public_ai_review(
                ai_artifact, list(by_id.values()), [row["id"] for row in requested],
                contract_events=result["contract_events"],
                contract_sources=validated_contract_sources(public_documents.get(_AUTOMATIC_EVIDENCE_FILE)),
            )
            if "company_judgments" in result["ai_review"]:
                result["company_judgments"] = result["ai_review"].pop("company_judgments")
                result["coverage"]["company_judgments"] = result["ai_review"]["coverage"].pop("company_judgments")
            ai_status = "ready"
        except (ValueError, TypeError, UnicodeError):
            # Broken optional AI output must not hide existing filings/prices.
            ai_status = "rejected"
    result["coverage"]["ai_review"] = {"status": ai_status}
    result["coverage"].setdefault("company_judgments", {"status": "unavailable" if ai_status != "rejected" else "rejected"})
    # Only sanitized content; equality fingerprint, not a timestamp or a score.
    if change_projection is not None:
        from .portfolio_change_facts import validate_public_change_projection
        identifiers = [{"ticker": p["ticker"], "market": p["market"]} for p in requested]
        try:
            changes = validate_public_change_projection(change_projection, identifiers, as_of=date.today().isoformat())
            # The client currently displays numeric comparisons only. Full
            # before/after report excerpts can exceed the response budget;
            # keep their validation counts, not unused duplicated source text.
            result["public_changes"] = {
                "stocks": {ticker: {key: row[key] for key in
                           ("ticker", "market", "source_url", "today")}
                           for ticker, row in changes["stocks"].items()},
                "coverage": deepcopy(changes["coverage"]),
            }
            result["coverage"]["change_reuse"] = deepcopy(changes["coverage"])
        except (ValueError, TypeError, KeyError):
            result["coverage"]["change_reuse"] = {"status": "rejected"}
    else:
        result["coverage"]["change_reuse"] = {"status": "unavailable"}
    if projected["listed_ownership"] is not None:
        result["listed_ownership"] = listed_ownership.select_listed_ownership(
            projected["listed_ownership"], [r["id"] for r in requested], MAX_AUTOMATIC_EVIDENCE_RELATIONSHIPS)
    result["revision"] = _revision(result)
    return result


def _reset_projection_cache_for_tests():
    _PROJECTED_PUBLIC_INDEX.clear()
