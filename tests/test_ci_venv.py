from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "ci_venv.sh"

FAKE_PYTHON = """#!/usr/bin/env bash
set -euo pipefail
LOG="${FAKE_PY_LOG:?}"
VERSION="${FAKE_PY_VERSION:-Python 3.11.9}"

if [[ "${1:-}" == "--version" ]]; then
  echo "$VERSION"
  exit 0
fi

if [[ "${1:-}" == "-m" && "${2:-}" == "venv" ]]; then
  dest="${3:?}"
  echo "venv:${dest}" >> "$LOG"
  mkdir -p "${dest}/bin"
  cat > "${dest}/bin/python" <<'INNER'
#!/usr/bin/env bash
set -euo pipefail
LOG="${FAKE_PY_LOG:?}"
if [[ "${1:-}" == "-m" && "${2:-}" == "pip" ]]; then
  echo "pip:${*}" >> "$LOG"
  if [[ "${FAKE_PIP_FAIL:-0}" == "1" ]]; then
    echo "simulated pip failure" >&2
    exit 1
  fi
  exit 0
fi
echo "unexpected venv python args: $*" >&2
exit 2
INNER
  chmod +x "${dest}/bin/python"
  exit 0
fi

echo "unexpected python args: $*" >&2
exit 2
"""


def _write_fake_python(directory: Path) -> Path:
    stub = directory / "fake_python.sh"
    stub.write_text(FAKE_PYTHON, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    return stub


class CiVenvScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.workdir = self.root / "work"
        self.workdir.mkdir()
        (self.workdir / "requirements.txt").write_text("requests==2.32.0\n", encoding="utf-8")
        self.cache = self.root / "cache"
        self.cache.mkdir()
        self.log = self.root / "calls.log"
        self.fake_py = _write_fake_python(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, *, cache: Path | None = None, pip_fail: bool = False) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["CI_VENV_CACHE"] = str(self.cache if cache is None else cache)
        env["CI_PYTHON"] = str(self.fake_py)
        env["FAKE_PY_LOG"] = str(self.log)
        env["FAKE_PIP_FAIL"] = "1" if pip_fail else "0"
        return subprocess.run(
            ["bash", str(SCRIPT)],
            cwd=self.workdir,
            env=env,
            text=True,
            capture_output=True,
        )

    def _calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return [line for line in self.log.read_text(encoding="utf-8").splitlines() if line]

    def test_first_run_builds_and_marks_ready(self) -> None:
        res = self._run()
        self.assertEqual(res.returncode, 0, res.stderr)

        venv_link = self.workdir / ".venv"
        self.assertTrue(venv_link.is_symlink())
        target = venv_link.resolve()
        self.assertEqual(target.parent, self.cache.resolve())
        self.assertTrue((target / ".ready").is_file())

        calls = self._calls()
        self.assertEqual(len([c for c in calls if c.startswith("venv:")]), 1)
        self.assertEqual(len([c for c in calls if c.startswith("pip:")]), 1)

    def test_second_run_reuses_without_calling_pip(self) -> None:
        first = self._run()
        self.assertEqual(first.returncode, 0, first.stderr)
        first_target = (self.workdir / ".venv").resolve()
        self.log.unlink()

        second = self._run()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertTrue((self.workdir / ".venv").is_symlink())
        self.assertEqual((self.workdir / ".venv").resolve(), first_target)
        self.assertEqual(self._calls(), [])

    def test_changed_requirements_builds_new_key(self) -> None:
        first = self._run()
        self.assertEqual(first.returncode, 0, first.stderr)
        first_target = (self.workdir / ".venv").resolve()
        self.log.unlink()

        (self.workdir / "requirements.txt").write_text("requests==2.32.3\n", encoding="utf-8")
        second = self._run()
        self.assertEqual(second.returncode, 0, second.stderr)
        second_target = (self.workdir / ".venv").resolve()

        self.assertNotEqual(second_target, first_target)
        self.assertTrue((second_target / ".ready").is_file())
        calls = self._calls()
        self.assertEqual(len([c for c in calls if c.startswith("venv:")]), 1)
        self.assertEqual(len([c for c in calls if c.startswith("pip:")]), 1)

    def test_failed_install_leaves_no_ready_key(self) -> None:
        res = self._run(pip_fail=True)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(list(self.cache.iterdir()), [])
        self.assertFalse((self.workdir / ".venv").exists())
        self.assertFalse((self.workdir / ".venv").is_symlink())

    def test_missing_cache_dir_falls_back_to_local_build(self) -> None:
        missing_cache = self.root / "does-not-exist"
        res = self._run(cache=missing_cache)
        self.assertEqual(res.returncode, 0, res.stderr)

        venv_path = self.workdir / ".venv"
        self.assertTrue(venv_path.is_dir())
        self.assertFalse(venv_path.is_symlink())
        self.assertFalse(missing_cache.exists())

        calls = self._calls()
        self.assertEqual(calls, ["venv:.venv", "pip:-m pip install -r requirements.txt"])

    def test_prune_removes_old_keys_but_keeps_active_and_ignores_symlinks(self) -> None:
        first = self._run()
        self.assertEqual(first.returncode, 0, first.stderr)
        active = (self.workdir / ".venv").resolve()
        self.log.unlink()

        old_ts = time.time() - 20 * 86400
        stale = self.cache / "stale-old-key"
        stale.mkdir()
        (stale / ".ready").write_text("", encoding="utf-8")
        os.utime(stale, (old_ts, old_ts))

        outside = self.root / "outside"
        outside.mkdir()
        marker = outside / "keep.txt"
        marker.write_text("keep", encoding="utf-8")
        os.utime(marker, (old_ts, old_ts))
        os.utime(outside, (old_ts, old_ts))
        escape = self.cache / "escape-link"
        escape.symlink_to(outside)

        # Backdate the active key itself to verify pruning never deletes the key in use.
        os.utime(active / ".ready", (old_ts, old_ts))
        os.utime(active, (old_ts, old_ts))

        second = self._run()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(self._calls(), [])
        self.assertFalse(stale.exists())
        self.assertTrue(active.is_dir())
        self.assertTrue((active / ".ready").is_file())
        self.assertTrue(escape.is_symlink())
        self.assertTrue(marker.is_file())


if __name__ == "__main__":
    unittest.main()
