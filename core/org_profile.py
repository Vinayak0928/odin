"""
org_profile.py

Single source of truth for *which organization* ODIN is serving.

ODIN started as an MRPL-only workbench. Everything company-specific now comes
from environment variables, so the same build can serve any company:

    ORG_NAME=MRPL                       # short name shown in UI / prompts
    ORG_FULL_NAME=Mangalore Refinery and Petrochemicals Limited
    ORG_INDUSTRY=Oil & Gas Refining     # optional, helps the LLM's tone
    ODIN_ACTIVE_ORGANIZATION=           # optional: lock retrieval to one org

Multi-company knowledge base
----------------------------
Every top-level folder inside ``data/knowledge_base/`` is treated as one
organization::

    data/knowledge_base/
        mrpl/          -> organization "mrpl"
        acme_power/    -> organization "acme_power"
        handbook.pdf   -> organization ORG_NAME (files at the root)

Each indexed chunk gets an ``organization`` metadata field, and a question
that names a known organization is answered only from that organization's
documents.

Legacy ``MRPL_*`` environment variables are still honoured as fallbacks so
older ``.env`` files keep working.
"""
from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass
from typing import List, Optional

DEFAULT_ORG_NAME = "Default"


def env_str(name: str, *legacy: str, default: str = "") -> str:
    """Read ``name``; fall back to legacy variable names, then ``default``."""
    for key in (name, *legacy):
        val = os.getenv(key)
        if val is not None and val.strip() != "":
            return val.strip()
    return default


def env_flag(name: str, *legacy: str, default: bool = False) -> bool:
    raw = env_str(name, *legacy, default="")
    if not raw:
        return default
    return raw.lower() in ("1", "true", "yes", "on")


def airgap_enforced() -> bool:
    return env_flag("ODIN_AIRGAP_ENFORCED", "MRPL_AIRGAP_ENFORCED", default=False)


def slugify(value: str) -> str:
    """'Acme Power Ltd.' -> 'acme_power_ltd'"""
    value = unicodedata.normalize("NFC", str(value or "").strip().lower())
    value = re.sub(r"[\W_]+", "_", value)
    return value.strip("_") or "default"


@dataclass(frozen=True)
class OrgProfile:
    name: str
    full_name: str
    industry: str

    @property
    def slug(self) -> str:
        return slugify(self.name)

    @property
    def display(self) -> str:
        if self.full_name and self.full_name != self.name:
            return f"{self.full_name} ({self.name})"
        return self.name


def get_org_profile() -> OrgProfile:
    name = env_str("ORG_NAME", default=DEFAULT_ORG_NAME)
    return OrgProfile(
        name=name,
        full_name=env_str("ORG_FULL_NAME", default=name),
        industry=env_str("ORG_INDUSTRY", default=""),
    )


def knowledge_base_dir() -> str:
    from src.constants import DATA_DIR  # local import: avoid import cycles
    from src.runtime_paths import get_app_root
    path = env_str("ODIN_KNOWLEDGE_BASE_DIR", default=os.path.join(DATA_DIR, "knowledge_base"))
    return os.path.abspath(os.path.join(get_app_root(), path))


def organization_from_path(file_path: str, index_root: str) -> str:
    """
    Work out which organization a file belongs to.

    ``<index_root>/<org>/.../file`` -> ``<org>`` (slugified).
    A file directly in ``index_root`` belongs to the default ORG_NAME.
    """
    try:
        rel = os.path.relpath(os.path.abspath(file_path), os.path.abspath(index_root))
    except ValueError:  # different drive on Windows
        rel = os.path.basename(file_path)
    parts = [p for p in rel.replace("\\", "/").split("/") if p and p != "."]
    if len(parts) >= 2 and not parts[0].startswith(".."):
        return slugify(parts[0])
    if parts == ["mrpl_refinery_300page_corpus.json"]:
        return "mrpl"
    return get_org_profile().slug


def validate_company_folders(kb_dir: str) -> None:
    """Reject ambiguous folder tags before any indexing or removal."""
    if not os.path.isdir(kb_dir):
        return
    from src.index_walk import prune_index_dirs
    names = [entry.name for entry in os.scandir(kb_dir) if entry.is_dir()]
    prune_index_dirs(names)
    seen = {}
    for name in names:
        tag = slugify(name)
        if tag in seen:
            raise ValueError(f"Folders {seen[tag]!r} and {name!r} both map to #{tag}. Rename one.")
        seen[tag] = name


def known_organizations(kb_dir: Optional[str] = None) -> List[str]:
    """Organization slugs = subfolders of the knowledge base + ORG_NAME."""
    orgs = {get_org_profile().slug}
    kb_dir = kb_dir or knowledge_base_dir()
    try:
        for entry in os.listdir(kb_dir):
            if entry == "mrpl_refinery_300page_corpus.json":
                orgs.add("mrpl")
            if not entry.startswith(".") and os.path.isdir(os.path.join(kb_dir, entry)):
                orgs.add(slugify(entry))
    except OSError:
        pass
    return sorted(orgs)


# Reserve standalone hashtags for company filters. Keep equipment codes in the question.
COMPANY_TAG = re.compile(r"(?<!\S)#([\w-]+)")


def search_scope(query: str, kb_dir: Optional[str] = None, organization: Optional[str] = None):
    """Return (search text, allowed slugs). None means unrestricted, () means no match."""
    tags = COMPANY_TAG.findall(query)
    text = COMPANY_TAG.sub(" ", query).strip()
    locked = env_str("ODIN_ACTIVE_ORGANIZATION")
    if any(not tag.strip("_-") for tag in tags):
        return text, ()
    requested = {slugify(tag) for tag in tags}
    if organization:
        explicit = slugify(organization)
        if requested and requested != {explicit}:
            return text, ()
        requested = {explicit}
    if locked:
        lock = slugify(locked)
        if requested and requested != {lock}:
            return text, ()
        requested = {lock}
    if requested:
        return text, tuple(sorted(requested))

    normalized = " " + slugify(query).replace("_", " ") + " "
    hits = set()
    # Prefer the longest matching company at each position (Acme Power vs Acme).
    for org in sorted(known_organizations(kb_dir), key=len, reverse=True):
        phrase = " " + org.replace("_", " ") + " "
        if org != "default" and phrase in normalized:
            hits.add(org)
            normalized = normalized.replace(phrase, " ")
    return text, tuple(sorted(hits)) or None


def detect_organization(query: str, kb_dir: Optional[str] = None) -> Optional[str]:
    """Compatibility helper for callers expecting a single name."""
    _, scope = search_scope(query, kb_dir)
    return scope[0] if scope and len(scope) == 1 else None
