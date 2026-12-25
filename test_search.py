#!/usr/bin/env python3
"""Tests for search and for keeping the index safe.

Uses a temporary database and temporary media files; your real index is not
opened. No Ollama or ffmpeg needed.

Run:  python3 test_search.py
"""
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import asset_manager as am


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="am_search_test_")).resolve()
        self.saved = (am.DB_PATH, am.BACKUP_DIR, am.ollama_describe,
                      am.make_jpeg)
        am.DB_PATH = self.tmp / "index.db"
        am.BACKUP_DIR = self.tmp / "backups"
        self.lib = self.tmp / "documents" / "library"
        self.lib.mkdir(parents=True)
        conn = am.connect()
        am.ensure_schema(conn)
        conn.execute("INSERT INTO roots (path) VALUES (?)", (str(self.lib),))
        conn.commit()
        conn.close()

    def tearDown(self):
        am.DB_PATH, am.BACKUP_DIR, am.ollama_describe, am.make_jpeg = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add(self, rel, desc="", keywords="", kind=None, width=None, height=None):
        path = str(self.lib / rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        Path(path).write_bytes(rel.encode())
        st = os.stat(path)
        tokens = am.name_tokens(path)
        conn = am.connect()
        conn.execute(
            "INSERT INTO files (path,name,ext,type,size,mtime,width,height,"
            "description,model_keywords,name_keywords,keywords) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (path, os.path.basename(path), os.path.splitext(path)[1],
             kind or am.classify(path), st.st_size, st.st_mtime, width, height,
             desc, keywords, ", ".join(tokens),
             ", ".join(am.dedupe(tokens + am._split_keywords(keywords)))))
        conn.commit()
        conn.close()
        return path

    def names(self, q, **kw):
        return [r["name"] for r in am.search(q, **kw)]

    def row(self, path):
        conn = am.connect()
        r = conn.execute("SELECT * FROM files WHERE path=?", (path,)).fetchone()
        conn.close()
        return r


class SearchTests(Base):
    def test_plurals_and_verb_forms(self):
        self.add("a.mp4", "man praying", "man, praying")
        self.add("b.mp4", "two women and a car", "women, car")
        for q in ("pray", "prays", "prayer"):
            self.assertEqual(self.names(q), ["a.mp4"], q)
        self.assertEqual(self.names("cars"), ["b.mp4"])
        self.assertEqual(self.names("woman"), ["b.mp4"])

    def test_synonyms(self):
        self.add("fast woosh.wav")
        self.add("m.jpg", "a mosque", "mosque")
        self.assertEqual(self.names("swoosh"), ["fast woosh.wav"])
        self.assertEqual(self.names("masjid"), ["m.jpg"])

    def test_typos_are_corrected_and_reported(self):
        self.add("sky.mp4", "night sky", "night, sky, mosque")
        res = am.search_full("nigth mosqe")
        self.assertEqual([r["name"] for r in res["results"]], ["sky.mp4"])
        self.assertEqual(res["corrections"],
                         {"nigth": "night", "mosqe": "mosque"})

    def test_glued_and_camel_case_names(self):
        self.add("RedBalltippingdown.mov")
        self.add("pointconnect.mov")
        self.add("connection points.mov")
        self.assertEqual(self.names("ball tipping"), ["RedBalltippingdown.mov"])
        self.assertEqual(self.names("point connect")[0], "pointconnect.mov")

    def test_non_latin_query_does_not_return_everything(self):
        self.add("دع_الدنيا.mp3")
        self.add("other.mp3")
        self.assertEqual(self.names("الدنيا"), ["دع_الدنيا.mp3"])
        self.assertEqual(self.names("دُنيا"), ["دع_الدنيا.mp3"])   # with vowel mark
        self.assertEqual(self.names("مسجد"), [])

    def test_folder_names_search_but_not_the_path_above_the_root(self):
        self.add("nasheeds/one.mp3")
        self.add("acapella/egypt song.mp3")
        self.assertEqual(self.names("nasheed"), ["one.mp3"])
        self.assertEqual(self.names("acapella egypt"), ["egypt song.mp3"])
        self.assertEqual(self.names("documents"), [])

    def test_full_matches_first_partial_on_request(self):
        self.add("both.mp4", "", "red, car")
        self.add("one.mp4", "", "red, door")
        res = am.search_full("red car")
        self.assertEqual([r["name"] for r in res["results"]], ["both.mp4"])
        self.assertEqual(res["more_partial"], 1)
        res = am.search_full("red car", include_partial=True)
        self.assertEqual([r["partial"] for r in res["results"]], [False, True])
        res = am.search_full("red zebra")
        self.assertEqual((res["mode"], res["total"]), ("partial", 2))

    def test_negated_model_keywords_are_ignored(self):
        self.add("empty.jpg", "a street with no people", "street, no people")
        self.add("crowd.jpg", "a street full of people", "street, people")
        self.assertEqual(self.names("people"), ["crowd.jpg"])
        self.assertEqual(self.names("street -people"), ["empty.jpg"])

    def test_exclusions_and_phrases(self):
        self.add("carpet.jpg", "", "carpet, black wall, white background")
        self.add("car.jpg", "", "car, black background")
        self.add("night.jpg", "", "car, nighttime")
        self.assertEqual(sorted(self.names("-car")), ["carpet.jpg"])
        # whole word ranks above the word-beginning match; "nighttime" drops out
        self.assertEqual(self.names("car -night"), ["car.jpg", "carpet.jpg"])
        self.assertEqual(self.names('"black background"'), ["car.jpg"])
        self.assertEqual(self.names("“black background”"), ["car.jpg"])

    def test_filler_words(self):
        self.add("a.jpg", "man beside a car", "man, car")
        self.add("b.jpg", "indoor scene", "indoor")
        self.assertEqual(self.names("a man in the car"), ["a.jpg"])

    def test_filters(self):
        self.add("sub/tall.mp4", "", "tree", width=1080, height=1920)
        self.add("wide.mp4", "", "tree", width=3840, height=2160)
        self.assertEqual(self.names("tree", orientations=["vertical"]), ["tall.mp4"])
        self.assertEqual(self.names("tree", under=str(self.lib / "sub")), ["tall.mp4"])
        self.assertEqual(self.names("tree", types=[]), [])
        self.assertEqual(self.names("4k tree"), ["wide.mp4"])
        conn = am.connect()
        conn.execute("UPDATE roots SET enabled = 0")
        conn.commit()
        conn.close()
        self.assertEqual(self.names("tree"), [])

    def test_total_and_limit(self):
        for i in range(12):
            self.add(f"tree{i}.jpg")
        res = am.search_full("tree", limit=5)
        self.assertEqual((len(res["results"]), res["total"]), (5, 12))

    def test_edits_show_up_immediately(self):
        path = self.add("x.jpg")
        self.assertEqual(self.names("giraffe"), [])
        conn = am.connect()
        conn.execute("UPDATE files SET keywords='giraffe' WHERE path=?", (path,))
        conn.commit()
        conn.close()
        self.assertEqual(self.names("giraffe"), ["x.jpg"])


