"""Tests for the operating-policy Hermes plugin.

Run with the installed Hermes Python, for example:
    <hermes-python> hosts/linux-oci-nixos/tests/test_operating_policy.py

Every Hermes import happens in a child process whose HOME and HERMES_HOME
point into a TemporaryDirectory, so the live ~/.hermes is never read.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent / "operating-policy"
SECTION = "operating-policy"
POLICY_A = "Fixture policy alpha: verify before acting.\n"
POLICY_B = "Fixture policy bravo: report outcomes plainly.\n"
SENTINEL = "sentinel-7f3a"
MULTIBYTE = "é€🙂"  # 2 + 3 + 4 UTF-8 bytes
WARN_POLICY_BYTES = 1200  # larger policies load in full but log a size warning
MAX_POLICY_BYTES = 2000  # raw UTF-8 hard cap, inclusive
MAX_BLOCK_BYTES = 2200  # formatted section block
MAX_DIAGNOSTIC_BYTES = 300
ADVISORY_TOKENS = 250  # estimated tokens (chars / 4); advisory, never enforced

# Renders once, then once more after each staged step replaces the policy
# file in place ("" deletes it), all in one process to prove fresh reads.
# Each render also records what the "operating-policy" logger emitted.
CHILD = """
import json, logging, os, sys
from hermes_cli import plugins

class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.records = []
    def emit(self, record):
        self.records.append([record.levelname, record.getMessage()])

capture = Capture()
log = logging.getLogger("operating-policy")

def render(raw=False):
    # Hermes may reconfigure logging while loading; re-arm before each render.
    log.disabled = False
    log.setLevel(logging.WARNING)
    if capture not in log.handlers:
        log.addHandler(capture)
    capture.records.clear()
    sections = plugins.render_system_prompt_sections({})
    ids = [s.get("id") if isinstance(s, dict) else getattr(s, "id", None)
           for s in sections]
    result = {"ids": ids, "text": plugins.format_system_prompt_sections(sections),
              "logs": list(capture.records)}
    return (result, sections) if raw else result

def check_restore(sections):
    # A resumed session rebuilds plugin sections from the stored production
    # prompt. Build that prompt with a real, offline AIAgent; no request is
    # ever sent, and any stray HTTP is routed to a closed local port.
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                "http_proxy", "https_proxy", "all_proxy"):
        os.environ[var] = "http://127.0.0.1:1"
    os.environ.pop("NO_PROXY", None)
    os.environ.pop("no_proxy", None)
    from run_agent import AIAgent
    from agent import system_prompt as sp
    a = AIAgent(model="gpt-4o", provider="openai",
                api_key="unused-offline-test",
                base_url="http://127.0.0.1:1/v1", platform="local",
                quiet_mode=True, skip_memory=True,
                enabled_toolsets=["skills", "file"],
                session_id="policy-test")
    s = sp.build_system_prompt(a)
    restored = sp._restore_plugin_prompt_sections(s)
    assert restored and [(x.id, x.content) for x in restored] == [
        (x.id, x.content) for x in sections], "policy lost on resume"

out_path, policy, steps = sys.argv[1], sys.argv[2], sys.argv[3:]
initial, initial_sections = render(raw=True)
results = [initial]
# Every invocation starts from a valid policy; only that render is restored.
if "STOP" not in initial["text"]:
    check_restore(initial_sections)
for step in steps:
    if step:
        os.replace(step, policy)
    elif os.path.lexists(policy):
        os.remove(policy)
    results.append(render())
with open(out_path, "w") as f:
    json.dump(results, f)
