# Changelog

## 0.1.0 — 2026-12-30

- Initial public release.
- Add `youzan_course_list` and `youzan_course_download` DSH Host tools.
- Add a dependency-free DSH Host entry (`index.js`) and standalone Python CLI.
- Read the logged-in WeChat 4 for Windows browser session (DPAPI + AES-GCM,
  locked-file handle duplication) to confirm purchased access.
- Enumerate a Youzan knowledge-shop column, enrich items with durations,
  sizes and document attachments.
- Download unencrypted VOD HLS streams concurrently (resumable TS segments),
  remux losslessly to fast-start MP4 and verify the result with ffmpeg.
- Download PDF and other document handouts.
- Add offline unit tests, GitHub Actions workflow, locales, icon and MIT license.
