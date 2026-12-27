#!/usr/bin/env python3
"""Host-only unit tests for tools/hardware/rust-trial/watchdog.sh log rotation."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().with_name("watchdog.sh")
TWO_MIB = 2 * 1024 * 1024


def _run_watchdog(base: Path, *, max_ticks: int, extra_env: dict[str, str] | None = None
                  ) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "S22_WATCHDOG_DIR": str(base),
        "S22_WATCHDOG_SIGLOG": str(base / "watchdog-signals.log"),
        "S22_WATCHDOG_SLEEP": "0",
        "S22_WATCHDOG_MAX_TICKS": str(max_ticks),
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["sh", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _seed_log(path: Path, target_bytes: int, tail_lines: list[str]) -> None:
    """Write a log file of exact `target_bytes` ending with `tail_lines`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tail = "".join(f"{line}\n" for line in tail_lines).encode("utf-8")
    pad_len = target_bytes - len(tail)
    if pad_len < 0:
        raise ValueError("tail exceeds target_bytes")
    chunk = b"0000000000 OK max=25.0C@cpu0 state=idle\n"
    full, rem = divmod(pad_len, len(chunk))
    with path.open("wb") as fh:
        for _ in range(full):
            fh.write(chunk)
        if rem:
            fh.write((b"x" * (rem - 1)) + b"\n")
        fh.write(tail)


