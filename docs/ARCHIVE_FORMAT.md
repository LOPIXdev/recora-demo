# Recora ZIP export v1 (Step 4.3)

`POST /api/lectures/{lecture_id}/export-archives` creates one ZIP for every current
ChatGPT part package plus `full_archive.zip`. This local action shares the existing
processing and metadata locks. It verifies/reuses current packages through the
Step 4.2 assembler, creating the current package snapshot if it does not yet exist.
No cloud transfer, browser upload, archive download route, or mobile results UI is
added. Archives remain in local storage.

## Output and rebuild behavior

```text
data/lectures/<lecture_id>/generated/archives/<run_id>/
  part_01.zip
  part_02.zip
  full_archive.zip
```

Each explicit call is a rebuild into a new exclusively owned run. Earlier runs
are never overwritten or deleted, including damaged earlier archives. ZIP names
are deterministic, with one-based part numbers padded to at least two digits.
The random run identifier is only an output-directory identifier; it is not
written into ZIP contents. Identical current source facts and media produce
byte-identical ZIPs in different run directories.

All ZIPs are written and verified in `generated/archives/pending_<run_id>/`.
The complete directory is renamed only after every ZIP passes verification and
all source-file hashes are checked again. A failed attempt remains unpublished
in its pending directory; there is no success response for a partial set, and no
source, package, manifest snapshot or earlier archive is deleted. A later call can
rebuild into a fresh run. This step adds no automatic cleanup or recovery worker.

The response contains `lecture_id`, `run_id`, a lecture-relative `directory`,
and ordered `archives` records, each with `filename`, lecture-relative `path`,
`size_bytes`, SHA-256 `sha256`, and `member_count`. The count includes explicit
empty-directory entries. Filesystem/archive errors remain unpublished; storage
errors return 503. Existing invalid/stale source/package metadata is refused
through the established validation errors. Busy returns 409; missing lecture 404.

## Exact part ZIP contents

Each part ZIP contains the contents of that part's verified package directly at
ZIP root, without an extra `part_NN/` wrapper:

```text
audio.m4a                   audio.mp3 when the exported part uses MP3
manifest.json               package-aware part-scoped v1 manifest
manifest.md                 same part facts in Markdown
visuals/                    included even when empty
visuals/VNNN_<time>_<name>   only that part's assigned original-byte copies
```

The package source files and ZIP members are byte-identical. Overlap visuals keep
their established primary/overlap-context labels, global times and distinct local
times. Unassigned visuals remain diagnostics, without media-file references or
copies. No original/master audio, lecture-wide files or other parts are added.

## Exact full archive allowlist

Only current session facts and accepted current media are included:

| ZIP path | Source / meaning |
| --- | --- |
| `original/audio/<stored-original-name>` | accepted immutable original audio; upload hash and size checked |
| `original/images/<stored-original-name>` | every accepted immutable original image, including unaligned images; upload hashes and sizes checked |
| `processed/<processing_run_id>/normalized.m4a` | current accepted processed master when normalization created a derived file; processing hash and size checked |
| `generated/<export_run_id>/audio_parts/part_NN.<ext>` | current verified exported parts; export hashes and sizes checked |
| `manifest.json`, `manifest.md` | lecture-scoped v1 manifest generated from current established session facts |
| `part_manifests/part_NN/manifest.json`, `manifest.md` | Step 4.1 part-scoped manifests, with established per-part local times |
| `chatgpt_packages/part_NN/…` | exact package-equivalent contents, including explicit `visuals/` entries |
| `session.json` | canonical current session JSON view, including recalculated legacy/alignment views; source session file is not edited |
| `metadata/visual_alignment.json` | current start state, image metadata, offset/revision, corrections, global timeline and visual-to-part mapping |
| `metadata/audio_processing.json` | current processing result, including the accepted source selection |
| `metadata/audio_segmentation.json` | current segmentation result and approved nominal plan |
| `metadata/audio_exports.json` | current export result, intervals, overlap and verification |
| `README.txt` | deterministic factual layout description and global/local timestamp semantics |

When normalization was skipped, `audio_processing.output_source` is `original`:
the original audio is also the processed working master. It is stored once under
`original/audio/`, and the README explicitly explains this. No derived master is
invented. Source media formats and bytes are never changed.

The archive contains the current run only, not all historical runs. Paths inside
the archive retain original/processed/generated source locations where listed;
package-equivalent contents live under the convenience `chatgpt_packages/` prefix.
Part manifests and the canonical session/alignment JSON are serialized using the
same deterministic JSON conventions as Step 4.1. Raw stored session formatting is
not an archive contract; the logical current metadata is retained.

## Safety and determinism

- The member list is built from explicit accepted upload records, verified current
  exports, known metadata projections, and exact package contents. The exporter
  never recursively includes the lecture root, repository root or data root.
- Virtual environments, source code, temporary/pending files, caches, `.env`,
  unrelated lectures, tool stderr logs, local settings and earlier archives are
  excluded, even when such files are present beside the selected media.
- Member paths use `/` separators, relative names only, and safe path components.
  Absolute/drive/UNC paths, `.`/`..` components, backslashes, colons and control
  characters are rejected. Case-insensitive duplicate member names are rejected.
  Filesystem source/output resolution also uses the existing link/junction and
  containment checks; no symlinks are archived as filesystem objects.
- Member order is lexicographic. ZIP timestamps are fixed at `1980-01-01 00:00:00`;
  permissions are fixed to regular files 0644 / directories 0755 with Unix
  metadata. File modification times, host permissions and build times are not used.
- `ZIP_STORED` avoids compression-library variability and unnecessary recompression
  of audio/images. The tradeoff is larger archives for text and uncompressed media.
  ZIP64 is enabled for large lectures. Media is streamed; entire audio/image files
  are not loaded into memory.
- Every written ZIP is reopened. Exact sorted membership, sizes, fixed timestamp,
  storage method, CRC validity and SHA-256 member hashes are checked. Sources are
  read-only and rechecked before publication. A detected change refuses publication.

Global means the immutable master audio timeline. Local means time relative to
the selected exported part. Overlap can repeat a visual in multiple packages,
while nominal ownership remains single-primary. Archiving changes none of these
facts and introduces no AI-derived lecture content.
