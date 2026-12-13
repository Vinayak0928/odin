"""Company filtering from folder ingestion through chat prompt assembly."""
from types import SimpleNamespace

import pytest

from core.org_profile import organization_from_path, search_scope
from src.rag_vector import VectorRAG
from tests.helpers.embedding_lanes import FakeChroma, FakeEmbedder, patch_chroma


@pytest.fixture
def kb(tmp_path, monkeypatch):
    root = tmp_path / "Company files"
    root.mkdir()
    monkeypatch.setenv("ODIN_KNOWLEDGE_BASE_DIR", str(root))
    monkeypatch.setenv("ORG_NAME", "Example")
    monkeypatch.delenv("ODIN_ACTIVE_ORGANIZATION", raising=False)
    for name in ("Acme Power", "Acme", "Beta"):
        (root / name).mkdir()
    return root


@pytest.fixture
def rag(kb, monkeypatch):
    import src.embedding_lanes as lanes
    patch_chroma(monkeypatch, FakeChroma())
    monkeypatch.setattr(lanes, "_load_custom_endpoint", lambda: {})
    monkeypatch.setattr(lanes, "_build_fastembed_client", lambda: FakeEmbedder(4, "mini", "local"))
    return VectorRAG(str(kb.parent / "index"))


def test_resolve(kb, monkeypatch):
    assert search_scope("Acme Power policy")[1] == ("acme_power",)
    assert search_scope("Acme Power vs Beta")[1] == ("acme_power", "beta")
    assert search_scope("#ACME-Power Beta EMP-42") == ("Beta EMP-42", ("acme_power",))
    assert search_scope("#Acme #beta policy")[1] == ("acme", "beta")
    assert search_scope("ordinary question")[1] is None
    sample = kb / "mrpl_refinery_300page_corpus.json"
    assert organization_from_path(str(sample), str(kb)) == "mrpl"
    monkeypatch.setenv("ODIN_ACTIVE_ORGANIZATION", "Acme")
    assert search_scope("#beta policy")[1] == ()
    assert search_scope("policy", organization="beta")[1] == ()


def test_separate_batches_and_chat(kb, rag):
    from src.chat_processor import ChatProcessor
    for name in ("Acme Power", "Beta"):
        folder = kb / name
        (folder / "same.txt").write_text("Identical policy text", encoding="utf8")
        (folder / "hr.CSV").write_text("employee_id,office\nEMP-42," + name, encoding="utf-8-sig")
        assert rag.index_personal_documents(str(folder))["indexed_count"] == 2
    assert rag.collection.count() == 4
    assert not rag.search("#missing policy")
    assert not rag.search("#beta")
    assert not rag.search("#beta policy", organization="acme")
    assert {r["metadata"]["organization"] for r in rag.search("#beta policy")} == {"beta"}
    chat = ChatProcessor(None, SimpleNamespace(rag_manager=rag))
    preface, sources, _ = chat.build_context_preface("#acme_power EMP-42", None, use_memory=False, owner="sam")
    assert {s["organization"] for s in sources} == {"acme_power"}
    assert "EMP-42" in str(preface) and "Beta" not in str(preface)


def test_fallback_and_legacy(kb, rag, monkeypatch):
    from src.personal_docs import retrieve_personal
    assert rag.add_document("policy legacy", {"source": "old"})
    assert not rag.search("#acme policy")
    assert not retrieve_personal([{"chunks": ["policy legacy"]}], "#acme policy", rag_manager=rag)
    for name in ("acme", "beta", "third"):
        assert rag.add_document("policy " + name, {"organization": name})
    def fail(*args, **kwargs):
        raise RuntimeError("offline")
    monkeypatch.setattr("src.rag_vector.query_lanes", fail)
    rows = rag.search("#acme #beta policy")
    assert {r["document"] for r in rows} == {"policy acme", "policy beta"}
    assert not rag.search("#missing policy")


def test_no_rebuild_with_empty_input(kb, monkeypatch):
    from scripts import index_documents
    monkeypatch.setattr(index_documents, "load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setattr("sys.argv", ["index_documents.py", "--rebuild"])
    (kb / ".hidden.txt").write_text("skip")
    assert index_documents.main() == 1


def test_ambiguous_folders_stop_indexing(kb, rag):
    (kb / "acme-power").mkdir()
    (kb / "Acme Power" / "file.txt").write_text("sample")
    result = rag.index_personal_documents(str(kb))
    assert not result["success"]
    assert "both map to #acme_power" in result["message"]
    assert rag.collection.count() == 0
