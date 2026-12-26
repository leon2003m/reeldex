# Release notes: reeldex 0.2.3

This release fixes findings of a security review of 0.2.2. It adds no features. You do not have
to reinstall the app on your phone.

## Fixes

- A photo upload can no longer stop the web app. Before, one small file with a very large picture
  used all memory of the web container. Pictures are now checked by size before they are decoded,
  JPEG photos are decoded at a reduced size, and only one picture is decoded at a time. Photos from
  phones with 50 or more megapixels are accepted. Very large PNG, GIF and WebP pictures get the
  "too many pixels" message.
- pypdf 7.4.2 (CVE-2026-150312). The old version could use much memory on a crafted PDF menu.
- Each service now uses its own database role. No service uses the database superuser:
  - `reeldex_app` (worker, bots, migrations) owns the tables.
  - `reeldex_web` (web app) reads and writes rows. It cannot change the schema.
  - `reeldex_export` (AI link export) can only read the tables of the export.
- The web app no longer runs migrations. It waits until the worker has made the schema current.
- Updatecli now tracks every exact Python pin.
- The image build stops when the vulnerability database of the scanner is older than 48 hours.

## Operator notes

- Read the section about database roles in `deploy/prod/README.md` before the deploy.
- Make a database dump first.
- Create the three secret files `pg_app_password`, `pg_web_password` and `pg_export_password`.
  The prod `compose.yaml` mounts them as secrets, so the stack does not start without them. Only
  a stack without these mounts keeps the old single superuser; the postgres image then logs one line.
- Deploy the postgres image first and check its log for "are set up". Then start the other
  services with their new database settings.
- The database password can now come from a file: `REELDEX_DATABASE_PASSWORD_FILE`.
