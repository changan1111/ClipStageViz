# Changes

## Merge

- Search preview: new streaming (backend/preview_stream.py) that frees its slot on stop, error or stall.
- Two database indexes for faster Archive paging. Empty files are skipped.
- New Editors start with Search only.
- Red warnings on folder rename and delete.
- Licensing unchanged.

## Approvals and job queue

- Editors' trash requests (file or folder) wait for an Admin to approve. Permanent delete is Admin only.
- Copy and move run as server jobs with progress, failed list and retry. The page can be closed.
- backend/backup_db.py: the nightly backup now includes archive_meta.db and archive.db.
- Editors cannot move, rename or trash inside protected folders (CLIPSTAGE_PROTECTED_FOLDERS).
- Pages opened without a sign-in go to the login screen, then back to the page.
- Archive: menu buttons above the media viewer; file actions grouped.
- Only two roles: Admin and Editor. CLIPSTAGE_ARCHIVE_HODS is no longer used.
- Copy the files over your ClipStage folder (back it up first), restart the API, press Ctrl+F5.

## Safety fix

- backend/archive_files.py: move, rename and trash (files and folders) are refused while someone is editing the clip in Search.
- backend/archive_files.py: rename, move, copy and restore no longer replace a file created at the same moment by someone else.
- tests/test_archive.py: tests for both.

Copy the folders over your ClipStage folder (back it up first), restart the API, press Ctrl+F5.

- backend/archive_preview.py: Blaze errors named, re-login, each story read once, calls logged to blaze.log.
- backend/archive_ops.py: three-stage Blaze endpoints, matched files only, progress logging, file manager hooked in.
- backend/archive_files.py (new): list all files, move, rename, thumbnails, preview.
- frontend/archive.html: manual file manager. The Blaze approval screen is no longer on this page.
- frontend/index.html: Search in the same layout (top tabs, Sources, Selected Media, staging tray).
- frontend/dashboard.html, manage.html, system.html: same top tabs; content unchanged.
