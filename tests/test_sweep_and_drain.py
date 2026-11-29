"""Tests for Soulbeet-yielding, capping, and state tracking in
drain-staging.py and rescue-sweep.sh.
"""

import importlib.util
import os
import sqlite3
import stat
import subprocess
import sys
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
                referenced_staging_dirs = set()

                def verify(self, artist, album, titles):
                    if artist == "Artist" and album == "Album":
                        return True, "all 1 track(s) present on disk"
                    return False, "album not in library"

                def references_folder(self, folder):
                    return False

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


class TestDrainStagingSafety(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_drain_staging()

    def _make_beets_db(self, db_path: Path, rows):
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE items (id INTEGER PRIMARY KEY, album_id INTEGER, "
            "path BLOB, albumartist TEXT, artist TEXT, album TEXT, title TEXT)"
        )
        for idx, (path, aa, ar, al, ti) in enumerate(rows, 1):
            p_blob = path.encode("utf-8") if isinstance(path, str) else path
            conn.execute(
                "INSERT INTO items(id, album_id, path, albumartist, artist, album, title) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (idx, idx, p_blob, aa, ar, al, ti),
            )
        conn.commit()
        conn.close()

    def test_staging_path_rows_never_verify(self):
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            lib_dir = tmp / "music"
            dl_dir = tmp / "downloads"
            other_dir = tmp / "other"
            for d in (lib_dir, dl_dir, other_dir):
                d.mkdir()

            # 1. File existing in staging (/downloads/...)
            stg_file = dl_dir / "StagedAlbum" / "01.flac"
            stg_file.parent.mkdir()
            stg_file.write_bytes(b"audio")

            # 2. File existing in an unrelated dir outside LIB_DIR
            other_file = other_dir / "01.flac"
            other_file.write_bytes(b"audio")

            # 3. Symlink inside LIB_DIR pointing out to staging
            sym_dir = lib_dir / "SymArtist" / "SymAlbum"
            sym_dir.mkdir(parents=True)
            sym_file = sym_dir / "01.flac"
            sym_file.symlink_to(stg_file)

            # 4. Real file genuinely inside LIB_DIR
            real_file = lib_dir / "RealArtist" / "RealAlbum" / "01.flac"
            real_file.parent.mkdir(parents=True)
            real_file.write_bytes(b"audio")

            db_path = tmp / "beets.db"
            self._make_beets_db(db_path, [
                # Absolute staging path (the exact bug that caused data loss)
                (str(stg_file), "StagedArtist", "StagedArtist", "StagedAlbum", "Track 1"),
                # Relative traversal escaping LIB_DIR into downloads
                ("../downloads/StagedAlbum/01.flac", "TravArtist", "TravArtist", "TravAlbum", "Track 1"),
                # Absolute path outside LIB_DIR
                (str(other_file), "OtherArtist", "OtherArtist", "OtherAlbum", "Track 1"),
                # Symlink inside LIB_DIR resolving outside LIB_DIR
                ("SymArtist/SymAlbum/01.flac", "SymArtist", "SymArtist", "SymAlbum", "Track 1"),
                # Legitimate relative path inside LIB_DIR
                ("RealArtist/RealAlbum/01.flac", "RealArtist", "RealArtist", "RealAlbum", "Track 1"),
            ])

            lib = self.mod.Library(lib_db=str(db_path), lib_dir=str(lib_dir), dl_dir=str(dl_dir))

            ok, _ = lib.verify("StagedArtist", "StagedAlbum", ["Track 1"])
            self.assertFalse(ok, "staging-path row must never verify as duplicate")

            ok, _ = lib.verify("TravArtist", "TravAlbum", ["Track 1"])
            self.assertFalse(ok, "path traversing outside LIB_DIR must never verify")

            ok, _ = lib.verify("OtherArtist", "OtherAlbum", ["Track 1"])
            self.assertFalse(ok, "path outside LIB_DIR must never verify")

            ok, _ = lib.verify("SymArtist", "SymAlbum", ["Track 1"])
            self.assertFalse(ok, "symlink resolving outside LIB_DIR must never verify")

            ok, why = lib.verify("RealArtist", "RealAlbum", ["Track 1"])
            self.assertTrue(ok, f"real library file should verify, got: {why}")

            self.assertTrue(lib.references_folder(str(stg_file.parent)))
            self.assertFalse(lib.references_folder(str(dl_dir / "UnreferencedAlbum")))

    def test_referenced_staging_folder_never_deleted(self):
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            lib_dir = tmp / "music"
            dl_dir = tmp / "downloads"
            lib_dir.mkdir()
            dl_dir.mkdir()
            old_ts = time.time() - 3600

            # Real library files for both AlbumA and AlbumB
            for name in ("AlbumA", "AlbumB"):
                lf = lib_dir / "Artist" / name / "01.flac"
                lf.parent.mkdir(parents=True)
                lf.write_bytes(b"lib-audio")

            # 1. Referenced staging folder that ALSO has a matching library copy
            ref_dup = dl_dir / "RefDup"
            ref_dup.mkdir()
            f_ref = ref_dup / "01.flac"
            f_ref.write_bytes(b"stg-audio")
            os.utime(f_ref, (old_ts, old_ts))

            # 2. Referenced staging folder with audio only in nested subdir
            #    (audio_files() sees empty top-level, would otherwise rmtree as empty!)
            ref_nested = dl_dir / "RefNested"
            (ref_nested / "Disc 1").mkdir(parents=True)
            f_nested = ref_nested / "Disc 1" / "01.flac"
            f_nested.write_bytes(b"nested-audio")
            os.utime(f_nested, (old_ts, old_ts))

            # 3. Unreferenced staging folder that IS a verified duplicate (should be deleted)
            unref_dup = dl_dir / "UnrefDup"
            unref_dup.mkdir()
            f_unref = unref_dup / "01.flac"
            f_unref.write_bytes(b"dup-audio")
            os.utime(f_unref, (old_ts, old_ts))

            db_path = tmp / "beets.db"
            self._make_beets_db(db_path, [
                ("Artist/AlbumA/01.flac", "Artist", "Artist", "AlbumA", "Track 1"),
                ("Artist/AlbumB/01.flac", "Artist", "Artist", "AlbumB", "Track 1"),
                (str(f_ref), "Artist", "Artist", "AlbumA", "Track 1"),
                (str(f_nested), "Artist", "Artist", "Nested", "Track 1"),
            ])

            def fake_read_tags(path):
                if "RefDup" in path:
                    return "Artist", "AlbumA", "Track 1"
                if "UnrefDup" in path:
                    return "Artist", "AlbumB", "Track 1"
                return None, None, None

            import_calls = []

            def fake_import(folder, singleton):
                import_calls.append(folder)
                return 0, ""

            with mock.patch.object(self.mod, "DL", str(dl_dir)), \
                 mock.patch.object(self.mod, "LIB_DIR", str(lib_dir)), \
                 mock.patch.object(self.mod, "LIB_DB", str(db_path)), \
                 mock.patch.object(self.mod, "read_tags", fake_read_tags), \
                 mock.patch.object(self.mod, "beets_import", fake_import), \
                 mock.patch("sys.argv", ["drain-staging.py", "--sleep", "0"]):
                self.mod.main()

            self.assertTrue(ref_dup.exists(), "referenced staging folder must never be deleted")
            self.assertTrue(ref_nested.exists(), "referenced nested staging folder must never be deleted")
            self.assertFalse(unref_dup.exists(), "unreferenced verified duplicate should be deleted")
            self.assertEqual(import_calls, [])

            # Hard guard on safe_rmtree directly
            lib = self.mod.Library(lib_db=str(db_path), lib_dir=str(lib_dir), dl_dir=str(dl_dir))
            with self.assertRaises(RuntimeError):
                self.mod.safe_rmtree(str(ref_dup), lib)
            self.assertTrue(ref_dup.exists())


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

    def _make_fake_sqlite(self, tmp: Path) -> Path:
        """Minimal sqlite3 CLI shim backed by Python's stdlib sqlite3."""
        shim = tmp / "fake-sqlite3"
        shim.write_text(f"""#!{sys.executable}
import sqlite3, sys
args = sys.argv[1:]
sep = "|"
db = None
sql = None
i = 0
while i < len(args):
    a = args[i]
    if a == "-readonly":
        i += 1
    elif a == "-cmd":
        i += 2
    elif a == "-separator":
        sep = args[i + 1]
        i += 2
    elif db is None:
        db = a
        i += 1
    else:
        sql = a
        i += 1
conn = sqlite3.connect(f"file:{{db}}?mode=ro", uri=True)
for row in conn.execute(sql):
    print(sep.join("" if v is None else str(v) for v in row))
""")
        shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
        return shim

    def test_finish_interrupted_imports_moves_existing_and_caps(self):
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            dl = tmp / "downloads"
            dl.mkdir()
            exec_log = tmp / "exec.log"
            now = time.time()

            # Settled album 101 (2 tracks exist)
            a1 = self._make_album(dl, "Alb1 [1111]", now - 3600, num_files=2)
            # Settled album 102 (1 track exists, 1 track missing)
            a2 = self._make_album(dl, "Alb2 [2222]", now - 3600, num_files=1)
            # Settled album 103 (exists, should be skipped due to SWEEP_MAX_STAGED_MOVES=2)
            a3 = self._make_album(dl, "Alb3 [3333]", now - 3600, num_files=1)
            # Recent/busy album 104 (mtime within SETTLE_MINUTES -> skipped)
            a4 = self._make_album(dl, "Alb4 [4444]", now - 60, num_files=1)
            # Normal folder for folder loop
            self._make_album(dl, "NormalImport [5555]", now - 3600, num_files=1)

            db_path = tmp / "beets.db"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, album_id INTEGER, path BLOB)")
            conn.executemany("INSERT INTO items VALUES (?, ?, ?)", [
                (10, 101, f"/downloads/{a1.name}/01 track.flac".encode()),
                (11, 101, f"/downloads/{a1.name}/02 track.flac".encode()),
                (20, 102, f"/downloads/{a2.name}/01 track.flac".encode()),
                (21, 102, f"/downloads/{a2.name}/99 missing.flac".encode()),
                (30, 103, f"/downloads/{a3.name}/01 track.flac".encode()),
                (40, 104, f"/downloads/{a4.name}/01 track.flac".encode()),
                (50, 105, b"Artist/Normal/01.flac"),
            ])
            conn.commit()
            conn.close()

            docker_bin = self._make_fake_docker(
                tmp,
                top_script='    printf "PID COMMAND\\n1 /app/server/server\\n"',
                exec_script=f'    echo "$@" >> "{exec_log}"\n    exit 0',
            )
            sqlite_bin = self._make_fake_sqlite(tmp)

            env = os.environ.copy()
            env.update({
                "DL_HOST": str(dl),
                "LIB_DB_HOST": str(db_path),
                "SQLITE_BIN": str(sqlite_bin),
                "SWEEP_STATE_FILE": str(tmp / "state.tsv"),
                "LOCK": str(tmp / "sweep.lock"),
                "DOCKER_BIN": str(docker_bin),
                "SWEEP_MAX_STAGED_MOVES": "2",
                "SWEEP_MAX_FOLDERS": "1",
                "SWEEP_MAX_MINUTES": "5",
                "SWEEP_YIELD_POLL_SECONDS": "1",
                "SWEEP_YIELD_MAX_SECONDS": "2",
            })

            r = subprocess.run(["bash", str(RESCUE_SWEEP)], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            calls = exec_log.read_text().splitlines()
            # First two calls must be beet move for album 101 (ids 10, 11) and album 102 (only existing id 20)
            self.assertGreaterEqual(len(calls), 3)
            self.assertIn(" move id:10 , id:11", calls[0])
            self.assertIn(" move id:20", calls[1])
            self.assertNotIn("id:21", calls[1])
            # Third call is the folder loop's beet import (album 103 was capped, 104 was busy)
            self.assertIn(" import ", calls[2])
            self.assertNotIn("id:30", "\n".join(calls))
            self.assertNotIn("id:40", "\n".join(calls))
            self.assertIn("Interrupted imports finished: 2 moved, 0 failed", r.stdout)

    def test_finish_interrupted_imports_yields_when_soulbeet_active(self):
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            dl = tmp / "downloads"
            dl.mkdir()
            exec_log = tmp / "exec.log"
            now = time.time()
            a1 = self._make_album(dl, "Alb1 [1111]", now - 3600, num_files=1)

            db_path = tmp / "beets.db"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, album_id INTEGER, path BLOB)")
            conn.execute(
                "INSERT INTO items VALUES (?, ?, ?)",
                (10, 101, f"/downloads/{a1.name}/01 track.flac".encode()),
            )
            conn.commit()
            conn.close()

            docker_bin = self._make_fake_docker(
                tmp,
                top_script=(
                    '    printf "PID COMMAND\\n'
                    '1 /app/server/server\\n'
                    '42 /usr/bin/python3 -P -c # Runs one beets import: beets\\n"'
                ),
                exec_script=f'    echo "$@" >> "{exec_log}"\n    exit 0',
            )
            sqlite_bin = self._make_fake_sqlite(tmp)

            env = os.environ.copy()
            env.update({
                "DL_HOST": str(dl),
                "LIB_DB_HOST": str(db_path),
                "SQLITE_BIN": str(sqlite_bin),
                "SWEEP_STATE_FILE": str(tmp / "state.tsv"),
                "LOCK": str(tmp / "sweep.lock"),
                "DOCKER_BIN": str(docker_bin),
                "SWEEP_MAX_STAGED_MOVES": "5",
                "SWEEP_YIELD_POLL_SECONDS": "1",
                "SWEEP_YIELD_MAX_SECONDS": "1",
                "SWEEP_MAX_MINUTES": "5",
            })

            r = subprocess.run(["bash", str(RESCUE_SWEEP)], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(exec_log.exists(), "must never call beet move or import while Soulbeet is active")
            self.assertIn("Soulbeet import active; waiting before [staged:album:101]", r.stdout)
            self.assertIn("yielding until next run", r.stdout)


if __name__ == "__main__":
    unittest.main()