class SafetyTests(Base):
    def fake_model(self, fail=False):
        am.make_jpeg = lambda path, kind, td: (path, None, 100, 100)

        def describe(_):
            if fail:
                raise RuntimeError("model offline")
            return "new description", ["fresh"]
        am.ollama_describe = describe

    def test_reindex_keeps_hidden_folders_and_typed_keywords(self):
        path = self.add("a.jpg", "old", "old")
        away = str(self.tmp / "unplugged")
        conn = am.connect()
        conn.execute("INSERT INTO roots (path) VALUES (?)", (away,))
        conn.execute("INSERT INTO files (path,name,type,size,mtime) "
                     "VALUES (?,'z.jpg','image',1,1)", (away + "/z.jpg",))
        conn.execute("UPDATE files SET keywords='old, mine' WHERE path=?", (path,))
        conn.commit()
        conn.close()
        self.fake_model()
        am.run_scan(full=True)
        self.assertIsNotNone(self.row(away + "/z.jpg"))
        self.assertEqual(self.row(path)["description"], "new description")
        self.assertIn("mine", self.row(path)["keywords"])

    def test_failed_analysis_keeps_old_text(self):
        path = self.add("a.jpg", "keep me", "keep")
        self.fake_model(fail=True)
        conn = am.connect()
        self.assertFalse(am.index_one(conn, path))
        conn.close()
        self.assertEqual(self.row(path)["description"], "keep me")

    def test_rename_keeps_typed_keywords(self):
        path = self.add("a.jpg", "", "tree")
        conn = am.connect()
        conn.execute("UPDATE files SET keywords='tree, mine'")
        am.rename_update(conn, path, str(self.lib / "b.jpg"))
        conn.close()
        self.assertIn("mine", self.row(str(self.lib / "b.jpg"))["keywords"])

    def test_backup_paths_and_restoring_the_oldest(self):
        self.add("a.jpg")
        self.assertIsNone(am._backup_file(str(am.BACKUP_DIR / ".." / "index.db")))
        first = Path(am.create_backup("manual"))
        oldest = first.with_name("asset_index_20000101_000000_manual.db")
        first.rename(oldest)
        for i in range(am.MAX_BACKUPS - 1):
            shutil.copy(oldest, am.BACKUP_DIR / f"asset_index_2001010{i:02d}_x.db")
        self.assertTrue(am.restore_backup(str(oldest))["restored"])
        escaped = am.create_backup("../../evil")
        self.assertEqual(Path(escaped).parent, am.BACKUP_DIR)

    def test_server_refuses_other_web_sites(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), am.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]

        def status(method, url, headers):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request(method, url, body="{}" if method == "POST" else None,
                      headers=headers)
            r = c.getresponse()
            r.read()
            c.close()
            return r.status
        try:
            self.assertEqual(status("GET", "/api/search?q=x", {}), 200)
            self.assertEqual(status("GET", "/api/search?q=x",
                                    {"Host": "evil.example"}), 403)
            self.assertEqual(status("POST", "/api/cancel",
                                    {"Origin": "https://evil.example"}), 403)
            self.assertEqual(status("POST", "/api/cancel",
                                    {"Origin": f"http://127.0.0.1:{port}"}), 200)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
