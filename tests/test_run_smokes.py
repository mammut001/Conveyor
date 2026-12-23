from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
RUNNER = REPO / "scripts" / "run_smokes.py"


class RunSmokesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test-run-smokes-")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_script(self, name: str, body: str) -> str:
        path = self.tmp / name
        path.write_text(body, encoding="utf-8")
        return str(path)

    def _run_runner(self, jobs: int, scripts: list[str], extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(RUNNER), "--jobs", str(jobs), *scripts],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

    def test_all_pass_exit_zero_and_order_with_one_job(self) -> None:
        order_log = self.tmp / "order.txt"
        scripts = [
            self._write_script(
                f"s{i}.py",
                f"from pathlib import Path\n"
                f"with open({str(order_log)!r}, 'a') as f:\n"
                f"    f.write('{i}\\n')\n"
                f"print('ok-{i}')\n",
            )
            for i in (1, 2, 3)
        ]

        res = self._run_runner(1, scripts)

        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(order_log.read_text(encoding="utf-8").splitlines(), ["1", "2", "3"])
        headers = re.findall(r"^>>> (.+?) \(\d+\.\d+s\)$", res.stdout, flags=re.MULTILINE)
        self.assertEqual(headers, scripts)
        for i in (1, 2, 3):
            self.assertIn(f"ok-{i}\n", res.stdout)

    def test_failure_stops_starting_later_scripts_sequential(self) -> None:
        sentinel = self.tmp / "should_not_run"
        s_ok = self._write_script("s_ok.py", "print('first')\n")
        s_fail = self._write_script("s_fail.py", "import sys\nprint('boom')\nsys.exit(3)\n")
        s_later = self._write_script(
            "s_later.py",
            f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('ran')\nprint('later')\n",
        )

        res = self._run_runner(1, [s_ok, s_fail, s_later])

        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(sentinel.exists(), "script after failure should not have started")
        self.assertIn("first\n", res.stdout)
        self.assertIn("boom\n", res.stdout)
        self.assertNotIn("later\n", res.stdout)

    def test_failure_stops_starting_later_scripts_parallel(self) -> None:
        sentinel = self.tmp / "should_not_run_parallel"
        s_fail = self._write_script("p_fail.py", "import sys\nprint('fail-fast')\nsys.exit(1)\n")
        s_slow = self._write_script("p_slow.py", "import time\ntime.sleep(0.15)\nprint('slow-done')\n")
        s_later = self._write_script(
            "p_later.py",
            f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('ran')\nprint('later')\n",
        )

        res = self._run_runner(2, [s_fail, s_slow, s_later])

        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(sentinel.exists(), "queued script after failure should not have started")
        self.assertIn("fail-fast\n", res.stdout)
        self.assertIn("slow-done\n", res.stdout)
        self.assertNotIn("later\n", res.stdout)

    def test_each_script_gets_isolated_tmpdir_and_codex_roots(self) -> None:
        parent_tmp = self.tmp / "parent_tmp"
        parent_ws = self.tmp / "parent_ws"
        parent_task = self.tmp / "parent_task"
        parent_mem = self.tmp / "parent_mem"
        for d in (parent_tmp, parent_ws, parent_task, parent_mem):
            d.mkdir()

        out_files = [self.tmp / f"env-{i}.json" for i in range(3)]
        scripts = [
            self._write_script(
                f"env{i}.py",
                "import json, os\n"
                "keys = ['TMPDIR', 'CODEX_WORKSPACE_ROOT', 'CODEX_TASK_ROOT', 'CODEX_MEMORY_ROOT']\n"
                "data = {k: os.environ.get(k) for k in keys}\n"
                "data['exists'] = {k: bool(data[k] and os.path.isdir(data[k])) for k in keys}\n"
                "data['CONVEYOR_ENV_FILE'] = os.environ.get('CONVEYOR_ENV_FILE')\n"
                f"open({str(out_files[i])!r}, 'w').write(json.dumps(data))\n",
            )
            for i in range(3)
        ]

        res = self._run_runner(
            3,
            scripts,
            extra_env={
                "TMPDIR": str(parent_tmp),
                "CODEX_WORKSPACE_ROOT": str(parent_ws),
                "CODEX_TASK_ROOT": str(parent_task),
                "CODEX_MEMORY_ROOT": str(parent_mem),
                "CONVEYOR_ENV_FILE": "custom.env.test",
            },
        )

        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        records = [json.loads(p.read_text(encoding="utf-8")) for p in out_files]
        parents = {
            "TMPDIR": str(parent_tmp),
            "CODEX_WORKSPACE_ROOT": str(parent_ws),
            "CODEX_TASK_ROOT": str(parent_task),
            "CODEX_MEMORY_ROOT": str(parent_mem),
        }
        for key, parent_val in parents.items():
            values = [rec[key] for rec in records]
            self.assertEqual(len(set(values)), 3, f"{key} values collided: {values}")
            self.assertNotIn(parent_val, values, f"{key} reused parent directory")
            for rec in records:
                self.assertTrue(rec["exists"][key], f"{key} directory did not exist: {rec[key]}")
        for rec in records:
            self.assertEqual(rec["CONVEYOR_ENV_FILE"], "custom.env.test")

    def test_output_of_each_script_is_printed_as_one_block(self) -> None:
        scripts = [
            self._write_script(
                f"blk{i}.py",
                "import sys, time\n"
                f"print('S{i}-line1', flush=True)\n"
                "time.sleep(0.05)\n"
                f"print('S{i}-err', file=sys.stderr, flush=True)\n"
                "time.sleep(0.05)\n"
                f"print('S{i}-line2', flush=True)\n",
            )
            for i in (1, 2)
        ]

        res = self._run_runner(2, scripts)

        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        lines = res.stdout.splitlines()
        self.assertEqual(len(lines), 8, res.stdout)
        for offset in (0, 4):
            header = lines[offset]
            match = re.match(r"^>>> .+blk([12])\.py \(\d+\.\d+s\)$", header)
            self.assertIsNotNone(match, f"unexpected header: {header!r}")
            idx = match.group(1)
            self.assertEqual(
                lines[offset + 1 : offset + 4],
                [f"S{idx}-line1", f"S{idx}-err", f"S{idx}-line2"],
                res.stdout,
            )


if __name__ == "__main__":
    unittest.main()
