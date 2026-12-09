# Recora manifest contract v1

Step 4.1 generates factual lecture and part-scoped `manifest.json` / `manifest.md`.
There is no lecture-content inference, AI output, transcription instruction, image
binary, media copy, package assembly, or ZIP generation. Markdown is rendered from
the same object serialized to JSON. Step 4.2 adds optional package-relative fields
described below without altering the Step 4.1 manifest outputs. The small synthetic
fixture is available in [JSON](examples/manifest.json) and [Markdown](examples/manifest.md).
The Wave Basics demo generates another example through the same exporter.

## Versioning and representation

`schema_version` is integer `1`, independently versioned from session, segmentation,
and audio-export schemas. An incompatible field/type/meaning change, especially a
timestamp or ownership change, requires a new integer version. Additive optional
fields may remain v1. Readers must reject unsupported versions and tolerate unknown
fields. No schema framework or new dependency is required; the explicit builder
and contract tests define this versioned JSON model.

All fields documented below are emitted. Unknown values are JSON `null`, never a
guessed date, timezone, or zero. Seconds are finite JSON numbers, not formatted
strings; no NaN/Infinity is serialized. `*_time` visual strings use signed
`HH:MM:SS[.fraction]` with up to six decimal places, as in session metadata.
Numeric seconds retain the source values and remain authoritative. Markdown uses
the same display formatter and escapes uploaded text to keep it literal.

Serialization uses UTF-8, sorted object keys, two-space indentation and LF with a
final newline. Parts are ordered by index. Visuals retain Step 3.5's chronological
order (upload order breaks ties); unassigned visuals retain their established order.
Warnings are deduplicated in source order. No generation timestamp, random run ID,
or machine-specific absolute path is added to the manifests. Identical facts and
renderer version produce identical bytes.

## Lecture fields (also present in part-scoped manifests)

| Field | Type / meaning / session source |
| --- | --- |
| `schema_version` | integer `1` |
| `scope` | `{kind: "lecture" or "part", part_index: integer or null}`; lecture uses null |
| `lecture_id` | string; existing session identifier |
| `course_name`, `lecture_date` | strings; accepted user values, date `YYYY-MM-DD` |
| `audio_start_time` | object containing existing effective state fields, described below |
| `visual_clock_offset_seconds` | signed integer; current stored correction |
| `clock_offset_source` | string; `default_zero` or `manual` |
| `master_duration_seconds` | positive number; original successful ffprobe duration, never sum of overlapping parts |
| `original_audio_filename` | string; accepted original audio's stored safe filename |
| `processed_audio_filename` | string; accepted `audio_processing.output_filename`, lecture-relative path, equal to export source filename |
| `processed_audio_source` | string; `original` when normalization was unnecessary, otherwise `derived` |
| `part_count` | integer; total lecture part count, even in part scope |
| `visual_count` | integer; unique uploaded visual count, including unassigned; overlap inclusions do not increase it |
| `segmentation_summary` | object; copied plan fields listed below |
| `source_revisions` | object; processing/plan/export run IDs and audio-start/clock-offset revisions |
| `timestamp_semantics` | short factual string explaining global, local, and overlap |
| `warnings`, `errors` | arrays of diagnostic strings; session/media warnings/errors and visual warnings with source/visual prefixes |
| `parts` | array of part objects; all parts for lecture scope, one selected part for part scope |
| `unassigned_visuals` | array of visual objects with no primary part; lecture-wide in both scopes, explicitly excluded from part inclusions |

`audio_start_time` copies `local_datetime`, `aware_datetime`, `timezone_offset`,
`timezone_known`, `source`, `status`, `confidence`, and `date_source`. Datetimes are
ISO strings or null; the aware value includes the explicitly known UTC offset.
Timezone known is boolean. Source/status/confidence/date source are existing state
strings or null. Status may be `unknown`, `metadata_candidate`, `user_confirmed`,
or the reserved `estimated` state. Candidates are not promoted. Alignment still
requires user confirmation under Step 3.4. History/candidate lists are not exported.

`segmentation_summary` copies `timeline`, `target_segment_seconds`,
`search_window_seconds` (`minimum`, `maximum`), `selection_policy`, `boundaries`,
and `silence_removed` from the approved plan. Boundary objects retain index,
global timestamp, reason, quiet interval or null, ideal target and distance from
target. Silence is never removed.

`source_revisions` contains `processing_run_id`, `plan_run_id`, `export_run_id`,
`audio_start_time_revision`, and `visual_clock_offset_revision`. These identify
the facts used to build the snapshot; they do not introduce a new master timeline.

## Part fields

| Field | Type / meaning |
| --- | --- |
| `part_index` | integer; existing one-based export index |
| `audio_filename` | string; existing `part_NN.m4a` or `part_NN.mp3` basename |
| `global_start_seconds`, `global_end_seconds` | numbers; copied exported master coverage interval including overlap |
| `nominal_start_seconds`, `nominal_end_seconds` | numbers; copied ownership interval before end extension |
| `duration_seconds` | positive number; measured/probed exported file duration |
| `timeline_duration_seconds` | number; global end minus global start; encoder tolerance may make measured duration slightly different |
| `overlap_before_seconds`, `overlap_after_seconds` | numbers; copied existing shared coverage, not extra trimming |
| `included_visuals` | ordered array of visual inclusions in this part |

## Visual fields

