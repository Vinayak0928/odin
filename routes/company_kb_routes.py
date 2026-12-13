# routes/company_kb_routes.py
"""Routes for managing the shared, organization-scoped Company Knowledge Base."""
from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool

from core.auth import AuthManager, CLEARANCE_LEVELS
from core.middleware import require_admin
from core.org_profile import (
    env_str,
    get_org_profile,
    knowledge_base_dir,
    known_organizations,
    organization_from_path,
    slugify,
    validate_company_folders,
)
from src.auth_helpers import require_user
from src.index_walk import is_indexable_file, prune_index_dirs
from src.rag_singleton import get_rag_manager
from src.rag_vector import (
    DEFAULT_FILE_EXTENSIONS,
    remove_kb_file_metadata,
    resolve_kb_file_security,
    write_kb_file_metadata,
)
from src.upload_handler import secure_filename
from src.upload_limits import PERSONAL_UPLOAD_MAX_BYTES

logger = logging.getLogger(__name__)

_MAX_JOBS_RETAINED = 30


def _audit_kb_event(request: Request, user: str, action: str, details: Dict[str, Any]) -> None:
    try:
        from core.audit_merkle import get_audit_log
        auth_mgr = getattr(request.app.state, "auth_manager", None) or AuthManager()
        dept = auth_mgr.get_user_department(user) if user else "EXECUTIVE_MANAGEMENT"
        get_audit_log().record_event(
            user=user or "admin",
            department=dept,
            action=action,
            details=details,
        )
    except Exception as exc:
        logger.debug("Audit record skipped for %s: %s", action, exc)


def _normalize_org_slug(organization: Optional[str]) -> str:
    raw = (organization or "").strip()
    if not raw:
        raw = env_str("ODIN_ACTIVE_ORGANIZATION") or get_org_profile().slug
    return slugify(raw)


def _normalize_vault(vault: Optional[str]) -> str:
    val = (vault or "general").strip().lower()
    if val in ("general", "public", "unrestricted", ""):
        return "general"
    known = set(AuthManager.all_known_vaults())
    if val not in known:
        raise HTTPException(400, f"Unknown vault '{val}'. Valid vaults: general, {', '.join(sorted(known))}")
    return val


def _normalize_clearance(clearance: Optional[str]) -> str:
    val = (clearance or "UNCLASSIFIED").strip().upper()
    if val not in CLEARANCE_LEVELS:
        raise HTTPException(400, f"Invalid clearance '{val}'. Valid: {', '.join(CLEARANCE_LEVELS.keys())}")
    return val


def _resolve_kb_target(kb_root: str, org_slug: str, original_name: Optional[str]) -> tuple[str, str]:
    """Resolve a confined target path inside ``<kb_root>/<org_slug>/``."""
    base_real = os.path.realpath(kb_root)
    os.makedirs(base_real, exist_ok=True)
    org_dir = os.path.realpath(os.path.join(base_real, org_slug))
    if os.path.commonpath([org_dir, base_real]) != base_real:
        raise HTTPException(400, "Invalid organization folder")
    os.makedirs(org_dir, exist_ok=True)

    safe_name = secure_filename(os.path.basename(original_name or "document.txt"))
    if not safe_name or safe_name.startswith("."):
        safe_name = "document.txt"

    ext = Path(safe_name).suffix.lower()
    if ext not in DEFAULT_FILE_EXTENSIONS:
        raise HTTPException(
            400,
            f"Unsupported file type '{ext or 'none'}' for {safe_name}. Supported: {', '.join(sorted(DEFAULT_FILE_EXTENSIONS))}",
        )

    target_path = os.path.realpath(os.path.join(org_dir, safe_name))
    if os.path.commonpath([target_path, org_dir]) != org_dir:
        raise HTTPException(400, "Invalid filename")
    return target_path, safe_name


def _resolve_existing_kb_file(kb_root: str, filepath: str) -> str:
    """Resolve an existing file path strictly inside ``knowledge_base_dir()``."""
    if not filepath:
        raise HTTPException(400, "filepath is required")
    base_real = os.path.realpath(kb_root)
    candidate = filepath if os.path.isabs(filepath) else os.path.join(base_real, filepath)
    target_real = os.path.realpath(candidate)
    try:
        in_base = target_real != base_real and os.path.commonpath([target_real, base_real]) == base_real
    except ValueError:
        in_base = False
    if not in_base:
        raise HTTPException(403, "File must be inside the Company Knowledge Base directory")
    return target_real


