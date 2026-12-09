"""Shared AttachmentStore resolution for every binary lane.

One content-addressed store serves gmail attachments, the sessions drain,
docling extracts, and push-provider uploads (artifact_write) alike — one
canonical residence, shared postprocessing. The root resolution lived
duplicated in v1/artifacts.py and v1/documents.py; the push lane is the
third user, so it moved here and both import it (byte-identical
resolution: MEMOGARDEN_ATTACHMENT_STORE env, else the default under the
home dir).
"""

import os
from pathlib import Path

from utils.attachments import AttachmentStore

_DEFAULT_STORE = "~/.local/share/memogarden/attachments"


def store_root() -> Path:
    """The content-addressed AttachmentStore root."""
    root = os.environ.get("MEMOGARDEN_ATTACHMENT_STORE") or _DEFAULT_STORE
    return Path(root).expanduser()


def attachment_store() -> AttachmentStore:
    """An AttachmentStore handle rooted at the resolved store root."""
    return AttachmentStore(store_root())
