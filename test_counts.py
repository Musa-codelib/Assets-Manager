#!/usr/bin/env python3
"""Regression tests for folder-tree / status counting.

Guards against the bug where folder_tree() counted each file once per
ancestor directory (sounds showed 2667 instead of 1036).

Run:  python3 test_counts.py
Exit code 0 = all passed.
"""
import os
import shutil
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import asset_manager as am

FAILURES = []


def check(name, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    if not cond:
        FAILURES.append(name)
    print(f"  {status}  {name}" + (f"  ({detail})" if detail else ""))


def db_count(conn, prefix):
    """Ground truth: rows whose path is prefix itself or under it."""
    return conn.execute(
        "SELECT COUNT(*) FROM files WHERE path = ? OR path LIKE ? ESCAPE '\\'",
        (prefix, am._like_escape(prefix) + "/%")).fetchone()[0]


def assert_tree_matches_db(label):
    """Every node's count must equal the real DB count for its subtree."""
    tree = am.folder_tree()
    conn = am.connect()

    def walk(node):
        truth = db_count(conn, node["path"])
        check(f"[{label}] count == DB truth for {node['name']}",
              node["count"] == truth,
              f"tree={node['count']} db={truth}")
        # subtree arithmetic: count == own files + children counts
        child_sum = node.get("files", 0) + sum(c["count"] for c in node["children"])
        check(f"[{label}] subtree arithmetic for {node['name']}",
              node["count"] == child_sum,
              f"count={node['count']} files+children={child_sum}")
        for c in node["children"]:
            walk(c)

    for root in tree:
        walk(root)

    # roots sum == status total
    status = am.status_payload()
    roots_sum = sum(r["count"] for r in tree)
    check(f"[{label}] roots sum == status total_files",
          roots_sum == status["total_files"],
          f"tree={roots_sum} status={status['total_files']}")


# ---------------------------------------------------------------- real DB
print("\n=== 1. Real index (asset_index.db) ===")
if os.path.exists(am.DB_PATH):
    # Freeze a consistent snapshot first: a scan may be writing to the DB
    # concurrently (the user can hit Refresh at any time), which would make
    # a live tree-vs-DB comparison race and report false mismatches.
    import sqlite3 as _sq
    snap_path = tempfile.mktemp(prefix="am_snap_", suffix=".db")
    _src = _sq.connect(str(am.DB_PATH))
    _dst = _sq.connect(snap_path)
    _src.backup(_dst)          # consistent copy even mid-write (WAL-safe)
    _dst.close()
    _src.close()
    _orig_db = am.DB_PATH
    am.DB_PATH = type(am.DB_PATH)(snap_path)   # folder_tree/status read snapshot
    try:
        st = am.status_payload()
        if st["running"]:
            print("  NOTE  scan is running — testing against a frozen snapshot")
        assert_tree_matches_db("real")
    finally:
        am.DB_PATH = _orig_db
        os.unlink(snap_path)
else:
    print("  SKIP  no asset_index.db found")


# ------------------------------------------------------- synthetic edge cases
print("\n=== 2. Synthetic tree (edge cases) ===")
tmp = tempfile.mkdtemp(prefix="am_count_test_")
try:
    # Build a nasty structure:
    #   root/                    <- files directly in root
    #   root/deep/a/b/c/file.mp4 <- deeply nested (the original bug)
    #   root/.hidden/x.mp3       <- hidden dir (walk skips it)
    #   root/weird 100%/us_42.mp4<- LIKE metacharacters % and _
    #   root/empty/              <- empty folder (no files)
    structure = [
        "deep/a/b/c",
        ".hidden",
        "weird 100%/us_42_dir",
        "empty",
    ]
    for d in structure:
        os.makedirs(os.path.join(tmp, d), exist_ok=True)

    files = [
        "rootfile.mp4",                      # directly in root
        "deep/a/b/c/nested.mp4",             # deep nesting = old bug
        "deep/a/shallow.png",
        ".hidden/x.mp3",                     # hidden dir
        "weird 100%/us_42_dir/shot.mp4",     # % and _ in path
        "weird 100%/us_42_dir/other.mp3",
    ]
    for f in files:
        with open(os.path.join(tmp, f), "wb") as fh:
            fh.write(b"x")

    # Register temp dir as a root and insert rows directly (no scan needed)
    conn = am.connect()
    am.ensure_schema(conn)
    conn.execute("DELETE FROM files WHERE path LIKE ?", (am._like_escape(tmp) + "/%",))
    conn.execute("DELETE FROM roots WHERE path=?", (tmp,))
    conn.execute("INSERT INTO roots(path, enabled) VALUES(?, 1)", (tmp,))
    for f in files:
        conn.execute(
            "INSERT OR REPLACE INTO files(path, name, type, size, mtime) "
            "VALUES(?, ?, 'video', 1, 1)",
            (os.path.join(tmp, f), os.path.basename(f)))
    conn.commit()

    # Freeze a snapshot so the concurrent scan can't race these checks either
    snap_path = tempfile.mktemp(prefix="am_snap_", suffix=".db")
    _src = sqlite3.connect(str(am.DB_PATH))
    _dst = sqlite3.connect(snap_path)
    _src.backup(_dst)
    _dst.close()
    _src.close()
    _orig_db = am.DB_PATH
    am.DB_PATH = type(am.DB_PATH)(snap_path)
    try:
        assert_tree_matches_db("synthetic")

        # Extra targeted assertions
        tree = am.folder_tree()
        root = next(r for r in tree if r["path"] == tmp)

        def find(node, name):
            if node["name"] == name:
                return node
            for c in node["children"]:
                hit = find(c, name)
                if hit:
                    return hit
            return None

        deep_c = find(root, "c")
        check("deep folder counts exactly its own files",
              deep_c is not None and deep_c["count"] == 1,
              f"count={deep_c['count'] if deep_c else 'missing'}")
        check("root counts files directly in it + hidden-dir files "
              "(attributed to nearest visible ancestor by design)",
              root["files"] == 2, f"files={root['files']} expected=2 "
              "(rootfile.mp4 + .hidden/x.mp3)")
        check("total == number of indexed files (no inflation)",
              root["count"] == len(files), f"count={root['count']} expected={len(files)}")
        check("empty folder appears with count 0",
              find(root, "empty") is not None and find(root, "empty")["count"] == 0)

        # status must agree with tree for this root
        st = am.status_payload()
        folder_files = next((f["files"] for f in st["folders"] if f["path"] == tmp), None)
        check("status folder count == tree root count",
              folder_files == root["count"],
              f"status={folder_files} tree={root['count']}")
    finally:
        am.DB_PATH = _orig_db
        os.unlink(snap_path)
finally:
    # clean up test rows but keep the real DB intact
    try:
        conn = am.connect()
        conn.execute("DELETE FROM files WHERE path LIKE ? ESCAPE '\\'",
                     (am._like_escape(tmp) + "/%",))
        conn.execute("DELETE FROM roots WHERE path=?", (tmp,))
        conn.commit()
        left = conn.execute("SELECT COUNT(*) FROM files WHERE path LIKE ? ESCAPE '\\'",
                            (am._like_escape(tmp) + "/%",)).fetchone()[0]
        if left:
            print(f"  WARN  cleanup left {left} rows for {tmp}")
    except Exception as e:
        print(f"  WARN  cleanup failed: {e}")
    shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ result
print("\n" + "=" * 60)
if FAILURES:
    print(f"FAILED: {len(FAILURES)} check(s):")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print("ALL COUNTING TESTS PASSED")
sys.exit(0)