| Field | Type / meaning |
| --- | --- |
| `visual_id` | string; existing `image_id`, e.g. `img_001`; IDs are never renumbered |
| `original_filename` | string; original uploaded display name, falling back to existing filename |
| `stored_filename` | string; original's safe/collision-resolved stored leaf name |
| `raw_capture_time` | ISO string or null; normalized capture timestamp before clock correction (not a file modification time) |
| `adjusted_capture_time` | ISO string or null; established correction result: raw + clock offset |
| `global_seconds`, `global_time` | number / display string or null; copied Step 3.4 values, including diagnostic negative/out-of-range times |
| `primary_part_index` | integer or null; established nominal owner |
| `local_seconds`, `local_time` | number / display string or null; copied Step 3.5 inclusion values for this part |
| `is_primary` | boolean for a part inclusion; null for an unassigned visual |
| `inclusion` | `primary`, `overlap-context`, or null for unassigned |
| `metadata_status` | existing metadata status string or null |
| `alignment_status`, `mapping_status` | existing Step 3.4 / 3.5 status strings |
| `time_basis` | `absolute_instant`, `local_wall_clock`, or null |
| `warnings` | ordered deduplicated strings from image metadata, clock correction, alignment, and mapping notes |

Malformed/missing metadata remains diagnostic and never blocks other valid
visuals. Unassigned visuals have null local time, primary owner and inclusion;
their global time may still be available. Part manifests retain these rows in the
explicit lecture-wide unassigned section so a missing photo is not silently lost.

## Timestamp semantics

- **Global = immutable master audio timeline**, with zero at original recording
  start. Container PTS, normalization and segmentation do not redefine zero.
- **Local = timestamp relative to this exported part**; the established mapping
  uses global seconds minus that part's global start.
- **Overlap may cause a visual to appear in more than one package**. Each covering
  part gets its own local time; exactly one nominal part remains primary. Other
  inclusions are `overlap-context`.
- Existing internal ends are exclusive; the master endpoint follows Step 3.5's
  inclusive final-end rule. Negative/after-end diagnostic times are never clamped.
- Current exports extend nominal ends only. `overlap_before_seconds` records
  shared coverage with the preceding export, not a backward shift of this start.

## Generation and publication

Call `POST /api/lectures/{lecture_id}/generate-manifests` after accepted processing,
planning and verified audio export. The action reuses current session alignment
views under the existing processing and metadata locks. Missing, failed, running,
interrupted, stale or invalid exports return 409. A missing lecture returns 404;
storage failure returns 503. No HTTP download UI is added in Step 4.1.

The response gives `schema_version`, `lecture_id`, `snapshot_id`, a lecture-relative
`directory`, and a list of lecture-relative `files`. The SHA-256 snapshot ID covers
the ordered filenames and exact JSON/Markdown bytes. Output is:

```text
generated/manifests/<snapshot_id>/
  manifest.json
  manifest.md
  part_01/
    manifest.json
    manifest.md
  part_02/...
```

These subdirectories contain manifests only, not packages. Outputs are staged in
an exclusively created `pending_<id>` directory and renamed after all writes.
Failed attempts remain unpublished. Existing identical snapshots are reused
without writes; mismatched snapshots are refused. Changed facts produce a new
snapshot and preserve earlier ones. The session and every original/processed/audio
export file remain untouched. Generation trusts established verified session
metadata; it does not decode or newly verify media bytes, and does not claim that
packages have been assembled or every referenced media file has been copied.

## Step 4.2 package manifest additions

Package assembly uses the same v1 part-scoped contract. All Step 4.1 fields,
including source filenames, IDs, global/local times and ownership, are retained.
The following optional fields are added only to manifests inside packages:

| Field | Meaning |
| --- | --- |
| Top-level `package_layout_version` | integer `1`; identifies the byte-copy package layout |
| Part `package_audio_filename` | package-relative leaf `audio.m4a` or `audio.mp3`; copied from this exported part only |
| Part `package_audio_sha256` | accepted export's SHA-256, verified against source and packaged audio |
| Included visual `package_filename` | package-relative `visuals/VNNN_<global-time>_<safe-stored-name>.<ext>` |
| Included visual `package_sha256` | accepted upload's SHA-256, verified against original and packaged visual |

The Markdown renderer shows `Package audio` and `Package file` when these optional
fields exist. Existing `audio_filename` and `stored_filename` are provenance,
while `package_*filename` fields are the actual package file references. Every
package reference is verified to exist, be non-empty and match its recorded hash.
The exact directory/file set is checked, including rejection of unrelated visuals.

Visual numbering is one-based and lecture-wide in chronological mapping order,
with stable ties; the same overlap visual has the same package filename in every
covering part. `visual_id` is unchanged. Names use the established global display
time (`00:12:34` becomes `00h12m34s`; fractional seconds are retained), and the safe
stored original name. The upload's original display name remains `original_filename`.
The existing filename sanitizer normalizes the extension to lowercase; media
bytes and format are unchanged. The number prefix prevents name collisions.
For an unusually long stored name, the package copy uses a short deterministic
`visual_<hash>` alias after the time prefix to keep generated Windows paths
usable. The full `stored_filename` and `original_filename` remain in the manifest,
and `package_filename` always gives the exact copy/ZIP member name.

Unassigned visuals remain lecture-wide diagnostics with no `package_filename`;
they are explicitly not package references and their media is not copied.
Part/global/local and overlap semantics remain identical to Step 3.5/4.1.
