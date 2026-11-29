"""Tests for Soulbeet-yielding, capping, and state tracking in
drain-staging.py and rescue-sweep.sh.
"""

import importlib.util
import os
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
RESCUE_SWEEP = REPO_ROOT / "rescue-sweep.sh"
DRAIN_STAGING = REPO_ROOT / "drain-staging.py"


def load_drain_staging():
    spec = importlib.util.spec_from_file_location("drain_staging", DRAIN_STAGING)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestDrainStagingYield(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_drain_staging()

    def test_is_beets_import_cmdline(self):
        fn = self.mod.is_beets_import_cmdline
        # Soulbeet's embedded beets import runner
        self.assertTrue(fn([
            "/usr/bin/python3", "-P", "-c",
            "# Runs one beets import: beets' own CLI (beets.ui.main)\nimport beets",
        ]))
        # Direct or python-invoked beet import
        self.assertTrue(fn([
            "/usr/bin/python3", "/opt/venv/bin/beet",
            "-c", "/config/config.yaml",
            "-l", "/data/beets-libraries/music/.beets_library.db",
            "-d", "/music", "import", "-q", "/downloads/Album",
        ]))
        self.assertTrue(fn(["beet", "import", "-q", "-s", "/downloads/Track"]))
        self.assertTrue(fn(["/opt/venv/bin/beet", "-v", "import", "/downloads/Album"]))

        # Non-import processes must not trigger yielding
        self.assertFalse(fn([]))
        self.assertFalse(fn(["/tini", "--", "/app/server/server"]))
        self.assertFalse(fn(["/app/server/server"]))
        self.assertFalse(fn(["python3", "/tmp/drain-staging.py"]))
        self.assertFalse(fn(["/usr/bin/python3", "/opt/venv/bin/beet", "ls", "import"]))
        self.assertFalse(fn(["/usr/bin/python3", "/opt/venv/bin/beet", "stats"]))

    def test_soulbeet_import_active_proc_scan(self):
        with tempfile.TemporaryDirectory() as proc:
            def write_proc(pid, args):
                d = Path(proc) / str(pid)
                d.mkdir()
                (d / "cmdline").write_bytes(b"\x00".join(a.encode() for a in args) + b"\x00")

            write_proc(1, ["/tini", "--", "/app/server/server"])
            write_proc(8, ["/app/server/server"])
            write_proc(42, ["python3", "/tmp/drain-staging.py"])
            self.assertFalse(self.mod.soulbeet_import_active(proc_root=proc, own_pid=42))

            write_proc(100, [
                "/usr/bin/python3", "-P", "-c",
                "# Runs one beets import: beets' own CLI",
            ])
            self.assertTrue(self.mod.soulbeet_import_active(proc_root=proc, own_pid=42))
            # Excluding the runner's own pid ignores it
            self.assertFalse(self.mod.soulbeet_import_active(proc_root=proc, own_pid=100))

    def test_wait_for_soulbeet_idle_immediately(self):
        sleeps = []
        ok, waited = self.mod.wait_for_soulbeet(
            poll_seconds=10, max_seconds=60,
            is_active=lambda: False,
            sleep_fn=sleeps.append,
            monotonic_fn=lambda: 0.0,
        )
        self.assertEqual((ok, waited), (True, False))
        self.assertEqual(sleeps, [])

    def test_wait_for_soulbeet_becomes_idle(self):
        states = iter([True, True, False])
        clock = [0.0]
        sleeps = []

        def fake_sleep(s):
            sleeps.append(s)
            clock[0] += s

        ok, waited = self.mod.wait_for_soulbeet(
            poll_seconds=10, max_seconds=60,
            is_active=lambda: next(states),
            sleep_fn=fake_sleep,
            monotonic_fn=lambda: clock[0],
        )
        self.assertEqual((ok, waited), (True, True))
        self.assertEqual(sleeps, [10, 10])

    def test_wait_for_soulbeet_times_out_and_never_allows_import(self):
        clock = [0.0]
        sleeps = []

        def fake_sleep(s):
            sleeps.append(s)
            clock[0] += s

        ok, waited = self.mod.wait_for_soulbeet(
            poll_seconds=10, max_seconds=25,
            is_active=lambda: True,
            sleep_fn=fake_sleep,
            monotonic_fn=lambda: clock[0],
        )
        self.assertEqual((ok, waited), (False, True))
        self.assertEqual(sleeps, [10, 10, 5])

    def test_main_yields_imports_but_still_cleans_verified_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            dl = Path(tmp) / "downloads"
            dl.mkdir()
            old_ts = time.time() - 3600

            # 1. Folder needing import (untagged)
            need_import = dl / "A_NeedImport"
            need_import.mkdir()
            f1 = need_import / "01.flac"
            f1.write_bytes(b"fake")
            os.utime(f1, (old_ts, old_ts))

            # 2. Second folder needing import (should yield without re-waiting)
            need_import_2 = dl / "B_NeedImport2"
            need_import_2.mkdir()
            f2 = need_import_2 / "01.flac"
            f2.write_bytes(b"fake")
            os.utime(f2, (old_ts, old_ts))

            # 3. Verified duplicate folder (should still be cleaned up)
            dup = dl / "C_VerifiedDup"
            dup.mkdir()
            f3 = dup / "01.flac"
            f3.write_bytes(b"fake")
            os.utime(f3, (old_ts, old_ts))

            class FakeLib:
                by_album = {("artist", "album"): [("/music/01.flac", "track")]}

                def verify(self, artist, album, titles):
                    if artist == "Artist" and album == "Album":
                        return True, "all 1 track(s) present on disk"
                    return False, "album not in library"

            def fake_read_tags(path):
                if "C_VerifiedDup" in path:
                    return "Artist", "Album", "Track"
                return None, None, None

            wait_calls = []
            import_calls = []

            def fake_wait(**kwargs):
                wait_calls.append(kwargs)
                return False, True

            def fake_import(folder, singleton):
                import_calls.append((folder, singleton))
                return 0, ""

            with mock.patch.object(self.mod, "DL", str(dl)), \
                 mock.patch.object(self.mod, "Library", FakeLib), \
                 mock.patch.object(self.mod, "read_tags", fake_read_tags), \
                 mock.patch.object(self.mod, "wait_for_soulbeet", fake_wait), \
                 mock.patch.object(self.mod, "beets_import", fake_import), \
                 mock.patch("sys.argv", ["drain-staging.py", "--sleep", "0"]):
                self.mod.main()

            self.assertEqual(len(wait_calls), 1)
            self.assertEqual(import_calls, [])
            self.assertTrue(need_import.exists())
            self.assertTrue(need_import_2.exists())
            self.assertFalse(dup.exists())


class TestRescueSweepScript(unittest.TestCase):
    def _make_fake_docker(self, tmp: Path, top_script: str, exec_script: str) -> Path:
        docker_bin = tmp / "fake-docker"
        docker_bin.write_text(f"""#!/bin/bash
cmd="$1"
shift
case "$cmd" in
  ps)
    echo "soulbeet"
    ;;
  top)
{top_script}
    ;;
  exec)
{exec_script}
    ;;
  *)
    exit 1
    ;;
esac
""")
        docker_bin.chmod(docker_bin.stat().st_mode | stat.S_IXUSR)
        return docker_bin

    def _make_album(self, dl: Path, name: str, mtime: float, num_files: int = 2) -> Path:
        d = dl / name
        d.mkdir(parents=True, exist_ok=True)
        for i in range(num_files):
            f = d / f"0{i + 1} track.flac"
            f.write_bytes(b"audio")
            os.utime(f, (mtime, mtime))
        os.utime(d, (mtime, mtime))
        return d

    def test_bash_syntax(self):
        r = subprocess.run(["bash", "-n", str(RESCUE_SWEEP)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_ordering_caps_state_and_special_names(self):
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            dl = tmp / "downloads"
            dl.mkdir()
            state_file = tmp / "sweep-state.tsv"
            lock_file = tmp / "sweep.lock"
            order_log = tmp / "order.log"

            now = time.time()
            # Create folders with distinct mtimes (oldest first) + special chars
            self._make_album(dl, "Z_oldest [2020]", now - 7200, num_files=2)
            self._make_album(dl, "'Til Death $pecial [1111]", now - 5400, num_files=1)
            self._make_album(dl, "A_already_present [2222]", now - 3600, num_files=2)
            self._make_album(dl, "B_newer [3333]", now - 1800, num_files=2)
            self._make_album(dl, "C_busy [4444]", now - 60, num_files=2)
            (dl / ".decodecheck").mkdir()
            (dl / "D_empty").mkdir()
            os.utime(dl / "D_empty", (now - 8000, now - 8000))

            docker_bin = self._make_fake_docker(
                tmp,
                top_script='    printf "PID COMMAND\\n1 /tini -- /app/server/server\\n8 /app/server/server\\n"',
                exec_script=f'''    # Last arg is /downloads/<name>
    target="${{@: -1}}"
    base="$(basename "$target")"
    printf '%s\\n' "$base" >> "{order_log}"
    if [[ "$base" == *"already_present"* ]]; then
      echo "This album is already in the library!"
      exit 0
    fi
    # Simulate beets move: yes removing the staging dir
    rm -rf "{dl}/$base"
    exit 0
''',
            )

            env = os.environ.copy()
            env.update({
                "DL_HOST": str(dl),
                "SWEEP_STATE_FILE": str(state_file),
                "LOCK": str(lock_file),
                "DOCKER_BIN": str(docker_bin),
                "SWEEP_MAX_FOLDERS": "3",
                "SWEEP_MAX_MINUTES": "5",
                "SWEEP_RETRY_HOURS": "6",
                "SWEEP_YIELD_POLL_SECONDS": "1",
                "SWEEP_YIELD_MAX_SECONDS": "2",
            })

            r1 = subprocess.run(["bash", str(RESCUE_SWEEP)], env=env, capture_output=True, text=True)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            imported_order = order_log.read_text().splitlines()
            # Oldest 3 audio dirs attempted in oldest-mtime-first order; D_empty skipped before cap;
            # B_newer and C_busy remain unvisited because cap=3 was hit.
            self.assertEqual(imported_order, [
                "Z_oldest [2020]",
                "'Til Death $pecial [1111]",
                "A_already_present [2222]",
            ])
            self.assertIn(
                "2 imported, 1 already-present, 0 busy, 1 empty, 0 skipped-recent, 0 waited-for-soulbeet, 0 failed, 2 remaining",
                r1.stdout,
            )
            # State file keeps only still-existing folder (already-present); moved dirs pruned
            state_lines = state_file.read_text().splitlines()
            self.assertEqual(len(state_lines), 1)
            self.assertTrue(state_lines[0].startswith("A_already_present [2222]\t"))
            self.assertTrue(state_lines[0].endswith("\talready-present"))

            # Run 2: A_already_present must be skipped-recent; B_newer imported; C_busy busy
            order_log.unlink()
            r2 = subprocess.run(["bash", str(RESCUE_SWEEP)], env=env, capture_output=True, text=True)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(order_log.read_text().splitlines(), ["B_newer [3333]"])
            self.assertIn(
                "1 imported, 0 already-present, 1 busy, 1 empty, 1 skipped-recent, 0 waited-for-soulbeet, 0 failed, 0 remaining",
                r2.stdout,
            )

    def test_yields_when_soulbeet_stays_active(self):
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            dl = tmp / "downloads"
            dl.mkdir()
            exec_log = tmp / "exec.log"
            now = time.time()
            self._make_album(dl, "Album1 [aaaa]", now - 3600)

            docker_bin = self._make_fake_docker(
                tmp,
                top_script=(
                    '    printf "PID COMMAND\\n'
                    '1 /tini -- /app/server/server\\n'
                    '42 /usr/bin/python3 -P -c # Runs one beets import: beets\\n"'
                ),
                exec_script=f'    echo "CALLED" >> "{exec_log}"\n    exit 0',
            )

            env = os.environ.copy()
            env.update({
                "DL_HOST": str(dl),
                "SWEEP_STATE_FILE": str(tmp / "state.tsv"),
                "LOCK": str(tmp / "sweep.lock"),
                "DOCKER_BIN": str(docker_bin),
                "SWEEP_YIELD_POLL_SECONDS": "1",
                "SWEEP_YIELD_MAX_SECONDS": "1",
                "SWEEP_MAX_MINUTES": "5",
            })

            r = subprocess.run(["bash", str(RESCUE_SWEEP)], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(exec_log.exists(), "must never call beet import while Soulbeet is active")
            self.assertIn("Soulbeet import active; waiting", r.stdout)
            self.assertIn("yielding until next run", r.stdout)
            self.assertIn("0 imported, 0 already-present, 0 busy, 0 empty, 0 skipped-recent, 1 waited-for-soulbeet, 0 failed, 1 remaining", r.stdout)

    def test_waits_then_proceeds_once_soulbeet_idle(self):
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            dl = tmp / "downloads"
            dl.mkdir()
            counter = tmp / "top-count"
            exec_log = tmp / "exec.log"
            now = time.time()
            self._make_album(dl, "Album1 [bbbb]", now - 3600)

            docker_bin = self._make_fake_docker(
                tmp,
                top_script=f'''    n=0
    [ -f "{counter}" ] && n=$(cat "{counter}")
    n=$((n + 1))
    echo "$n" > "{counter}"
    if [ "$n" -eq 1 ]; then
      printf "PID COMMAND\\n1 /app/server/server\\n99 /usr/bin/python3 /opt/venv/bin/beet -c /config/config.yaml import -q /downloads/Other\\n"
    else
      printf "PID COMMAND\\n1 /app/server/server\\n"
    fi
''',
                exec_script=f'    echo "$@" >> "{exec_log}"\n    rm -rf "{dl}/Album1 [bbbb]"\n    exit 0',
            )

            env = os.environ.copy()
            env.update({
                "DL_HOST": str(dl),
                "SWEEP_STATE_FILE": str(tmp / "state.tsv"),
                "LOCK": str(tmp / "sweep.lock"),
                "DOCKER_BIN": str(docker_bin),
                "SWEEP_YIELD_POLL_SECONDS": "1",
                "SWEEP_YIELD_MAX_SECONDS": "5",
                "SWEEP_MAX_MINUTES": "5",
            })

            r = subprocess.run(["bash", str(RESCUE_SWEEP)], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(exec_log.exists())
            self.assertIn("Soulbeet idle after", r.stdout)
            self.assertIn("1 imported, 0 already-present, 0 busy, 0 empty, 0 skipped-recent, 1 waited-for-soulbeet, 0 failed, 0 remaining", r.stdout)


if __name__ == "__main__":
    unittest.main()
