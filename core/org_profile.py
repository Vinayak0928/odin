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
    value = re.sub(r"[^A-Za-z0-9]+", "_", str(value or "").strip().lower())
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
    return env_str("ODIN_KNOWLEDGE_BASE_DIR", default=os.path.join(DATA_DIR, "knowledge_base"))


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
    return get_org_profile().slug


def known_organizations(kb_dir: Optional[str] = None) -> List[str]:
    """Organization slugs = subfolders of the knowledge base + ORG_NAME."""
    orgs = {get_org_profile().slug}
    kb_dir = kb_dir or knowledge_base_dir()
    try:
        for entry in os.listdir(kb_dir):
            if not entry.startswith(".") and os.path.isdir(os.path.join(kb_dir, entry)):
                orgs.add(slugify(entry))
    except OSError:
        pass
    return sorted(orgs)


def detect_organization(query: str, kb_dir: Optional[str] = None) -> Optional[str]:
    """
    Return the organization slug a question explicitly targets, if any.

    Priority: ODIN_ACTIVE_ORGANIZATION (hard lock) > an org name appearing in
    the question as a whole word ("acme power", "acme_power", "ACME-POWER").
    If several orgs are named (a comparison question) nothing is returned so
    retrieval searches across all of them.
    """
    locked = env_str("ODIN_ACTIVE_ORGANIZATION", default="")
    if locked:
        return slugify(locked)
    if not query:
        return None
    normalized = " " + re.sub(r"[^a-z0-9]+", " ", query.lower()) + " "
    hits = []
    for org in known_organizations(kb_dir):
        if org == "default":
            continue
        phrase = " " + org.replace("_", " ") + " "
        if phrase in normalized:
            hits.append(org)
    return hits[0] if len(hits) == 1 else None
