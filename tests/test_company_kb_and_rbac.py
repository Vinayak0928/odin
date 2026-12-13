"""Tests for shared Company Knowledge Base upload/delete, unified extraction,
departmental vault/clearance RAG enforcement, and configurable RAG citations."""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from core.auth import AuthManager
from routes import company_kb_routes, personal_routes
from src import personal_docs
from src.chat_processor import ChatProcessor
from src.rag_vector import VectorRAG
from tests.helpers.embedding_lanes import FakeChroma, FakeEmbedder, patch_chroma


class _Upload:
    def __init__(self, filename: str, payload: bytes):
        self.filename = filename
        self._payload = payload

    async def read(self, limit: int):
        return self._payload[:limit]


def _make_auth(tmp_path, monkeypatch):
    auth_file = str(tmp_path / "auth.json")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr("src.constants.AUTH_FILE", auth_file)
    auth = AuthManager(auth_path=auth_file)
    auth.setup("admin", "AdminPass123!")
    auth.create_user(
        "eng_alice",
        "EngPass123!",
        is_admin=False,
        department="PROCESS_ENGINEERING",
        clearance="RESTRICTED_ENGINEERING",
    )
    auth.create_user(
        "op_bob",
        "OpPass123!",
        is_admin=False,
        department="GENERAL_OPERATIONS",
        clearance="UNCLASSIFIED",
    )
    return auth


def _make_rag(tmp_path, monkeypatch):
    import src.embedding_lanes as lanes
    patch_chroma(monkeypatch, FakeChroma())
    monkeypatch.setattr(lanes, "_load_custom_endpoint", lambda: {})
    monkeypatch.setattr(lanes, "_build_fastembed_client", lambda: FakeEmbedder(4, "mini", "local"))
    return VectorRAG(str(tmp_path / "chroma"))


def _req(user: str, auth_mgr):
    return SimpleNamespace(
        state=SimpleNamespace(current_user=user),
        app=SimpleNamespace(state=SimpleNamespace(auth_manager=auth_mgr)),
        client=SimpleNamespace(host="127.0.0.1"),
        headers={},
    )


def _route(router, path: str, method: str):
    for r in router.routes:
        if getattr(r, "path", "") == path and method in getattr(r, "methods", set()):
            return r.endpoint
    raise AssertionError(f"Route {method} {path} not found")


def test_company_kb_upload_shared_and_vault_clearance_filtered(tmp_path, monkeypatch):
    kb_dir = tmp_path / "knowledge_base"
    kb_dir.mkdir()
    monkeypatch.setenv("ODIN_KNOWLEDGE_BASE_DIR", str(kb_dir))
    monkeypatch.setenv("ORG_NAME", "Acme")
    monkeypatch.delenv("ODIN_ACTIVE_ORGANIZATION", raising=False)

    auth = _make_auth(tmp_path, monkeypatch)
    rag = _make_rag(tmp_path, monkeypatch)
    from src.rag_manager import RAGManager
    mgr = RAGManager.__new__(RAGManager)
    mgr.vector_rag = rag
    monkeypatch.setattr(company_kb_routes, "get_rag_manager", lambda: mgr)

    router = company_kb_routes.setup_company_kb_routes()
    upload_ep = _route(router, "/api/company-kb/upload", "POST")
    files_ep = _route(router, "/api/company-kb/files", "GET")
    delete_ep = _route(router, "/api/company-kb/file", "DELETE")

    # Non-admin cannot pass require_admin guard on company KB upload
    from core.middleware import require_admin
    with pytest.raises(HTTPException) as exc:
        require_admin(_req("op_bob", auth))
    assert exc.value.status_code == 403

    # Admin uploads one general SOP, one restricted P&ID doc, and one secret executive memo
    res1 = asyncio.run(
        upload_ep(
            request=_req("admin", auth),
            files=[_Upload("sop.txt", b"Lockout tagout general SOP procedure for employees.")],
            organization="acme",
            vault="general_sops",
            clearance="UNCLASSIFIED",
            background=False,
            user="admin",
            _admin=None,
        )
    )
    assert res1["success"] is True
    assert res1["indexed_count"] >= 1

    res2 = asyncio.run(
        upload_ep(
            request=_req("admin", auth),
            files=[_Upload("pid_loop.txt", b"Control loop FIC-101 design pressure restricted engineering.")],
            organization="acme",
            vault="pids",
            clearance="RESTRICTED_ENGINEERING",
            background=False,
            user="admin",
            _admin=None,
        )
    )
    assert res2["success"] is True

    res3 = asyncio.run(
        upload_ep(
            request=_req("admin", auth),
            files=[_Upload("board.txt", b"Executive board acquisition memo secret strategy.")],
            organization="acme",
            vault="board_memos",
            clearance="SECRET_EXECUTIVE",
            background=False,
            user="admin",
            _admin=None,
        )
    )
    assert res3["success"] is True

    # Verify RAG retrieval enforces vault & clearance per employee
    bob_hits = rag.search("memo procedure design pressure", k=10, owner="op_bob")
    assert {h["metadata"]["filename"] for h in bob_hits} == {"sop.txt"}

    alice_hits = rag.search("memo procedure design pressure", k=10, owner="eng_alice")
    assert {h["metadata"]["filename"] for h in alice_hits} == {"sop.txt", "pid_loop.txt"}

    admin_hits = rag.search("memo procedure design pressure", k=10, owner="admin")
    assert {h["metadata"]["filename"] for h in admin_hits} == {"sop.txt", "pid_loop.txt", "board.txt"}

    # Verify keyword fallback also enforces vault & clearance
    bob_kw = rag._keyword_search_fallback("secret board memo", k=10, owner="op_bob")
    assert bob_kw == []
    admin_kw = rag._keyword_search_fallback("secret board memo", k=10, owner="admin")
    assert len(admin_kw) == 1

    # Verify /files listing filters by employee clearance & vault
    bob_list = files_ep(request=_req("op_bob", auth), user="op_bob")
    assert [f["name"] for f in bob_list["files"]] == ["sop.txt"]
    assert "path" not in bob_list["files"][0]

    alice_list = files_ep(request=_req("eng_alice", auth), user="eng_alice")
    assert {f["name"] for f in alice_list["files"]} == {"pid_loop.txt", "sop.txt"}

    # Verify deletion removes file and chunks, and refuses path escape
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            delete_ep(
                request=_req("admin", auth),
                filepath=str(tmp_path / "outside.txt"),
                user="admin",
                _admin=None,
            )
        )
    assert exc.value.status_code == 403

    del_res = asyncio.run(
        delete_ep(
            request=_req("admin", auth),
            filepath=str(kb_dir / "acme" / "board.txt"),
            user="admin",
            _admin=None,
        )
    )
    assert del_res["deleted_from_disk"] is True
    assert del_res["removed_chunks"] >= 1
    assert not (kb_dir / "acme" / "board.txt").exists()