class WatchdogRotationTests(unittest.TestCase):
    def test_shell_syntax_and_default_2mib_cap(self) -> None:
        check = subprocess.run(["sh", "-n", str(SCRIPT)], capture_output=True, text=True, check=False)
        self.assertEqual(check.returncode, 0, check.stderr)
        src = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("SIGMAX=${S22_WATCHDOG_SIGMAX:-2097152}", src)
        self.assertIn("WDMAX=${S22_WATCHDOG_WDMAX:-2097152}", src)
        self.assertIn("ROT_EVERY=${S22_WATCHDOG_ROT_EVERY:-60}", src)

    def test_no_rotation_at_or_below_2mib(self) -> None:
        with tempfile.TemporaryDirectory(prefix="s22-wd-under-") as td:
            base = Path(td)
            wdlog = base / "logs" / "watchdog.log"
            marker = "1700000001 OK recent-before-cap"
            # Leave 8 KiB headroom so appending one sample line stays <= 2 MiB
            _seed_log(wdlog, TWO_MIB - 8192, [marker])
            res = _run_watchdog(base, max_ticks=1, extra_env={"S22_WATCHDOG_ROT_EVERY": "1"})
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue(wdlog.is_file())
            self.assertFalse(Path(f"{wdlog}.1").exists())
            self.assertLessEqual(wdlog.stat().st_size, TWO_MIB)
            tail = wdlog.read_text(encoding="utf-8").splitlines()[-2:]
            self.assertEqual(tail[0], marker)
            self.assertIn("state=idle", tail[1])

    def test_rotates_above_2mib_and_preserves_recent_lines(self) -> None:
        with tempfile.TemporaryDirectory(prefix="s22-wd-over-") as td:
            base = Path(td)
            wdlog = base / "logs" / "watchdog.log"
            recent = [
                "1700000101 OK max=31.0C@cpu0 state=idle marker=recent-1",
                "1700000102 OK max=31.5C@cpu0 state=idle marker=recent-2",
            ]
            # Seed at exactly 2 MiB; tick 1 appends a sample (> 2 MiB) and triggers rotation;
            # tick 2 writes a fresh line into the newly created watchdog.log.
            _seed_log(wdlog, TWO_MIB, recent)
            res = _run_watchdog(base, max_ticks=2, extra_env={"S22_WATCHDOG_ROT_EVERY": "1"})
            self.assertEqual(res.returncode, 0, res.stderr)
            rotated = Path(f"{wdlog}.1")
            self.assertTrue(rotated.is_file())
            self.assertGreater(rotated.stat().st_size, TWO_MIB)
            rot_tail = rotated.read_text(encoding="utf-8").splitlines()[-3:]
            self.assertEqual(rot_tail[:2], recent)
            self.assertIn("state=idle", rot_tail[2])
            self.assertTrue(wdlog.is_file())
            fresh_lines = wdlog.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(fresh_lines), 1)
            self.assertIn("state=idle", fresh_lines[0])
            self.assertLess(wdlog.stat().st_size, 4096)

    def test_default_60_tick_cadence_and_2mib_default_cap(self) -> None:
        with tempfile.TemporaryDirectory(prefix="s22-wd-cadence-") as td:
            base = Path(td)
            wdlog = base / "logs" / "watchdog.log"
            marker = "1700000200 OK recent-cadence-marker"
            _seed_log(wdlog, TWO_MIB + 64, [marker])
            # 59 ticks with default ROT_EVERY=60 and default WDMAX=2097152 must NOT rotate yet
            res59 = _run_watchdog(base, max_ticks=59)
            self.assertEqual(res59.returncode, 0, res59.stderr)
            self.assertFalse(Path(f"{wdlog}.1").exists())

            # 61 ticks with default ROT_EVERY=60 rotates on tick 60 and writes tick 61 to fresh log
            _seed_log(wdlog, TWO_MIB + 64, [marker])
            res61 = _run_watchdog(base, max_ticks=61)
            self.assertEqual(res61.returncode, 0, res61.stderr)
            rotated = Path(f"{wdlog}.1")
            self.assertTrue(rotated.is_file())
            rot_lines = rotated.read_text(encoding="utf-8").splitlines()
            self.assertIn(marker, rot_lines[-65:])
            fresh_lines = wdlog.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(fresh_lines), 1)
            self.assertIn("state=idle", fresh_lines[0])

    def test_second_rotation_replaces_dot1_without_unbounded_backups(self) -> None:
        with tempfile.TemporaryDirectory(prefix="s22-wd-second-") as td:
            base = Path(td)
            wdlog = base / "logs" / "watchdog.log"
            rotated = Path(f"{wdlog}.1")
            rotated.parent.mkdir(parents=True, exist_ok=True)
            rotated.write_text("stale-older-generation\n", encoding="utf-8")
            marker = "1700000300 OK second-generation-marker"
            _seed_log(wdlog, TWO_MIB + 128, [marker])
            res = _run_watchdog(base, max_ticks=2, extra_env={"S22_WATCHDOG_ROT_EVERY": "1"})
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue(rotated.is_file())
            self.assertFalse(Path(f"{wdlog}.2").exists())
            rot_text = rotated.read_text(encoding="utf-8")
            self.assertNotIn("stale-older-generation", rot_text)
            self.assertIn(marker, rot_text.splitlines()[-3:])

    def test_signal_log_rotation_still_triggers_above_2mib(self) -> None:
        with tempfile.TemporaryDirectory(prefix="s22-wd-sig-") as td:
            base = Path(td)
            siglog = base / "watchdog-signals.log"
            marker = "1700000400 SIG STOP target=-123 rc=0 why=hot"
            _seed_log(siglog, TWO_MIB + 64, [marker])
            res = _run_watchdog(base, max_ticks=1, extra_env={"S22_WATCHDOG_ROT_EVERY": "1"})
            self.assertEqual(res.returncode, 0, res.stderr)
            sig_rot = Path(f"{siglog}.1")
            self.assertTrue(sig_rot.is_file())
            self.assertFalse(siglog.exists())
            self.assertEqual(sig_rot.read_text(encoding="utf-8").splitlines()[-1], marker)

    def test_rejects_unsafe_job_pids_and_zero_rot_every(self) -> None:
        for bad_pid in ("1", "0", "-1", "not-a-pid", "123 456"):
            with self.subTest(pid=bad_pid), tempfile.TemporaryDirectory(prefix="s22-wd-pid-") as td:
                base = Path(td)
                (base / "job.pid").write_text(f"{bad_pid}\n", encoding="utf-8")
                res = _run_watchdog(base, max_ticks=1, extra_env={"S22_WATCHDOG_ROT_EVERY": "0"})
                self.assertEqual(res.returncode, 0, res.stderr)
                wdlog = base / "logs" / "watchdog.log"
                self.assertIn("state=idle", wdlog.read_text(encoding="utf-8"))
                self.assertFalse((base / "watchdog-signals.log").exists())


if __name__ == "__main__":
    unittest.main()