def setup_company_kb_routes() -> APIRouter:
    """Create and configure routes for the shared Company Knowledge Base."""
    router = APIRouter(prefix="/api/company-kb", tags=["company-kb"])

    _kb_job_lock = asyncio.Lock()
    _jobs: Dict[str, Dict[str, Any]] = {}
    _background_tasks: set[asyncio.Task] = set()

    def _prune_jobs() -> None:
        if len(_jobs) <= _MAX_JOBS_RETAINED:
            return
        ordered = sorted(_jobs.items(), key=lambda kv: kv[1].get("created_at", 0))
        for jid, job in ordered[:-_MAX_JOBS_RETAINED]:
            if job.get("status") in ("completed", "failed"):
                _jobs.pop(jid, None)

    def _create_job(kind: str, total_files: int = 0) -> Dict[str, Any]:
        job_id = uuid.uuid4().hex[:12]
        job = {
            "id": job_id,
            "kind": kind,
            "status": "queued",
            "total_files": total_files,
            "processed_files": 0,
            "indexed_count": 0,
            "failed_count": 0,
            "uploaded": [],
            "message": "Queued",
            "error": None,
            "created_at": time.time(),
            "finished_at": None,
        }
        _jobs[job_id] = job
        _prune_jobs()
        return job

    def _spawn_job(coro) -> None:
        task = asyncio.create_task(coro)
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    @router.get("/status")
    def kb_status(request: Request, user: str = Depends(require_user)):
        """Return Company Knowledge Base configuration, vaults, clearance levels, and stats."""
        kb_dir = knowledge_base_dir()
        rag = get_rag_manager()
        stats = rag.get_stats() if rag else {"healthy": False}
        auth_mgr = getattr(request.app.state, "auth_manager", None)
        from src.owner_identity import auth_disabled
        is_admin = auth_disabled() or bool(auth_mgr and auth_mgr.is_admin(user))
        recent_jobs = []
        if is_admin:
            recent_jobs = sorted(_jobs.values(), key=lambda j: j.get("created_at", 0), reverse=True)[:10]
        return {
            "active_organization": env_str("ODIN_ACTIVE_ORGANIZATION") or None,
            "default_organization": get_org_profile().slug,
            "organizations": known_organizations(kb_dir),
            "vaults": ["general", *AuthManager.all_known_vaults()],
            "clearance_levels": list(CLEARANCE_LEVELS.keys()),
            "supported_extensions": sorted(DEFAULT_FILE_EXTENSIONS),
            "rag_healthy": bool(rag and getattr(rag.vector_rag, "healthy", False)),
            "stats": stats,
            "jobs": recent_jobs,
        }

    @router.get("/files")
    def kb_list_files(request: Request, user: str = Depends(require_user)):
        """List Company Knowledge Base files visible to the current user."""
        kb_dir = knowledge_base_dir()
        auth_mgr = getattr(request.app.state, "auth_manager", None) or AuthManager()
        from src.owner_identity import auth_disabled
        is_admin = auth_disabled() or (auth_mgr.is_configured and auth_mgr.is_admin(user))

        files: List[Dict[str, Any]] = []
        if os.path.isdir(kb_dir):
            for root, dirs, names in os.walk(kb_dir):
                prune_index_dirs(dirs)
                for fname in sorted(names):
                    if not is_indexable_file(fname):
                        continue
                    ext = Path(fname).suffix.lower()
                    if ext not in DEFAULT_FILE_EXTENSIONS:
                        continue
                    fpath = os.path.join(root, fname)
                    vault, clearance = resolve_kb_file_security(fpath)
                    eff_vault = vault or "general"
                    eff_clearance = clearance or "UNCLASSIFIED"
                    if not is_admin and auth_mgr.is_configured:
                        if not auth_mgr.check_chunk_access(
                            user,
                            {"vault": eff_vault, "clearance": eff_clearance},
                        ):
                            continue
                    try:
                        st = os.stat(fpath)
                        size = st.st_size
                        mtime = st.st_mtime
                    except OSError:
                        size = 0
                        mtime = 0
                    org_slug = organization_from_path(fpath, kb_dir)
                    rel = os.path.relpath(fpath, kb_dir).replace("\\", "/")
                    row: Dict[str, Any] = {
                        "name": fname,
                        "relative_path": rel,
                        "organization": org_slug,
                        "vault": eff_vault,
                        "clearance": eff_clearance,
                        "size": size,
                        "modified_at": mtime,
                    }
                    if is_admin:
                        row["path"] = fpath
                    files.append(row)

        return {
            "files": files,
            "organizations": known_organizations(kb_dir),
        }

    @router.post("/upload")
    async def kb_upload_files(
        request: Request,
        files: List[UploadFile] = File(...),
        organization: Optional[str] = Form(None),
        vault: Optional[str] = Form("general"),
        clearance: Optional[str] = Form("UNCLASSIFIED"),
        background: bool = Form(True),
        user: str = Depends(require_user),
        _admin: None = Depends(require_admin),
    ):
        """Admin-only upload of shared company documents into ``data/knowledge_base/<org>/``."""
        rag = get_rag_manager()
        if not rag or not getattr(rag.vector_rag, "healthy", False):
            raise HTTPException(503, "RAG system is not available — is ChromaDB running?")

        if not files:
            raise HTTPException(400, "At least one file is required")

        org_slug = _normalize_org_slug(organization)
        eff_vault = _normalize_vault(vault)
        eff_clearance = _normalize_clearance(clearance)
        kb_dir = knowledge_base_dir()

        try:
            validate_company_folders(kb_dir)
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc)) from exc

        staged: List[Dict[str, str]] = []
        rejected: List[str] = []
        for upload in files:
            target_path, safe_name = _resolve_kb_target(kb_dir, org_slug, upload.filename)
            payload = await upload.read(PERSONAL_UPLOAD_MAX_BYTES + 1)
            if len(payload) > PERSONAL_UPLOAD_MAX_BYTES:
                rejected.append(safe_name)
                continue
            with open(target_path, "wb") as out:
                out.write(payload)
            write_kb_file_metadata(
                os.path.dirname(target_path),
                os.path.basename(target_path),
                vault=eff_vault,
                clearance=eff_clearance,
            )
            staged.append({"path": target_path, "name": safe_name})

        if not staged:
            raise HTTPException(400, f"All uploaded files exceeded the size limit ({PERSONAL_UPLOAD_MAX_BYTES} bytes)")

        job = _create_job("upload", total_files=len(staged))
        job["uploaded"] = [item["name"] for item in staged]
        job["failed_count"] = len(rejected)

        async def _run_index_job() -> None:
            async with _kb_job_lock:
                job["status"] = "running"
                job["message"] = f"Indexing {len(staged)} file(s) for #{org_slug}..."
                try:
                    def _do_index() -> tuple[int, int, List[str]]:
                        total_indexed = 0
                        total_failed = len(rejected)
                        indexed_names: List[str] = []
                        for item in staged:
                            fpath = item["path"]
                            fname = item["name"]
                            try:
                                # Remove prior chunks if replacing an updated company file.
                                rag.delete_by_source(fpath)
                                res = rag.index_file(
                                    fpath,
                                    owner=None,
                                    organization=org_slug,
                                    vault=eff_vault,
                                    clearance=eff_clearance,
                                    original_filename=fname,
                                    directory=os.path.dirname(fpath),
                                )
                                added = int(res.get("indexed_count", 0))
                                failed = int(res.get("failed_count", 0))
                                total_indexed += added
                                total_failed += failed
                                if added > 0:
                                    indexed_names.append(fname)
                            except Exception as exc:
                                logger.error("Company KB index error for %s: %s", fpath, exc)
                                total_failed += 1
                            job["processed_files"] += 1
                            job["indexed_count"] = total_indexed
                            job["failed_count"] = total_failed
                        return total_indexed, total_failed, indexed_names

                    total_indexed, total_failed, indexed_names = await run_in_threadpool(_do_index)
                    job["uploaded"] = indexed_names
                    job["indexed_count"] = total_indexed
                    job["failed_count"] = total_failed
                    job["status"] = "completed"
                    job["message"] = (
                        f"Indexed {total_indexed} chunk(s) across {len(indexed_names)} file(s) for #{org_slug}"
                    )
                except Exception as exc:
                    logger.error("Company KB background upload job %s failed: %s", job["id"], exc)
                    job["status"] = "failed"
                    job["error"] = str(exc)
                    job["message"] = f"Indexing failed: {exc}"
                finally:
                    job["finished_at"] = time.time()

        _audit_kb_event(
            request,
            user,
            "COMPANY_KB_UPLOAD",
            {
                "organization": org_slug,
                "vault": eff_vault,
                "clearance": eff_clearance,
                "files": [item["name"] for item in staged],
            },
        )

        if background:
            _spawn_job(_run_index_job())
            return {
                "success": True,
                "queued": True,
                "job_id": job["id"],
                "uploaded": [item["name"] for item in staged],
                "organization": org_slug,
                "vault": eff_vault,
                "clearance": eff_clearance,
                "rejected": rejected,
            }

        await _run_index_job()
        return {
            "success": job["status"] == "completed",
            "queued": False,
            "job_id": job["id"],
            "uploaded": job["uploaded"],
            "indexed_count": job["indexed_count"],
            "failed_count": job["failed_count"],
            "organization": org_slug,
            "vault": eff_vault,
            "clearance": eff_clearance,
            "message": job["message"],
        }

    @router.post("/reindex")
    async def kb_reindex(
        request: Request,
        organization: Optional[str] = Form(None),
        rebuild: bool = Form(False),
        user: str = Depends(require_user),
        _admin: None = Depends(require_admin),
    ):
        """Reindex an organization folder or the entire Company Knowledge Base."""
        rag = get_rag_manager()
        if not rag or not getattr(rag.vector_rag, "healthy", False):
            raise HTTPException(503, "RAG system is not available")

        kb_dir = knowledge_base_dir()
        target_dir = kb_dir
        org_slug = None
        if organization and organization.strip():
            org_slug = _normalize_org_slug(organization)
            candidate = os.path.realpath(os.path.join(kb_dir, org_slug))
            base_real = os.path.realpath(kb_dir)
            if os.path.commonpath([candidate, base_real]) != base_real or not os.path.isdir(candidate):
                raise HTTPException(404, f"Organization folder '{org_slug}' not found")
            target_dir = candidate

        job = _create_job("rebuild" if rebuild else "reindex")

        async def _run_reindex_job() -> None:
            async with _kb_job_lock:
                job["status"] = "running"
                job["message"] = f"Reindexing {org_slug or 'all organizations'}..."
                try:
                    def _do_reindex():
                        if rebuild:
                            if not rag.rebuild_index():
                                raise RuntimeError("Failed to rebuild vector index")
                        else:
                            rag.remove_directory(target_dir)
                        return rag.index_personal_documents(target_dir, owner=None)

                    res = await run_in_threadpool(_do_reindex)
                    job["indexed_count"] = int(res.get("indexed_count", 0))
                    job["failed_count"] = int(res.get("failed_count", 0))
                    if res.get("success"):
                        job["status"] = "completed"
                        job["message"] = res.get("message", f"Indexed {job['indexed_count']} chunk(s)")
                    else:
                        job["status"] = "failed"
                        job["error"] = res.get("message", "Reindex failed")
                        job["message"] = job["error"]
                except Exception as exc:
                    job["status"] = "failed"
                    job["error"] = str(exc)
                    job["message"] = f"Reindex failed: {exc}"
                finally:
                    job["finished_at"] = time.time()

        _audit_kb_event(
            request,
            user,
            "COMPANY_KB_REINDEX",
            {"organization": org_slug or "all", "rebuild": rebuild},
        )
        _spawn_job(_run_reindex_job())
        return {"success": True, "queued": True, "job_id": job["id"]}

    @router.get("/jobs/{job_id}")
    def kb_job_status(job_id: str, _admin: None = Depends(require_admin)):
        """Return status for a background Company Knowledge Base indexing job."""
        job = _jobs.get(job_id)
        if not job:
            raise HTTPException(404, "Indexing job not found")
        return job

    @router.delete("/file")
    async def kb_delete_file(
        request: Request,
        filepath: str = Query(...),
        user: str = Depends(require_user),
        _admin: None = Depends(require_admin),
    ):
        """Delete a Company Knowledge Base file and its indexed RAG chunks."""
        kb_dir = knowledge_base_dir()
        target_real = _resolve_existing_kb_file(kb_dir, filepath)
        rag = get_rag_manager()

        async with _kb_job_lock:
            def _do_delete():
                removed_chunks = 0
                if rag:
                    try:
                        removed_chunks = rag.delete_by_source(target_real)
                        if removed_chunks == 0 and filepath != target_real:
                            removed_chunks = rag.delete_by_source(filepath)
                    except Exception as exc:
                        logger.warning("Failed to remove chunks for %s: %s", target_real, exc)
                deleted_from_disk = False
                if os.path.isfile(target_real):
                    os.remove(target_real)
                    deleted_from_disk = True
                remove_kb_file_metadata(os.path.dirname(target_real), os.path.basename(target_real))
                return removed_chunks, deleted_from_disk

            removed_chunks, deleted_from_disk = await run_in_threadpool(_do_delete)

        _audit_kb_event(
            request,
            user,
            "COMPANY_KB_DELETE",
            {
                "file": os.path.relpath(target_real, os.path.realpath(kb_dir)).replace("\\", "/"),
                "removed_chunks": removed_chunks,
                "deleted_from_disk": deleted_from_disk,
            },
        )
        return {
            "success": True,
            "removed_chunks": removed_chunks,
            "deleted_from_disk": deleted_from_disk,
        }

    return router