def test_unified_office_and_pdf_page_indexing(tmp_path, monkeypatch):
    kb_dir = tmp_path / "kb"
    kb_dir.mkdir()
    monkeypatch.setenv("ODIN_KNOWLEDGE_BASE_DIR", str(kb_dir))
    monkeypatch.setenv("ORG_NAME", "Acme")

    rag = _make_rag(tmp_path, monkeypatch)

    # Office extraction (.docx)
    docx_file = kb_dir / "acme" / "handbook.docx"
    docx_file.parent.mkdir(parents=True)
    docx_file.write_bytes(b"PK fake docx")
    monkeypatch.setattr(personal_docs, "extract_office_text", lambda p: "Paid leave is 20 days per year.")

    res_doc = rag.index_file(str(docx_file), organization="acme", vault="general_sops", clearance="UNCLASSIFIED")
    assert res_doc["success"] is True
    hits_doc = rag.search("paid leave", k=5)
    assert any("20 days" in h["document"] for h in hits_doc)

    # PDF page metadata extraction
    pdf_file = kb_dir / "acme" / "manual.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setattr(
        personal_docs,
        "extract_pdf_pages",
        lambda p: [(1, "Introductory overview page."), (7, "Emergency shutdown valve ESV-401 reset steps.")],
    )
    res_pdf = rag.index_file(str(pdf_file), organization="acme")
    assert res_pdf["success"] is True
    hits_pdf = rag.search("ESV-401 reset steps", k=5)
    assert any(h["metadata"].get("page_number") == 7 for h in hits_pdf)


def test_chat_processor_rag_budget_and_page_citations(monkeypatch):
    monkeypatch.setenv("RAG_TOP_K", "5")
    monkeypatch.setenv("RAG_MAX_RESULTS", "4")
    monkeypatch.setenv("RAG_CHUNK_MAX_CHARS", "1500")
    monkeypatch.setenv("RAG_CONTEXT_MAX_CHARS", "5000")

    fake_rag = MagicMock()
    fake_rag.search.return_value = [
        {
            "document": "Valve ESV-401 reset procedure details.",
            "similarity": 0.91,
            "metadata": {
                "filename": "manual.pdf",
                "organization": "acme",
                "page_number": 7,
                "vault": "general_sops",
            },
        }
    ]
    cp = ChatProcessor(None, SimpleNamespace(rag_manager=fake_rag))
    preface, sources, _ = cp.build_context_preface("How to reset ESV-401?", None, use_memory=False)
    fake_rag.search.assert_called_once_with("How to reset ESV-401?", k=5, owner=None)
    assert sources[0]["page_number"] == 7
    assert sources[0]["vault"] == "general_sops"
    assert "page: 7" in str(preface)


def test_personal_list_scopes_non_admin_to_own_uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(personal_routes, "UPLOADS_DIR", str(tmp_path))
    monkeypatch.setenv("AUTH_ENABLED", "true")

    alice_dir = tmp_path / "alice"
    bob_dir = tmp_path / "bob"
    alice_dir.mkdir()
    bob_dir.mkdir()
    (alice_dir / "alice_note.txt").write_text("alice", encoding="utf-8")
    (bob_dir / "bob_secret.txt").write_text("bob", encoding="utf-8")

    class _AuthMgr:
        def is_admin(self, u):
            return u == "admin"

        def get_privileges(self, u):
            return {"can_use_documents": True}

    req = SimpleNamespace(
        state=SimpleNamespace(current_user="alice"),
        app=SimpleNamespace(state=SimpleNamespace(auth_manager=_AuthMgr())),
        client=SimpleNamespace(host="127.0.0.1"),
    )
    router = personal_routes.setup_personal_routes(
        SimpleNamespace(index=[{"name": "global", "size": 10, "path": "/tmp/global"}], get_indexed_directories=lambda: ["/tmp"]),
        None,
        True,
    )
    list_ep = _route(router, "/api/personal", "GET")
    out = list_ep(request=req, owner="alice")
    assert [f["name"] for f in out["files"]] == ["alice_note.txt"]
    assert out["directories"] == []
