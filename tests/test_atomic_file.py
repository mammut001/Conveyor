"""tests/test_atomic_file.py — one atomic writer for shared state files."""
from __future__ import annotations

import dataclasses
import multiprocessing
import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from conveyor.core.atomic_file import write_text_atomic
from conveyor.core.config import load_settings
from conveyor.desktop.web_takeover import allow_transport, request_close
from personal_tools.sentry_state import SentryState


def _current_umask() -> int:
    current = os.umask(0o022)
    os.umask(current)
    return current


def _takeover_rounds(root: str, barrier: threading.Barrier, errors: list[BaseException]) -> None:
    settings = SimpleNamespace(codex_memory_root=root, conveyor_takeover_enabled=True)
    try:
        for _ in range(200):
            barrier.wait(timeout=10)
            request_close(settings, "session-1", "complete")
            allow_transport(settings, "session-1")
    except BaseException as exc:  # surfaced by the test thread, not the worker
        errors.append(exc)
        barrier.abort()


class AtomicFileTests(unittest.TestCase):
    def test_concurrent_takeover_writes_keep_the_process_umask(self):
        errors: list[BaseException] = []
        with tempfile.TemporaryDirectory() as root:
            before = _current_umask()
            barrier = threading.Barrier(4)
            threads = [
                threading.Thread(target=_takeover_rounds, args=(root, barrier, errors))
                for _ in range(4)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
                self.assertFalse(thread.is_alive(), "takeover writer thread hung")
            self.assertEqual(errors, [], f"concurrent writes raised: {errors!r}")
            self.assertEqual(_current_umask(), before)

    def test_mode_sets_exact_permissions_and_none_respects_umask(self):
        with tempfile.TemporaryDirectory() as root:
            secret = Path(root) / "secret.json"
            write_text_atomic(secret, "{}\n", mode=0o600)
            self.assertEqual(stat.S_IMODE(secret.stat().st_mode), 0o600)

            shared = Path(root) / "shared.json"
            previous = os.umask(0o022)
            try:
                write_text_atomic(shared, "{}\n")
            finally:
                os.umask(previous)
            self.assertEqual(stat.S_IMODE(shared.stat().st_mode), 0o644)

    def test_failed_replace_keeps_the_old_file_and_no_temp(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            path.write_text("old", encoding="utf-8")
            with mock.patch(
                "conveyor.core.atomic_file.os.replace",
                side_effect=OSError("replace failed"),
            ):
                with self.assertRaises(OSError):
                    write_text_atomic(path, "new")
            self.assertEqual(path.read_text(encoding="utf-8"), "old")
            self.assertEqual(
                [name for name in os.listdir(root) if name != "state.json"],
                [],
            )


def _save_sentry_loop(settings: object, rounds: int) -> None:
    for _ in range(rounds):
        state = SentryState(
            muted_sources=["host.cpu", "host.disk"],
            last_alert_at={f"fingerprint.{index}": float(index) for index in range(200)},
        )
        state.save(settings)


class SentryStateWriterRaceTests(unittest.TestCase):
    def test_a_reader_never_sees_an_empty_muted_list(self):
        if "fork" not in multiprocessing.get_all_start_methods():
            self.skipTest("POSIX fork required to race two state writers")
        with tempfile.TemporaryDirectory() as root:
            settings = dataclasses.replace(load_settings(), codex_memory_root=Path(root))
            SentryState(muted_sources=["host.cpu"]).save(settings)

            ctx = multiprocessing.get_context("fork")
            children = [
                ctx.Process(target=_save_sentry_loop, args=(settings, 150))
                for _ in range(2)
            ]
            reads = 0
            try:
                for child in children:
                    child.start()
                while any(child.is_alive() for child in children) and reads < 20_000:
                    reads += 1
                    self.assertTrue(
                        SentryState.load(settings).muted_sources,
                        f"muted_sources lost on read {reads}",
                    )
            finally:
                for child in children:
                    child.join(timeout=30)
                    if child.is_alive():
                        child.terminate()
                        child.join(timeout=5)

            self.assertGreater(reads, 0)
            self.assertEqual([child.exitcode for child in children], [0, 0])


if __name__ == "__main__":
    unittest.main()
