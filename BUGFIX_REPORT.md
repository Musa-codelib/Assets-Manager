# Bug Fix Report - Asset Manager

**Date:** 2026-11-22
**Files Modified:** `asset_manager.py`, `index.html`

## Critical Fixes

### ✅ Bug #1: Adding/Changing folder wipes other folders' index
**Severity:** CRITICAL - Would destroy user data when adding a 2nd folder
**Location:** `asset_manager.py:578-593` (run_scan)
**Fix:** Added `root_override` case to restrict database comparison to only the root being scanned
**Test:** Verified with `bugtest3.py` - FolderA survives when adding FolderB

### ✅ Bug #2: LIKE wildcard injection in delete operations  
**Severity:** HIGH - Data loss for folders with `_` or `%` in names
**Location:** `asset_manager.py:896, 964, 995`
**Fix:** Used `_like_escape()` function for all `LIKE` patterns in DELETE statements
**Test:** Verified with `bugtest.py` - "my-assets" survives when deleting "my_assets"

### ✅ Bug #3: Restore during scan can corrupt database
**Severity:** HIGH - Rare but catastrophic corruption
**Location:** `asset_manager.py:165` (restore_backup)
**Fix:** Added `STATE["running"]` guard and `wal_checkpoint(TRUNCATE)` before restore
**Test:** Verified with `fix_tests.py` - restore blocked with proper error message

### ✅ Bug #4: User keyword edits silently destroyed on reindex
**Severity:** MEDIUM - User data loss
**Location:** `asset_manager.py:402` (index_one)
**Fix:** Preserve keywords that aren't in `model_keywords` (heuristic: user edits differ from model output)
**Test:** Verified with `fix_tests.py` - "CUSTOM USER EDIT" preserved through reindex

## High Priority Fixes

### ✅ Bug #5: Unchecking all types shows everything
**Severity:** HIGH - UI behavior opposite of user intent
**Location:** `index.html:623`, `asset_manager.py:1061`
**Fix:** Frontend sends `type=none` when all unchecked; backend treats unknown type as empty result set
**Test:** API returns 0 results for `?type=none`

### ✅ Bug #6: Duplicates finder ignores hidden folders
**Severity:** MEDIUM - Incorrect duplicate counts
**Location:** `asset_manager.py:1073` (/api/duplicates)
**Fix:** Added `root_where(hidden_roots)` filter to exclude hidden folders
**Test:** Verified with `fix_tests.py` - returns 1 row instead of 2

### ✅ Bug #7: "See Index" panel broken for paths with special chars
**Severity:** MEDIUM - UI doesn't work for certain files
**Location:** `index.html:602, 747`
**Fix:** Use `data-path` attribute for lookup instead of reconstructing ID from path
**Test:** Panel opens for paths with `'`, `&`, `<`, `>`, `"`

## Medium Priority Fixes

### ✅ Bug #8: Add Folder button not disabled during scan
**Location:** `index.html:484-490`
**Fix:** Added `$("#btnAdd").disabled` state toggling in `renderStatus()`

### ✅ Bug #9: Reveal toasts success even on failure
**Location:** `index.html:773`
**Fix:** Check `res.ok` before toasting

### ✅ Bug #10: Reanalyze button can stick disabled
**Location:** `index.html:780`
**Fix:** Wrapped in `try/finally` to ensure button re-enabled

### ✅ Bug #11: Remove file doesn't refresh tree
**Location:** `index.html:803`
**Fix:** Added `loadTree()` call after removal

### ✅ Bug #12: Restore backup doesn't refresh tree
**Location:** `index.html:731`
**Fix:** Added `loadTree()` and `setPathFilter(null)` calls

### ✅ Bug #13: Wrong empty-state message when all folders hidden
**Location:** `index.html:564`
**Fix:** Check for all-hidden case vs no-folders case

### ✅ Bug #14: Refresh error ignored
**Location:** `index.html:936`
**Fix:** Added `else` branch to show error toast

## Low Priority Fixes

### ✅ Bug #15: Unescaped backup paths in modal
**Location:** `index.html:697`
**Fix:** Use `esc()` for all user-generated content in backup modal

## Not Fixed (Deferred)

### Bug: Request ordering in `runSearch()`
**Reason:** Would require significant refactoring (abort controller, request tokens)
**Mitigation:** Users rarely type fast enough to trigger the race; timing window is ~180ms

### Bug: Single-char queries return whole library
**Reason:** FTS design choice (2-char minimum for tokens)
**Mitigation:** Documented behavior; could add frontend validation if needed

## Verification

All fixes tested with:
- Automated tests in `/tmp/opencode/fix_tests.py`
- Manual API testing via curl
- Live UI testing via browser automation

## Recommended Next Steps

1. **Add integration tests** for the root_override scan paths
2. **Consider adding user_keywords column** for cleaner separation of user/model keywords
3. **Add request cancellation** for search to prevent race conditions
