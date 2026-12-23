"""Self-update: replace the installed exe with the hub's build (GET /api/agent + /download/OfficeMeetingAgent.exe).

Windows lets a running exe be renamed but not overwritten, so the swap is: running exe -> .old, verified
download -> exe path, start the new exe, quit. The next start deletes the .old file.
"""
from __future__ import annotations

import hashlib
import json
import logging
import urllib.request
from pathlib import Path

log = logging.getLogger(__name__)


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def cleanup_old(exe: Path) -> None:
    """Remove the build left behind by the previous update (best effort: it may still be closing)."""
    try:
        exe.with_suffix(".old").unlink(missing_ok=True)
    except OSError:
        pass


def update_if_newer(base_url: str, exe: Path, timeout: float = 30) -> bool:
    """Swap `exe` for the hub's build when the fingerprints differ. True = swapped, caller should restart."""
    try:
        with urllib.request.urlopen(f"{base_url}/api/agent", timeout=5) as r:
            want = json.load(r)["sha256"].upper()
    except Exception as e:  # hub down, no build uploaded, old hub without the endpoint: try again later
        log.info("update check skipped: %s", e)
        return False
    if want == sha256_of(exe):
        return False
    new, old = exe.with_suffix(".new"), exe.with_suffix(".old")
    try:
        with urllib.request.urlopen(f"{base_url}/download/{exe.name}", timeout=timeout) as r, new.open("wb") as f:
            for chunk in iter(lambda: r.read(1 << 20), b""):
                f.write(chunk)
        if sha256_of(new) != want:  # damaged or changed on the way: keep the working build
            raise ValueError("downloaded build does not match the hub's fingerprint")
        old.unlink(missing_ok=True)
        exe.replace(old)
        try:
            new.replace(exe)
        except OSError:
            old.replace(exe)  # put the working build back
            raise
    except Exception as e:
        log.warning("update failed, keeping the current build: %s", e)
        new.unlink(missing_ok=True)
        return False
    log.info("updated %s to %s", exe.name, want[:12])
    return True
