"""
rag_vector.py

Vector-based RAG using ChromaDB for storage and API-based embeddings.
Features: persistent storage, hybrid search (vector + keyword), sentence-aware chunking,
configurable embedding endpoint via EMBEDDING_URL env var.
"""
import json
import os
import hashlib
import re
import logging
import numpy as np
from typing import List, Dict, Any, Optional, Set

from src.constants import CHROMA_DIR
from src.index_walk import prune_index_dirs, is_indexable_file
from pathlib import Path

from src.embedding_lanes import (
    LANE_CUSTOM,
    LANE_FASTEMBED,
    build_embedding_lanes,
    collection_name,
    dedupe_results,
    lane_count,
    migrate_legacy_collection,
    vector_collection,
    query_lanes,
)

logger = logging.getLogger(__name__)

DEFAULT_FILE_EXTENSIONS: Set[str] = {
    '.txt', '.md', '.py', '.json', '.yaml', '.yml',
    '.csv', '.html', '.css', '.js', '.pdf',
    '.docx', '.pptx', '.xlsx', '.xls', '.epub',
}

KB_META_FILENAME = ".odin_kb_metadata.json"


def load_kb_dir_metadata(directory: str) -> Dict[str, Any]:
    """Load hidden per-directory vault/clearance metadata if present."""
    meta_path = os.path.join(directory, KB_META_FILENAME)
    try:
        if os.path.isfile(meta_path):
            with open(meta_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception as exc:
        logger.warning("Failed to read KB metadata %s: %s", meta_path, exc)
    return {}


def write_kb_file_metadata(
    directory: str,
    filename: str,
    *,
    vault: Optional[str] = None,
    clearance: Optional[str] = None,
) -> None:
    """Persist per-file vault/clearance metadata in a hidden sidecar file."""
    from core.atomic_io import atomic_write_json
    meta_path = os.path.join(directory, KB_META_FILENAME)
    data = load_kb_dir_metadata(directory)
    files_map = data.setdefault("files", {})
    if not isinstance(files_map, dict):
        files_map = {}
        data["files"] = files_map
    entry: Dict[str, Any] = {}
    if vault:
        entry["vault"] = str(vault).strip().lower()
    if clearance:
        entry["clearance"] = str(clearance).strip().upper()
    if entry:
        files_map[filename] = entry
    else:
        files_map.pop(filename, None)
    atomic_write_json(meta_path, data, indent=2)


def remove_kb_file_metadata(directory: str, filename: str) -> None:
    """Remove a file entry from the hidden directory metadata sidecar."""
    from core.atomic_io import atomic_write_json
    meta_path = os.path.join(directory, KB_META_FILENAME)
    if not os.path.isfile(meta_path):
        return
    data = load_kb_dir_metadata(directory)
    files_map = data.get("files")
    if isinstance(files_map, dict) and filename in files_map:
        files_map.pop(filename, None)
        atomic_write_json(meta_path, data, indent=2)


def resolve_kb_file_security(file_path: str) -> tuple[Optional[str], Optional[str]]:
    """Return ``(vault, clearance)`` from the directory's hidden metadata file."""
    directory = os.path.dirname(os.path.abspath(file_path))
    fname = os.path.basename(file_path)
    data = load_kb_dir_metadata(directory)
    files_map = data.get("files") if isinstance(data.get("files"), dict) else {}
    entry = files_map.get(fname) if isinstance(files_map.get(fname), dict) else {}
    default_entry = data.get("_default") if isinstance(data.get("_default"), dict) else {}
    vault = entry.get("vault") or default_entry.get("vault")
    clearance = entry.get("clearance") or default_entry.get("clearance")
    return (
        str(vault).strip().lower() if vault else None,
        str(clearance).strip().upper() if clearance else None,
    )


def _chunk_allowed_for_user(meta: Dict[str, Any], owner: Optional[str]) -> bool:
    """Enforce departmental vault & clearance RBAC on retrieved chunks."""
    if not owner or not isinstance(meta, dict):
        return True
    try:
        from src.owner_identity import auth_disabled
        if auth_disabled():
            return True
        from core.auth import AuthManager
        from src.constants import AUTH_FILE
        if not os.path.isfile(AUTH_FILE):
            return True
        auth = AuthManager()
        if not auth.is_configured:
            return True
        norm_owner = owner.strip().lower()
        if norm_owner not in auth.users:
            return True
        return auth.check_chunk_access(norm_owner, meta)
    except Exception as exc:
        logger.warning("Chunk RBAC check failed: %s", exc)
        return True

# Tool-internal directories that match DEFAULT_FILE_EXTENSIONS but are never
# Directory-walk pruning is single-sourced in src.index_walk so the vector and
# keyword indexers apply the same hidden/junk policy and cannot drift (#5559).

VECTOR_WEIGHT = 0.7
KEYWORD_WEIGHT = 0.3

COLLECTION_NAME = vector_collection("rag")


def _generate_doc_id(text: str, owner: str = "", organization: str = "") -> str:
    # Owner-scope the id so two owners can index byte-identical chunks
    # without the second one's add early-returning on the first's id and
    # being silently dropped from their owner-filtered search results.
    # Empty owner reproduces the legacy text-only id so the unowned/base
    # index keeps its existing ids and isn't re-churned.
    key = f"{owner}\x00{text}" if owner else text
    if organization:
        key = f"org\x00{organization}\x00{key}"
    return f"doc_{hashlib.sha256(key.encode('utf-8')).hexdigest()[:16]}"


def _rewrite_owner_path(value: str, path_map: Dict[str, str], path_prefixes: List[tuple]) -> str:
    if not isinstance(value, str) or not value:
        return value
    abs_value = os.path.abspath(value)
    mapped = path_map.get(abs_value)
    if mapped:
        return mapped
    for old_prefix, new_prefix in path_prefixes:
        old_abs = os.path.abspath(old_prefix)
        new_abs = os.path.abspath(new_prefix)
        if abs_value == old_abs:
            return new_abs
        if abs_value.startswith(old_abs + os.sep):
            return new_abs + abs_value[len(old_abs):]
    return value

# Friendly labels for well-known section names. Anything not listed here is
# labelled automatically ("work_orders" -> "Work Orders"), so a new company's
# dataset needs no code changes.
KNOWN_SECTION_LABELS = {
    "metadata": "Dataset Metadata",
    "line_lists_and_tag_registry": "Equipment / Tag Registry",
    "pid_graph_connectivity": "P&ID Graph Connectivity",
    "scada_telemetry_historical_blocks": "SCADA Historical Telemetry",
    "sop_and_safety_procedures": "SOP and Safety Procedures",
    "inspection_corrosion_logs": "Inspection and Corrosion Logs",
    "hazop_risk_assessment_worksheets": "HAZOP Risk Assessment",
    "maintenance_work_orders": "Maintenance Work Orders",
    "cause_and_effect_sis_matrix": "Cause and Effect / SIS Matrix",
}

# Fields that usually identify a record. Generic names (id, code, name...) let
# any company's data get stable ids and exact-match boosts.
IDENTIFIER_FIELDS = [
    "tag_id", "sop_id", "cml_number", "worksheet_id", "sap_work_order_num",
    "sap_work_order_number", "work_order", "interlock_tag", "connection_id",
    "equipment_tag", "from_tag", "to_tag", "unit_id", "unit", "unit_name",
    "equipment_class",
    # generic, company-agnostic identifiers
    "id", "record_id", "code", "sku", "asset_id", "employee_id", "policy_id",
    "document_id", "ticket_id", "invoice_no", "customer_id", "name", "title",
]

# Cap on records turned into individual documents per file. Larger files fall
# back to ordinary chunking so a huge export cannot flood the vector store.
MAX_STRUCTURED_RECORDS = int(os.getenv("ODIN_MAX_STRUCTURED_RECORDS", "50000"))


def _sections_from_json(data: Any, filename: str) -> Optional[Dict[str, list]]:
    """
    Return {section_name: [record_dict, ...]} if ``data`` looks like a
    structured dataset, else None (caller falls back to text chunking).

    Accepted shapes:
      {"section_a": [{...}, ...], "metadata": {...}}   -> sections by key
      [{...}, {...}]                                   -> one section (file stem)
    """
    stem = Path(filename).stem
    if isinstance(data, list):
        recs = [r for r in data if isinstance(r, dict)]
        return {stem: recs} if recs and len(recs) >= max(1, len(data) // 2) else None
    if isinstance(data, dict):
        sections = {}
        for key, value in data.items():
            if isinstance(value, list):
                recs = [r for r in value if isinstance(r, dict)]
                if recs:
                    sections[key] = recs
            elif isinstance(value, dict) and key == "metadata":
                sections[key] = [value]
        # Need at least one real list-of-records section to count as structured.
        if any(k != "metadata" for k in sections):
            return sections
    return None


def _records_to_documents(
    sections: Dict[str, list],
    filename: str,
    source_path: str,
    owner: Optional[str] = None,
    organization: Optional[str] = None,
    org_label: Optional[str] = None,
) -> List[tuple]:
    """Turn {section: [records]} into one RAG document per record."""
    documents = []
    org_slug = organization or "default"
    org_label = org_label or org_slug

    for section, records in sections.items():
        section_label = KNOWN_SECTION_LABELS.get(section, section.replace("_", " ").title())

        for index, record in enumerate(records):
            if not isinstance(record, dict):
                continue

            fields = []
            for key, value in record.items():
                readable_key = str(key).replace("_", " ").title()
                if isinstance(value, (dict, list)):
                    value_text = json.dumps(value, ensure_ascii=False, separators=(", ", ": "))
                else:
                    value_text = str(value)
                fields.append(f"{readable_key}: {value_text}")

            document_text = (
                f"Organization: {org_label}\n"
                f"Section: {section_label}\n"
                f"Record Index: {index}\n\n"
                + "\n".join(fields)
            )

            metadata = {
                "source": source_path,
                "filename": filename,
                "section": section,
                "section_label": section_label,
                "record_index": index,
                "type": Path(filename).suffix.lower() or ".json",
                "organization": org_slug,
            }

            stable_identifier = None
            for field in IDENTIFIER_FIELDS:
                value = record.get(field)
                if value is not None and isinstance(value, (str, int, float, bool)):
                    metadata.setdefault(field, value)
                    if stable_identifier is None:
                        stable_identifier = str(value)

            if owner:
                metadata["owner"] = owner

            # Prefix with the organization so two companies using the same
            # record ids (e.g. "WO-1001") never de-duplicate each other.
            metadata["record_id"] = f"{org_slug}_{section}_{stable_identifier or index}"
            documents.append((document_text, metadata))

    logger.info("Parsed structured dataset %s for org=%s: %d records", filename, org_slug, len(documents))
    return documents


def _parse_structured_json_records(
    content: str,
    filename: str,
    source_path: str,
    owner: Optional[str] = None,
    organization: Optional[str] = None,
    org_label: Optional[str] = None,
) -> List[tuple]:
    """Structured JSON -> one document per record. Returns [] if not structured."""
    try:
        data = json.loads(content)
    except json.JSONDecodeError as e:
        logger.warning("Not valid JSON, will chunk as text: %s (%s)", filename, e)
        return []
    sections = _sections_from_json(data, filename)
    if not sections:
        return []
    if sum(len(v) for v in sections.values()) > MAX_STRUCTURED_RECORDS:
        return []
    return _records_to_documents(sections, filename, source_path, owner, organization, org_label)


def _parse_structured_csv_records(
    content: str,
    filename: str,
    source_path: str,
    owner: Optional[str] = None,
    organization: Optional[str] = None,
    org_label: Optional[str] = None,
) -> List[tuple]:
    """CSV with a header row -> one document per row. Returns [] on failure."""
    import csv
    import io
    try:
        rows = list(csv.DictReader(io.StringIO(content)))
    except Exception as e:  # malformed CSV
        logger.warning("CSV parse failed, will chunk as text: %s (%s)", filename, e)
        return []
    rows = [{k: v for k, v in r.items() if k} for r in rows if r]
    if not rows or len(rows) > MAX_STRUCTURED_RECORDS:
        return []
    return _records_to_documents({Path(filename).stem: rows}, filename, source_path, owner, organization, org_label)


# Backwards-compatible name used by older scripts.
_parse_mrpl_json_records = _parse_structured_json_records


class VectorRAG:
    """RAG system using ChromaDB vector storage with hybrid search."""

    def __init__(self, persist_directory: str = CHROMA_DIR):
        self.persist_directory = persist_directory
        self._collection = None
        self._model = None
        self._lanes = []
        self._healthy = False

        Path(self.persist_directory).mkdir(parents=True, exist_ok=True)
        self._initialize_system()

    # ------------------------------------------------------------------
    # Initialization
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Organization helpers (multi-company knowledge base)
    # ------------------------------------------------------------------

    @staticmethod
    def _organization_for(file_path: str, index_root: str) -> str:
        """Files under data/knowledge_base/<org>/ belong to <org>; else ORG_NAME."""
        from core.org_profile import knowledge_base_dir, organization_from_path
        return organization_from_path(file_path, knowledge_base_dir())

    @staticmethod
    def _organization_label(org_slug: str) -> str:
        from core.org_profile import get_org_profile
        profile = get_org_profile()
        if org_slug == profile.slug:
            return profile.display
        return org_slug.replace("_", " ").upper() if len(org_slug) <= 6 else org_slug.replace("_", " ").title()

    def _initialize_system(self) -> bool:
        try:
            self._lanes = build_embedding_lanes(COLLECTION_NAME)
            if not self._lanes:
                raise RuntimeError("No embedding lanes available")
            self._collection = next(
                (lane.collection for lane in self._lanes if lane.name == LANE_FASTEMBED),
                self._lanes[0].collection,
            )
            self._model = self._lanes[0].client
            migrate_legacy_collection(COLLECTION_NAME, self._lanes)
            logger.info(
                "VectorRAG ready (lanes=%s docs=%s)",
                [lane.name for lane in self._lanes],
                lane_count(self._lanes),
            )
            self._healthy = True
            return True

        except Exception as e:
            logger.error(f"VectorRAG init failed: {e}")
            self._healthy = False
            return False

    def _embed(self, texts: List[str]) -> List[List[float]]:
        if not self._lanes:
            return []
        return np.array(self._lanes[0].encode(texts), dtype=np.float32).tolist()

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def healthy(self) -> bool:
        healthy_flag = getattr(self, "_healthy", False)
        if getattr(self, "_lanes", None):
            return healthy_flag and bool(self._lanes)
        return healthy_flag and getattr(self, "_collection", None) is not None

    @property
    def collection(self):
        """Expose the ChromaDB collection for direct access by personal_routes etc."""
        return self._collection

    def _active_collections(self):
        lanes = getattr(self, "_lanes", None)
        if lanes:
            return [(lane.name, lane.collection) for lane in lanes]
        collection = getattr(self, "_collection", None)
        return [("legacy", collection)] if collection is not None else []

    def _collections_for_delete(self):
        collections = []
        seen = set()

        def add(lane_name: str, collection) -> None:
            if collection is None:
                return
            key = getattr(collection, "name", None) or id(collection)
            if key in seen:
                return
            seen.add(key)
            collections.append((lane_name, collection))

        for lane_name, collection in self._active_collections():
            add(lane_name, collection)

        if getattr(self, "_lanes", None):
            try:
                from src.chroma_client import get_chroma_client

                client = get_chroma_client()
                try:
                    add("legacy", client.get_collection(COLLECTION_NAME))
                except Exception:
                    pass
                for lane_name in (LANE_CUSTOM, LANE_FASTEMBED):
                    try:
                        add(lane_name, client.get_collection(collection_name(COLLECTION_NAME, lane_name)))
                    except Exception:
                        pass
            except Exception:
                pass

        return collections

    # ------------------------------------------------------------------
    # Document operations
    # ------------------------------------------------------------------

    def add_document(self, text: str, metadata: Dict[str, Any]) -> bool:
        if not self.healthy:
            logger.error("Collection not initialized")
            return False
        if not text or not isinstance(text, str):
            return False
        if not metadata or not isinstance(metadata, dict):
            return False

        doc_id = _generate_doc_id(text, metadata.get("owner") or "", metadata.get("organization") or "")
        wrote = False
        for lane in self._lanes:
            try:
                existing = lane.collection.get(ids=[doc_id])
                if existing["ids"]:
                    wrote = True
                    continue
                lane.collection.add(
                    ids=[doc_id],
                    embeddings=lane.encode([text]),
                    documents=[text],
                    metadatas=[metadata],
                )
                wrote = True
            except Exception as e:
                logger.warning("add_document failed in %s lane: %s", lane.name, e)
        return wrote

    def add_documents_batch(self, docs: List[tuple]) -> Dict[str, Any]:
        # If add_document was stubbed/overridden on the instance (e.g. in tests)
        # or lanes are not initialized, delegate through add_document.
        if "add_document" in self.__dict__ or not getattr(self, "_lanes", None):
            added = 0
            failed = 0
            for item in docs:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    t, m = item
                    if self.add_document(t, m):
                        added += 1
                    else:
                        failed += 1
                else:
                    failed += 1
            return {
                "success": (failed == 0 or added > 0),
                "added_count": added,
                "failed_count": failed,
                "message": f"Added {added} documents"
            }

        if not self.healthy:
            return {"success": False, "message": "Collection not initialized"}
        if not docs:
            return {"success": False, "message": "Empty document list"}

        valid = [
            (t, m) for t, m in docs
            if t and isinstance(t, str) and m and isinstance(m, dict)
        ]
        if not valid:
            return {"success": False, "message": "No valid documents"}

        added_ids = set()
        attempted_new = False
        write_failed = False

        for lane in self._lanes:
            all_ids = []
            seen_batch_ids = set()

            for index, (text, meta) in enumerate(valid):
                base_id = _generate_doc_id(text, meta.get("owner") or "", meta.get("organization") or "")
                doc_id = base_id

                # Prevent duplicate IDs within the same batch.
                # Existing IDs remain unchanged; only duplicate occurrences
                # receive a deterministic suffix.
                if doc_id in seen_batch_ids:
                    doc_id = f"{base_id}_{index}"

                seen_batch_ids.add(doc_id)
                all_ids.append(doc_id)

            try:
                existing = lane.collection.get(ids=all_ids)
                existing_ids = set(existing.get("ids") or [])
            except Exception:
                existing_ids = set()

            new_texts = []
            new_metas = []
            new_ids = []

            for (text, meta), doc_id in zip(valid, all_ids):
                if doc_id not in existing_ids:
                    new_texts.append(text)
                    new_metas.append(meta)
                    new_ids.append(doc_id)

            if new_texts:
                attempted_new = True
                lane_failed = False
                for i in range(0, len(new_texts), 100):
                    batch_texts = new_texts[i:i + 100]
                    batch_ids = new_ids[i:i + 100]
                    batch_metas = new_metas[i:i + 100]
                    try:
                        lane.collection.add(
                            ids=batch_ids,
                            embeddings=lane.encode(batch_texts),
                            documents=batch_texts,
                            metadatas=batch_metas,
                        )
                    except Exception as e:
                        lane_failed = True
                        write_failed = True
                        logger.warning("add_documents_batch failed in %s lane: %s", lane.name, e)
                        break
                if not lane_failed:
                    added_ids.update(new_ids)

        if attempted_new and write_failed and not added_ids:
            return {"success": False, "message": "No embedding lane accepted the batch"}

        return {
            "success": True,
            "added_count": len(added_ids),
            "total_count": len(docs),
            "failed_count": len(docs) - len(valid),
        }

    def rename_owner(
        self,
        old_owner: str,
        new_owner: str,
        *,
        path_map: Optional[Dict[str, str]] = None,
        path_prefixes: Optional[List[tuple]] = None,
    ) -> Dict[str, Any]:
        """Rewrite existing RAG metadata after an auth username rename."""
        if not self.healthy:
            return {"success": False, "updated_count": 0, "message": "Collection not initialized"}

        old_owner = (old_owner or "").strip().lower()
        new_owner = (new_owner or "").strip().lower()
        if not old_owner or not new_owner or old_owner == new_owner:
            return {"success": True, "updated_count": 0, "message": "No owner rename needed"}

        path_map = {os.path.abspath(k): os.path.abspath(v) for k, v in (path_map or {}).items()}
        path_prefixes = path_prefixes or []
        updated_ids = set()
        failed_count = 0

        for lane_name, collection in self._collections_for_delete():
            try:
                results = collection.get(
                    where={"owner": old_owner},
                    include=["metadatas"],
                )
            except Exception as e:
                logger.warning("rename_owner metadata scan failed in %s lane: %s", lane_name, e)
                failed_count += 1
                continue

            ids = results.get("ids") or []
            metadatas = results.get("metadatas") or []
            if not ids:
                continue

            new_metas = []
            selected_ids = []
            for doc_id, meta in zip(ids, metadatas):
                if not isinstance(meta, dict):
                    continue
                next_meta = dict(meta)
                if str(next_meta.get("owner", "")).strip().lower() == old_owner:
                    next_meta["owner"] = new_owner
                for key in ("source", "directory"):
                    next_meta[key] = _rewrite_owner_path(next_meta.get(key), path_map, path_prefixes)
                selected_ids.append(doc_id)
                new_metas.append(next_meta)

            if not selected_ids:
                continue

            try:
                collection.update(ids=selected_ids, metadatas=new_metas)
                updated_ids.update(selected_ids)
            except Exception as e:
                logger.warning("rename_owner metadata update failed in %s lane: %s", lane_name, e)
                failed_count += len(selected_ids)

        success = failed_count == 0
        return {
            "success": success,
            "updated_count": len(updated_ids),
            "failed_count": failed_count,
            "message": f"Updated {len(updated_ids)} RAG chunk(s)",
        }

    # ------------------------------------------------------------------
    # Search — hybrid: vector similarity + keyword overlap
    # ------------------------------------------------------------------

    def search(
        self,
        query: str,
        k: int = 5,
        owner: Optional[str] = None,
        organization: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Hybrid search. ``organization`` limits results to one company's
        documents; when omitted it is detected from the question (a known
        organization named in it) or from ODIN_ACTIVE_ORGANIZATION.
        """
        if not self.healthy:
            return []
        if not query or not isinstance(query, str):
            return []
        if lane_count(self._lanes) == 0:
            return []

        from core.org_profile import search_scope
        original_query = query
        query, scope = search_scope(query, organization=organization)
        if not query or scope == ():
            return []

        try:
            def _combine(*clauses):
                clauses = [c for c in clauses if c]
                if not clauses:
                    return None
                return clauses[0] if len(clauses) == 1 else {"$and": clauses}

            org_clause = None
            if scope:
                org_clause = {"organization": scope[0] if len(scope) == 1 else {"$in": list(scope)}}
            where_filter = _combine({"owner": owner} if owner else None, org_clause)
            query_lower = query.lower()
            query_tokens = set(re.findall(r"[A-Za-z0-9_\-]+", query_lower))
            stop_words = {
                "what", "is", "the", "of", "and", "or", "in", "to", "for", "with",
                "between", "compare", "tell", "me", "about", "show", "vs", "versus",
                "can", "you", "data", "from", "please", "explain", "find", "get", "give"
            }
            content_query = {w for w in query_tokens if w not in stop_words} or query_tokens
            candidates = []

            # 1. Exact entity / tag extraction from query
            entity_codes = re.findall(r"\b[A-Za-z0-9]+[_\-][A-Za-z0-9_\-]+\b", query)
            exact_matches = []
            if entity_codes and self._lanes:
                for code in entity_codes:
                    code_str = code.strip()
                    if len(code_str) < 3:
                        continue
                    for lane in self._lanes:
                        try:
                            res = lane.collection.get(where=org_clause, where_document={"$contains": code_str}, limit=10)
                            if res and res.get("ids"):
                                for i, doc_id in enumerate(res["ids"]):
                                    meta = res["metadatas"][i] or {}
                                    if owner and meta.get("owner") and meta.get("owner") != owner:
                                        continue
                                    if scope and meta.get("organization") not in scope:
                                        continue
                                    if not _chunk_allowed_for_user(meta, owner):
                                        continue
                                    exact_matches.append({
                                        "id": doc_id,
                                        "document": res["documents"][i],
                                        "metadata": meta,
                                        "distance": 0.05,
                                        "similarity": 0.95,
                                        "vector_similarity": 0.95,
                                        "keyword_score": 1.0,
                                        "embedding_lane": lane.name,
                                    })
                        except Exception:
                            pass

            # 2. Targeted section detection for specialized engineering records
            targeted_sections = []
            if {"hazop", "deviation", "credible", "guide", "nodal", "safeguard", "node"} & query_tokens:
                targeted_sections.append("hazop_risk_assessment_worksheets")
            if {"sop", "procedure", "controlled", "protective", "ppe"} & query_tokens:
                targeted_sections.append("sop_and_safety_procedures")
            if {"work", "order", "wo", "maintenance", "repair", "overhaul", "job", "spare", "parts", "sap"} & query_tokens:
                targeted_sections.append("maintenance_work_orders")
            if {"corrosion", "thickness", "cml", "ndt", "remaining", "mpy", "inspection", "degradation"} & query_tokens:
                targeted_sections.append("inspection_corrosion_logs")
            if {"interlock", "sis", "esd", "trip", "sil", "voting", "sensor"} & query_tokens:
                targeted_sections.append("cause_and_effect_sis_matrix")
            if {"pid", "p&id", "pipe", "fluid", "stream", "connection"} & query_tokens:
                targeted_sections.append("pid_graph_connectivity")

            section_matches = []
            if targeted_sections and self._lanes:
                for target_sec in targeted_sections:
                    for lane in self._lanes:
                        try:
                            sec_where = _combine(
                                {"section": target_sec},
                                {"owner": owner} if owner else None,
                                org_clause,
                            )
                            s_res = lane.collection.get(where=sec_where, limit=100)
                            if s_res and s_res.get("ids"):
                                for i, doc_id in enumerate(s_res["ids"]):
                                    doc_text = s_res["documents"][i]
                                    meta = s_res["metadatas"][i] or {}
                                    if not _chunk_allowed_for_user(meta, owner):
                                        continue
                                    doc_tokens = set(re.findall(r"[A-Za-z0-9_\-]+", doc_text.lower()))
                                    overlap = len(content_query & doc_tokens)
                                    kw_score = (overlap / len(content_query)) if content_query else 0.0
                                    if kw_score > 0:
                                        section_matches.append({
                                            "id": doc_id,
                                            "document": doc_text,
                                            "metadata": meta,
                                            "distance": 0.1,
                                            "similarity": round(min(0.6 + kw_score * 0.4, 0.98), 4),
                                            "vector_similarity": 0.85,
                                            "keyword_score": round(kw_score, 4),
                                            "embedding_lane": lane.name,
                                        })
                        except Exception:
                            pass

            def _query_and_collect(where_clause):
                found = []
                for lane, results in query_lanes(
                    self._lanes,
                    query,
                    n_results=lambda lane: min(
                        max(k * 20, 100),
                        lane.count(),
                    ),
                    where=where_clause,
                    include=["documents", "metadatas", "distances"],
                    raise_if_all_failed=True,
                ):
                    for idx in range(len(results["ids"][0])):
                        doc_id = results["ids"][0][idx]
                        distance = results["distances"][0][idx]
                        doc_text = results["documents"][0][idx]
                        meta = results["metadatas"][0][idx] or {}

                        vector_sim = 1.0 - distance
                        doc_tokens = set(re.findall(r"[A-Za-z0-9_\-]+", doc_text.lower()))
                        overlap = len(content_query & doc_tokens)
                        keyword_score = overlap / len(content_query) if content_query else 0.0

                        # Check primary identifier fields
                        ID_FIELDS = (
                            "tag_id", "equipment_tag", "from_tag", "to_tag",
                            "cml_number", "sop_id", "worksheet_id", "sap_work_order_num",
                            "work_order", "sap_work_order_number", "interlock_tag", "connection_id"
                        )
                        for fld in ID_FIELDS:
                            val = str(meta.get(fld) or "").strip().lower()
                            if val and (val in query_tokens or val in query_lower):
                                keyword_score = max(keyword_score, 0.95)

                        unit_id = str(meta.get("unit_id") or meta.get("unit") or "").strip().lower()
                        if unit_id and (unit_id in query_tokens or unit_id in query_lower):
                            keyword_score = max(keyword_score, 0.75)

                        # Section keyword alignment
                        sec = str(meta.get("section") or "")
                        if sec == "scada_telemetry_historical_blocks":
                            if not ({"scada", "telemetry", "trend", "amps", "transmitter"} & query_tokens):
                                keyword_score *= 0.3
                        elif sec == "inspection_corrosion_logs":
                            if {"corrosion", "thickness", "cml", "ndt", "remaining", "mpy", "inspection", "degradation"} & query_tokens:
                                keyword_score = max(keyword_score, 0.85)
                        elif sec == "hazop_risk_assessment_worksheets":
                            if {"hazop", "deviation", "hazard", "nodal", "consequence", "safeguard", "risk", "node"} & query_tokens:
                                keyword_score = max(keyword_score, 0.85)
                        elif sec == "sop_and_safety_procedures":
                            if {"sop", "procedure", "mitigation", "steps", "protective", "ppe", "controlled"} & query_tokens:
                                keyword_score = max(keyword_score, 0.85)
                        elif sec == "maintenance_work_orders":
                            if {"work", "order", "wo", "maintenance", "repair", "overhaul", "job", "spare", "parts", "sap"} & query_tokens:
                                keyword_score = max(keyword_score, 0.85)
                        elif sec == "cause_and_effect_sis_matrix":
                            if {"interlock", "sis", "esd", "trip", "sil", "voting", "sensor"} & query_tokens:
                                keyword_score = max(keyword_score, 0.85)
                        elif sec == "line_lists_and_tag_registry":
                            if {"equipment", "tag", "metallurgy", "piping", "spec", "design", "operating", "column", "compressor", "vessel", "pump", "valve"} & query_tokens:
                                keyword_score = max(keyword_score, 0.8)

                        hybrid_score = (VECTOR_WEIGHT * vector_sim) + (KEYWORD_WEIGHT * keyword_score)
                        if keyword_score >= 0.85:
                            hybrid_score = max(hybrid_score, keyword_score)

                        found.append({
                            "id": doc_id,
                            "document": doc_text,
                            "metadata": meta,
                            "distance": round(distance, 4),
                            "similarity": round(hybrid_score, 4),
                            "vector_similarity": round(vector_sim, 4),
                            "keyword_score": round(keyword_score, 4),
                            "embedding_lane": lane.name,
                        })
                return found

            candidates = _query_and_collect(where_filter)
            if exact_matches:
                candidates = exact_matches + candidates
            if section_matches:
                candidates = section_matches + candidates

            # If owner filter was restrictive and found fewer than k results, fallback to global/unowned
            # (organization scope is kept: never mix in another company's data)
            if owner and len(candidates) < k:
                more = _query_and_collect(org_clause)
                candidates.extend(more)

            # Keep identical content from different companies distinct.
            seen_records = set()
            unique_candidates = []
            for c in candidates:
                meta = c.get("metadata") or {}
                if scope and meta.get("organization") not in scope:
                    continue
                if owner and meta.get("owner") and meta["owner"] != owner:
                    continue
                if not _chunk_allowed_for_user(meta, owner):
                    continue
                rec_key = (meta.get("organization"), meta.get("record_id") or c["document"].strip())
                if rec_key in seen_records:
                    continue
                seen_records.add(rec_key)
                unique_candidates.append(c)

            unique_candidates.sort(key=lambda c: c["similarity"], reverse=True)
            top = unique_candidates[:k]
            logger.info(f"Hybrid search for '{query[:60]}': {len(top)} unique results (from {len(candidates)} candidates)")
            return top

        except Exception as e:
            # The collection may have been deleted/recreated by another process
            # (e.g. `index_documents.py --rebuild` while the app is running).
            # Reconnect once and retry instead of failing until a restart.
            msg = str(e).lower()
            if not getattr(self, "_reconnecting", False) and (
                "does not exist" in msg or "not found" in msg or "notfound" in type(e).__name__.lower()
            ):
                logger.warning("RAG collection changed underneath us (%s); reconnecting", e)
                self._reconnecting = True
                try:
                    if self._initialize_system():
                        return self.search(original_query, k, owner=owner, organization=organization)
                finally:
                    self._reconnecting = False
            logger.error(f"search failed: {e}")
            return self._keyword_search_fallback(original_query, k, owner=owner, organization=organization)

    def _keyword_search_fallback(
        self, query: str, k: int = 5, owner: Optional[str] = None, organization: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        try:
            if not self._active_collections():
                return []

            from core.org_profile import search_scope
            query, scope = search_scope(query, organization=organization)
            if not query or scope == ():
                return []
            query_words = query.lower().split()
            scored = []
            for lane_name, collection in self._active_collections():
                if collection.count() == 0:
                    continue
                filters = {}
                if scope:
                    filters["where"] = {"organization": scope[0] if len(scope) == 1 else {"$in": list(scope)}}
                all_docs = collection.get(include=["documents", "metadatas"], **filters)
                if not all_docs["ids"]:
                    continue
                for i, doc in enumerate(all_docs["documents"]):
                    meta = all_docs["metadatas"][i] or {}
                    if owner:
                        doc_owner = meta.get("owner")
                        if doc_owner:
                            if doc_owner != owner:
                                continue
                        elif not meta.get("organization"):
                            continue
                    if scope and (meta or {}).get("organization") not in scope:
                        continue
                    if not _chunk_allowed_for_user(meta, owner):
                        continue
                    doc_lower = doc.lower()
                    score = sum(1 for w in query_words if w in doc_lower)
                    if score > 0:
                        scored.append({
                            "id": all_docs["ids"][i],
                            "document": doc,
                            "metadata": meta,
                            "distance": 0,
                            "similarity": score,
                            "search_type": "keyword_fallback",
                            "embedding_lane": lane_name,
                        })

            scored.sort(key=lambda x: x["similarity"], reverse=True)
            return dedupe_results(scored, limit=k)
        except Exception as e:
            logger.error(f"keyword fallback failed: {e}")
            return []

    # ------------------------------------------------------------------
    # Index management
    # ------------------------------------------------------------------

    def rebuild_index(self) -> bool:
        try:
            from src.chroma_client import get_chroma_client
            client = get_chroma_client()
            try:
                client.delete_collection(COLLECTION_NAME)
            except Exception:
                pass
            for name in (
                collection_name(COLLECTION_NAME, LANE_CUSTOM),
                collection_name(COLLECTION_NAME, LANE_FASTEMBED),
            ):
                try:
                    client.delete_collection(name)
                except Exception:
                    pass
            # Rebuild means empty current lanes. Clear the legacy unsuffixed
            # collection too so startup migration cannot resurrect stale docs.
            self._lanes = build_embedding_lanes(COLLECTION_NAME)
            self._collection = next(
                (lane.collection for lane in self._lanes if lane.name == LANE_FASTEMBED),
                self._lanes[0].collection if self._lanes else None,
            )
            if not self._lanes:
                raise RuntimeError("No embedding lanes available after rebuild")
            self._healthy = True
            return True
        except Exception as e:
            logger.error(f"rebuild_index failed: {e}")
            self._healthy = False
            return False

    def get_stats(self) -> Dict[str, Any]:
        if not self.healthy:
            return {"error": "Collection not initialized"}
        try:
            return {
                "document_count": lane_count(self._lanes),
                "embedding_model": f"{self._lanes[0].model} @ {self._lanes[0].url}" if self._lanes else "N/A",
                "persist_directory": self.persist_directory,
                "collection_name": COLLECTION_NAME,
                "embedding_lanes": [lane.stats() for lane in self._lanes],
                "healthy": True,
            }
        except Exception as e:
            logger.error(f"get_stats failed: {e}")
            return {"error": str(e), "healthy": False}

    # ------------------------------------------------------------------
    # Directory indexing
    # ------------------------------------------------------------------

    def _build_file_documents(
        self,
        fpath: str,
        *,
        owner: Optional[str] = None,
        organization: Optional[str] = None,
        vault: Optional[str] = None,
        clearance: Optional[str] = None,
        original_filename: Optional[str] = None,
        directory: Optional[str] = None,
        chunk_size: int = 1000,
    ) -> List[tuple]:
        """Extract and chunk (or record-parse) a single file into ``(text, metadata)`` pairs."""
        fname = original_filename or os.path.basename(fpath)
        root = directory or os.path.dirname(fpath)
        ext = Path(fname).suffix.lower()

        from src.markitdown_runtime import MARKITDOWN_EXTS
        from src import personal_docs

        sidecar_vault, sidecar_clearance = resolve_kb_file_security(fpath)
        eff_vault = (vault or sidecar_vault or "").strip().lower() or None
        eff_clearance = (clearance or sidecar_clearance or "").strip().upper() or None

        org_slug = organization if organization is not None else self._organization_for(fpath, root)
        base_meta: Dict[str, Any] = {
            "source": fpath,
            "filename": fname,
            "directory": root,
            "type": ext,
        }
        if org_slug:
            base_meta["organization"] = org_slug
        if owner:
            base_meta["owner"] = owner
        if eff_vault:
            base_meta["vault"] = eff_vault
        if eff_clearance:
            base_meta["clearance"] = eff_clearance

        # Structured JSON/CSV: one RAG document per row/record.
        if ext in (".json", ".csv"):
            with open(fpath, "r", encoding="utf-8-sig", errors="replace") as f:
                content = f.read()
            if not content or not content.strip():
                return []
            parser = _parse_structured_json_records if ext == ".json" else _parse_structured_csv_records
            structured_docs = parser(
                content=content,
                filename=fname,
                source_path=fpath,
                owner=owner,
                organization=org_slug or "default",
                org_label=self._organization_label(org_slug or "default"),
            )
            if structured_docs:
                if eff_vault or eff_clearance:
                    for _doc_text, doc_meta in structured_docs:
                        if eff_vault:
                            doc_meta["vault"] = eff_vault
                        if eff_clearance:
                            doc_meta["clearance"] = eff_clearance
                logger.info("Indexing structured %s: %d records", fname, len(structured_docs))
                return structured_docs
            chunks = self._split_into_chunks(content, chunk_size=chunk_size)
            return [(chunk, {**base_meta, "chunk_id": i}) for i, chunk in enumerate(chunks)]

        # PDF: preserve 1-based page_number metadata when extract_pdf_text isn't mocked.
        if ext == ".pdf":
            if personal_docs.extract_pdf_text is personal_docs._DEFAULT_EXTRACT_PDF_TEXT:
                pages = personal_docs.extract_pdf_pages(fpath)
                if not pages:
                    return []
                docs: List[tuple] = []
                chunk_idx = 0
                for page_num, page_text in pages:
                    for chunk in self._split_into_chunks(page_text, chunk_size=chunk_size):
                        docs.append((chunk, {**base_meta, "chunk_id": chunk_idx, "page_number": page_num}))
                        chunk_idx += 1
                logger.info("Indexing PDF %s: %d chunks across %d page(s)", fname, len(docs), len(pages))
                return docs
            content = personal_docs.extract_pdf_text(fpath)
            if not content or not content.strip():
                return []
            chunks = self._split_into_chunks(content, chunk_size=chunk_size)
            return [(chunk, {**base_meta, "chunk_id": i}) for i, chunk in enumerate(chunks)]

        # Office / EPUB via markitdown
        if ext in MARKITDOWN_EXTS:
            content = personal_docs.extract_office_text(fpath)
            if not content or not content.strip():
                return []
            chunks = self._split_into_chunks(content, chunk_size=chunk_size)
            logger.info("Indexing office doc %s: %d chunks", fname, len(chunks))
            return [(chunk, {**base_meta, "chunk_id": i}) for i, chunk in enumerate(chunks)]

        # Plain text / code / markdown
        with open(fpath, "r", encoding="utf-8-sig", errors="replace") as f:
            content = f.read()
        if not content or not content.strip():
            return []
        chunks = self._split_into_chunks(content, chunk_size=chunk_size)
        logger.info("Indexing %s: %d chunks", fname, len(chunks))
        return [(chunk, {**base_meta, "chunk_id": i}) for i, chunk in enumerate(chunks)]

    def index_file(
        self,
        file_path: str,
        *,
        owner: Optional[str] = None,
        organization: Optional[str] = None,
        vault: Optional[str] = None,
        clearance: Optional[str] = None,
        original_filename: Optional[str] = None,
        directory: Optional[str] = None,
        chunk_size: int = 1000,
    ) -> Dict[str, Any]:
        """Extract and index a single file using the unified pipeline."""
        docs = self._build_file_documents(
            file_path,
            owner=owner,
            organization=organization,
            vault=vault,
            clearance=clearance,
            original_filename=original_filename,
            directory=directory,
            chunk_size=chunk_size,
        )
        if not docs:
            return {"success": False, "indexed_count": 0, "failed_count": 1, "message": "No extractable text"}

        indexed = 0
        failed = 0
        batch_size = 100
        for start in range(0, len(docs), batch_size):
            batch = docs[start:start + batch_size]
            res = self.add_documents_batch(batch)
            if res.get("success"):
                indexed += res.get("added_count", 0)
                failed += res.get("failed_count", 0)
            else:
                failed += len(batch)
        return {
            "success": indexed > 0 and failed == 0,
            "indexed_count": indexed,
            "failed_count": failed,
        }

    def index_personal_documents(
        self, directory: str, file_extensions: Optional[set] = None, owner: Optional[str] = None
    ) -> Dict[str, Any]:
        if file_extensions is None:
            file_extensions = DEFAULT_FILE_EXTENSIONS

        indexed = 0
        failed = 0
        batch = []
        batch_size = 100

        try:
            from core.org_profile import knowledge_base_dir, validate_company_folders
            kb = knowledge_base_dir()
            if Path(directory).absolute().is_relative_to(Path(kb)):
                validate_company_folders(kb)
            for root, dirs, files in os.walk(directory):
                prune_index_dirs(dirs)

                for fname in files:
                    if not is_indexable_file(fname):
                        continue

                    fpath = os.path.join(root, fname)
                    ext = Path(fname).suffix.lower()

                    if ext not in file_extensions:
                        continue

                    try:
                        docs = self._build_file_documents(
                            fpath,
                            owner=owner,
                            directory=root,
                        )
                        if not docs:
                            continue

                        for document_text, document_meta in docs:
                            batch.append((document_text, document_meta))
                            if len(batch) >= batch_size:
                                result = self.add_documents_batch(batch)
                                if result.get("success"):
                                    indexed += result.get("added_count", 0)
                                    failed += result.get("failed_count", 0)
                                else:
                                    failed += len(batch)
                                logger.info(
                                    "RAG progress: %d chunks added, %d failed",
                                    indexed,
                                    failed,
                                )
                                batch = []

                    except Exception as e:
                        logger.error(f"index {fpath}: {e}")
                        failed += 1

            # Process remaining chunks
            if batch:
                result = self.add_documents_batch(batch)

                if result.get("success"):
                    indexed += result.get("added_count", 0)
                    failed += result.get("failed_count", 0)
                else:
                    failed += len(batch)

            return {
                'success': True,
                'indexed_count': indexed,
                'failed_count': failed,
                'message': f'Indexed {indexed} chunks from {directory}',
            }

        except Exception as e:
            logger.error(f"index_personal_documents {directory}: {e}")
            return {
                'success': False,
                'indexed_count': indexed,
                'failed_count': failed,
                'message': str(e)
            }

    def remove_directory(self, directory: str) -> Dict[str, Any]:
        """Remove all chunks under ``directory`` (recursively), and nothing else.

        Selection is a Python-side path-boundary match on each chunk's stored
        ``source`` full path, NOT a Chroma metadata ``where`` filter. No Chroma
        metadata operator selects a scalar string by path prefix (``$contains``
        targets document content / list membership, not a ``source`` substring),
        and a plain substring would over-delete siblings — removing ``/docs``
        must not touch ``/docs2`` or ``/docs_personal``. We therefore match
        ``source == directory`` or ``source`` startswith ``directory + os.sep``,
        the same boundary rule add_directory uses for exclusions. ``directory``
        is abspath-normalized so it matches the absolute ``source`` that indexing
        always stores, regardless of how the caller passed it in.
        """
        if not self.healthy:
            return {"success": False, "message": "Collection not initialized"}
        directory = os.path.abspath(directory)
        try:
            removed_ids = set()
            for _lane_name, collection in self._collections_for_delete():
                results = collection.get(include=["metadatas"])
                ids = []
                for i, m in enumerate(results["metadatas"]):
                    if not isinstance(m, dict) or not isinstance(m.get("source"), str):
                        continue
                    src = os.path.abspath(m["source"])
                    if (
                        src == directory
                        or src.startswith(directory + os.sep)
                        or m["source"] == directory
                        or m["source"].startswith(directory + os.sep)
                    ):
                        ids.append(results["ids"][i])
                if ids:
                    collection.delete(ids=ids)
                    removed_ids.update(ids)
            if not removed_ids:
                return {"success": True, "removed_count": 0, "message": "No docs found"}

            n = len(removed_ids)
            logger.info(f"Removed {n} chunks from {directory}")
            return {"success": True, "removed_count": n, "message": f"Removed {n} chunks"}
        except Exception as e:
            logger.error(f"remove_directory {directory}: {e}")
            return {"success": False, "message": str(e)}

    def reindex_directory(
        self, directory: str, file_extensions: Optional[set] = None
    ) -> Dict[str, Any]:
        remove_result = self.remove_directory(directory)
        if not remove_result.get("success"):
            return remove_result
        index_result = self.index_personal_documents(directory, file_extensions)
        return {
            "success": index_result.get("success", False),
            "message": (
                f"Re-index for {directory}: removed {remove_result.get('removed_count', 0)}, "
                f"{index_result.get('message', '')}"
            ),
            "removed_count": remove_result.get("removed_count", 0),
            "indexed_count": index_result.get("indexed_count", 0),
            "failed_count": index_result.get("failed_count", 0),
        }

    # ------------------------------------------------------------------
    # Sentence-boundary-aware chunking
    # ------------------------------------------------------------------

    def _split_into_chunks(
        self, text: str, chunk_size: int = 1000, overlap: int = 200
    ) -> List[str]:
        if not text:
            return []
        if len(text) <= chunk_size:
            return [text]

        # Split into sentences first
        sentences = re.split(r'(?<=[.!?])\s+|\n{2,}', text)
        sentences = [s.strip() for s in sentences if s.strip()]

        chunks: List[str] = []
        current_chunk: List[str] = []
        current_len = 0

        for sentence in sentences:
            sent_len = len(sentence)

            # If a single sentence exceeds chunk_size, split it by character
            if sent_len > chunk_size:
                # Flush current chunk first
                if current_chunk:
                    chunks.append(' '.join(current_chunk))
                    current_chunk = []
                    current_len = 0

                # Hard-split the long sentence
                for start in range(0, sent_len, chunk_size - overlap):
                    chunks.append(sentence[start:start + chunk_size])
                continue

            if current_len + sent_len + 1 > chunk_size and current_chunk:
                chunks.append(' '.join(current_chunk))
                # Keep last few sentences for overlap
                overlap_sentences: List[str] = []
                overlap_len = 0
                for s in reversed(current_chunk):
                    if overlap_len + len(s) > overlap:
                        break
                    overlap_sentences.insert(0, s)
                    overlap_len += len(s) + 1
                current_chunk = overlap_sentences
                current_len = sum(len(s) for s in current_chunk) + max(0, len(current_chunk) - 1)

            current_chunk.append(sentence)
            current_len += sent_len + (1 if current_len > 0 else 0)

        if current_chunk:
            chunks.append(' '.join(current_chunk))

        return chunks if chunks else [text]

    # ------------------------------------------------------------------
    # Delete by metadata
    # ------------------------------------------------------------------

    def delete_by_source(self, source: str) -> int:
        """Remove all chunks whose metadata['source'] matches *source*.
        Returns the number of removed chunks."""
        if not self.healthy:
            return 0
        try:
            removed_ids = set()
            for _lane_name, collection in self._collections_for_delete():
                results = collection.get(
                    where={"source": source},
                    include=[],
                )
                ids = results.get("ids", [])
                if ids:
                    collection.delete(ids=ids)
                    removed_ids.update(ids)
            logger.info(f"Deleted {len(removed_ids)} chunks for source={source}")
            return len(removed_ids)
        except Exception as e:
            logger.error(f"delete_by_source failed: {e}")
            return 0

    # ------------------------------------------------------------------
    # Convenience
    # ------------------------------------------------------------------

    def retrieve(self, query: str, k: int = 5) -> List[str]:
        return [r['document'] for r in self.search(query, k)]
