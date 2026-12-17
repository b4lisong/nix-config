"""Hermes plugin: the operator's shared operating policy as a system prompt section.

The policy is not in this repo. It is read on every render from
<default Hermes root>/shared/OPERATING.md, the same file for every profile.
It must be a regular file owned by the current user with no group or other
permissions, at most MAX_BYTES of UTF-8 without NULs or section markers.
Anything else renders a static STOP notice; the file's content is never logged.

A valid policy over WARN_BYTES still loads in full but logs a size warning
(byte counts only). Keep the formatted section near 250 estimated tokens
(chars / 4); that is a target, not enforced.
"""

import logging
import os
import re
import stat

from hermes_constants import get_default_hermes_root

SECTION = "operating-policy"
MAX_BYTES = 2000
WARN_BYTES = 1200
FALLBACK = (
    "STOP: the operating policy could not be loaded. Take no action with side "
    "effects; tell the user the policy file needs attention."
)
_RESERVED = re.compile(r"<!--\s*/?\s*hermes-plugin-section", re.IGNORECASE)
_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def _read_policy():
    path = os.path.join(os.fspath(get_default_hermes_root()), "shared", "OPERATING.md")
    fd = os.open(path, _FLAGS)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ValueError("unsafe policy file")
        data = b""
        while len(data) <= MAX_BYTES:
            chunk = os.read(fd, MAX_BYTES + 1 - len(data))
            if not chunk:
                break
            data += chunk
    finally:
        os.close(fd)
    if len(data) > MAX_BYTES or b"\0" in data:
        raise ValueError("policy too large or contains NUL")
    text = data.decode("utf-8").strip()
    if not text or _RESERVED.search(text):
        raise ValueError("policy empty or contains a reserved marker")
    if len(data) > WARN_BYTES:
        logging.getLogger("operating-policy").warning(
            "operating-policy size %d bytes exceeds warning threshold %d bytes",
            len(data), WARN_BYTES,
        )
    return text


def operating_policy_section(session_info=None):
    try:
        return _read_policy()
    except Exception:
        return FALLBACK


def register(ctx):
    ctx.register_system_prompt_section(SECTION, operating_policy_section, max_chars=MAX_BYTES)