"""


def write(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode())
    os.chmod(path, 0o600)


def sized(head, n, fill=MULTIBYTE):
    """A policy of exactly n UTF-8 bytes: head, MULTIBYTE, fill, ASCII pad, newline."""
    text = head + MULTIBYTE
    while len((text + fill).encode()) <= n - 1:
        text += fill
    text += "x" * (n - 1 - len(text.encode())) + "\n"
    if len(text.encode()) != n:
        raise AssertionError(f"sized() built {len(text.encode())} bytes, wanted {n}")
    return text


class OperatingPolicyTest(unittest.TestCase):
    def setUp(self):
        self.assertTrue(PLUGIN.is_dir(), f"plugin directory missing: {PLUGIN}")

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        os.chmod(self.root, 0o700)
        self.home = self.root / "home"
        self.default = self.home / ".hermes"
        self.policy = self.default / "shared" / "OPERATING.md"
        self.stage = self.root / "stage"
        self.stage.mkdir(mode=0o700)
        self.work = self.root / "work"

        self.profiles = {
            "default": self.default,
            "hermes-yolo": self.default / "profiles" / "hermes-yolo",
        }
        for hermes_home in self.profiles.values():
            write(hermes_home / "config.yaml", f"plugins:\n  enabled:\n    - {SECTION}\n")
            (hermes_home / "plugins").mkdir(mode=0o700, parents=True, exist_ok=True)
            (hermes_home / "plugins" / SECTION).symlink_to(PLUGIN, target_is_directory=True)

        # Decoys that a cwd- or profile-relative lookup would pick up.
        write(self.work / "shared" / "OPERATING.md", "decoy policy\n")
        write(self.work / ".hermes" / "shared" / "OPERATING.md", "decoy policy\n")
        write(self.profiles["hermes-yolo"] / "shared" / "OPERATING.md", "decoy policy\n")

        write(self.policy, POLICY_A)

    def staged(self, name, data):
        path = self.stage / name
        write(path, data)
        return str(path)

    def render(self, profile, steps=()):
        env = {k: v for k, v in os.environ.items() if not k.startswith("HERMES")}
        env.update(
            HOME=str(self.home),
            HERMES_HOME=str(self.profiles[profile]),
            XDG_CONFIG_HOME=str(self.home / ".config"),
        )
        out = self.root / f"out-{profile}.json"
        proc = subprocess.run(
            [sys.executable, "-c", CHILD, str(out), str(self.policy), *steps],
            cwd=self.work, env=env, capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        results = json.loads(out.read_text())
        for result in results:
            self.assertEqual(result["ids"], [SECTION])
            self.assertIsInstance(result["text"], str)
            self.assertNotIn("decoy", result["text"])
            self.assertNotIn(str(self.root), result["text"])
            self.assertLessEqual(len(result["text"].encode()), MAX_BLOCK_BYTES)
            for _level, message in result["logs"]:
                self.assertNotIn("sentinel", message.lower())
                self.assertNotIn("Fixture policy", message)
                self.assertNotIn(MULTIBYTE, message)
                self.assertNotIn("decoy", message)
        self.logs = [r["logs"] for r in results]
        return [r["text"] for r in results]

    def check_profile(self, profile):
        first, second = self.render(profile, [self.staged("b.md", POLICY_B)])
        self.assertIn(POLICY_A.strip(), first)
        self.assertNotIn("STOP", first)
        self.assertIn(POLICY_B.strip(), second)
        self.assertNotIn(POLICY_A.strip(), second)

        # The line that opens the policy block is reserved for the block itself.
        marker = first.split(POLICY_A.strip())[0].strip().splitlines()[-1].strip()
        self.assertTrue(marker, "formatted block has no opening marker")

        write(self.stage / "target.md", f"{SENTINEL}\n")
        (self.stage / "link.md").symlink_to(self.stage / "target.md")
        group_readable = self.staged("group.md", f"{SENTINEL}\n")
        os.chmod(group_readable, 0o640)
        bad = {
            "missing": "",
            "empty": self.staged("empty.md", b""),
            "invalid-utf8": self.staged("utf8.md", f"{SENTINEL} ".encode() + b"\xff\xfe\n"),
            "symlink": str(self.stage / "link.md"),
            "group-readable": group_readable,
            "nul": self.staged("nul.md", f"{SENTINEL}\0\n".encode()),
            "reserved-marker": self.staged("marker.md", f"{SENTINEL}\n{marker}\n"),
            "oversize": self.staged("big.md", sized(f"{SENTINEL} ", MAX_POLICY_BYTES + 1)),
        }

        # A policy of exactly the size limit still loads after the failures.
        exact = sized("Fixture policy charlie: ", MAX_POLICY_BYTES)

        texts = self.render(profile, [*bad.values(), self.staged("exact.md", exact)])[1:]
        for case, text in zip(bad, texts[:-1]):
            with self.subTest(profile=profile, case=case):
                self.assertIn("STOP", text)
                self.assertNotIn("sentinel", text.lower())
                self.assertNotIn("Fixture policy", text)
                self.assertLessEqual(len(text.encode()), MAX_DIAGNOSTIC_BYTES)
        with self.subTest(profile=profile, case="exact-limit"):
            self.assertIn(exact.strip(), texts[-1])
            self.assertNotIn("STOP", texts[-1])

        self.check_sizes(profile)

    def check_sizes(self, profile):
        # Multibyte fill makes bytes and characters differ, so a character
        # count would misplace both thresholds. The 2000-byte case is mostly
        # ASCII so it exceeds the advisory token estimate and must still load.
        cases = {
            n: sized(f"Fixture policy size {n}: ", n, fill)
            for n, fill in ((1200, MULTIBYTE), (1201, MULTIBYTE), (2000, "a"), (2001, MULTIBYTE))
        }
        self.assertGreater(len(cases[2000]) / 4, ADVISORY_TOKENS)

        texts = self.render(profile, [self.staged(f"size-{n}.md", p) for n, p in cases.items()])
        for (n, policy), text, logs in zip(cases.items(), texts[1:], self.logs[1:]):
            with self.subTest(profile=profile, size=n):
                if n > MAX_POLICY_BYTES:
                    self.assertIn("STOP", text)
                    self.assertNotIn("Fixture policy", text)
                    self.assertLessEqual(len(text.encode()), MAX_DIAGNOSTIC_BYTES)
                    continue
                self.assertIn(policy.strip(), text)
                self.assertNotIn("STOP", text)
                if n <= WARN_POLICY_BYTES:
                    self.assertEqual(logs, [])
                else:
                    self.assertTrue(
                        any(level == "WARNING" and "operating-policy size" in message
                            and str(n) in message for level, message in logs),
                        logs,
                    )

    def test_default_profile(self):
        self.check_profile("default")

    def test_hermes_yolo_profile(self):
        self.check_profile("hermes-yolo")


if __name__ == "__main__":
    unittest.main()
