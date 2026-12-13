# Release notes: reeldex 0.2.1

This release fixes bugs in 0.2.0. It adds no features. You do not have to reinstall the app on
your phone.

## Fixes

- Transcription works again when the ASR service is behind an internal CA. The ASR clients now
  trust the same CA file as the LLM client (`REELDEX_LLM_CA_FILE`). Before, every transcription
  and every voice clip failed with a certificate error.
- Reddit share links (`reddit.com/r/<sub>/s/<id>`) are accepted again. The web image had no
  public trust store, so the server could not open the link and rejected it. Both images now
  install the CA bundle, and the image build stops if the bundle is missing.
- The send queue on the phone no longer stalls. A send that hangs ends after 20 seconds and the
  link stays in the queue. "Retry now" always sends, also when another tab holds the queue.
- "Retry now" also sends links that the server rejected before. When you share a link again and
  the server saves it, the old queue items for that link go away.
- The "waiting to send" chip no longer covers the send button in Ask.
- In Ask on a phone, the focus ring of the first and the last filter is no longer cut off.

## Operator notes

- Rebuild and deploy both images (web and worker). No database migration.
- If a video still shows the ASR certificate error after the update, retry it in the app.
