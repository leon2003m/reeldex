"""reeldex CLI: migrate | ingest | worker | status | show | geocode | autophoto | retry | ..."""

import argparse
import json
import logging
import sys
import uuid

from . import accounts, db, queue
from .config import get_settings
from .logging_setup import setup_logging
from .pipeline import ingest
from .stages import STAGE_ORDER
from .urls import ResolveError


def cmd_migrate(args) -> int:
    applied = db.migrate(get_settings())
    print("applied: " + ", ".join(applied) if applied else "up to date")
    return 0


def cmd_ingest(args) -> int:
    s = get_settings()
    conn = db.connect(s)
    try:
        res = ingest(conn, s, args.target, args.user)
    except ResolveError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    print(f"{res.source_id} {res.source_key} {'created' if res.created else 'exists'}")
    return 0


def cmd_worker(args) -> int:
    from .worker import run_worker

    s = get_settings()
    n = run_worker(s, once=args.once)
    if args.once:
        print(f"processed {n} job(s)")
    return 0


def cmd_status(args) -> int:
    s = get_settings()
    sid = uuid.UUID(args.id)
    with db.transaction(s) as conn:
        src = conn.execute("SELECT * FROM sources WHERE id = %s", (sid,)).fetchone()
        if not src:
            print("not found", file=sys.stderr)
            return 1
        jobs = {
            j["stage"]: j for j in conn.execute("SELECT * FROM jobs WHERE source_id = %s", (sid,))
        }
        assets = conn.execute(
            "SELECT kind, count(*) AS n FROM media_assets WHERE source_id = %s GROUP BY kind",
            (sid,),
        ).fetchall()
    print(f"source   {src['id']}  {src['source_key']}  [{src['status']}]")
    print(f"url      {src['url']}")
    for k in ("title", "author", "duration_s"):
        print(f"{k:<8} {src[k]}")
    if src["error"]:
        print(f"error    {src['error']}")
    print("stages:")
    for st in STAGE_ORDER:
        j = jobs.get(st)
        if j is None:
            continue
        extra = f"  attempts={j['attempts']}/{j['max_attempts']}"
        if j["state"] == "queued" and j["attempts"]:
            extra += f"  retry_at={j['run_after']:%H:%M:%S}"
        if j["last_error"]:
            extra += f"\n             last_error: {j['last_error'][:300]}"
        print(f"  {st:<8} {j['state']}{extra}")
    print("assets   " + (", ".join(f"{a['kind']}={a['n']}" for a in assets) or "none"))
    return 0


def cmd_show(args) -> int:
    """Read-only: print everything known about sources as Markdown (for an AI assistant)."""
    from . import export

    s = get_settings()
    conn = db.connect(s)
    conn.read_only = True
    try:
        found: list[dict] = []
        for tok in args.refs:
            src = export.find_source(conn, tok)
            if src is None:
                print(f"error: unknown source ref: {tok}", file=sys.stderr)
            elif src["id"] not in {f["id"] for f in found}:
                found.append(src)
        if args.last:
            for src in export.last_sources(conn, args.user or s.default_user, args.last):
                if src["id"] not in {f["id"] for f in found}:
                    found.append(src)
        if not found:
            if not args.refs and not args.last:
                print("error: give at least one REF or --last N", file=sys.stderr)
            return 1
        print(export.render_export(conn, found, args.max_transcript_chars))
    finally:
        conn.rollback()
        conn.close()
    return 0


def cmd_ai_export(args) -> int:
    """Read-only HTTP listener behind the nginx edge of the AI link (no link checks here)."""
    from . import aiexport

    s = get_settings()
    aiexport.serve(args.host, args.port or s.ai_export_port, s)
    return 0


def cmd_ai_link_secret(args) -> int:
    from . import ailink

    path = get_settings().ai_link_secret_path
    if path.exists() and not args.force:
        print(f"error: {path} exists; --force replaces it (all links issued so far stop working)",
              file=sys.stderr)
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    ailink.new_secret_file(path)
    print(path)
    return 0


def cmd_ai_link(args) -> int:
    from . import ailink, export

    s = get_settings()
    base = s.ai_link_base()
    if not base:
        print("error: set REELDEX_AI_LINK_BASE_URL (or REELDEX_PUBLIC_BASE_URL)", file=sys.stderr)
        return 2
    try:
        secret = ailink.read_secret(s.ai_link_secret_path)
    except (OSError, ValueError) as e:
        print(f"error: {e}; run `reeldex ai-link-secret` first", file=sys.stderr)
        return 2
    conn = db.connect(s)
    conn.read_only = True
    try:
        user = accounts.find_by_name(conn, args.user)
        if user is None or user["disabled_at"] is not None:
            print(f"error: no such active user {args.user!r}", file=sys.stderr)
            return 1
        refs: list[str] = []
        for tok in args.refs:
            ref = export.normalize_ref(tok)
            src = export.find_source(conn, ref, user["id"]) if ref else None
            if src is None:
                print(f"error: unknown source ref for {args.user}: {tok}", file=sys.stderr)
                return 1
            if src["ref"] not in refs:
                refs.append(src["ref"])
    finally:
        conn.rollback()
        conn.close()
    try:
        print(base + ailink.signed_path(user["id"], refs, secret, s.ai_link_ttl_s))
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 0


def cmd_ask_eval(args) -> int:
    from .ask_eval import main as run

    return run(args)


def cmd_extract_eval(args) -> int:
    from .extract_eval import main as run

    return run(args)


def cmd_geocode(args) -> int:
    """Backfill coordinates for place entries (all of them, or those seen in the given sources)."""
    from . import export
    from .geocode import geocode_entries

    s = get_settings()
    if s.geocoder != "photon":
        print("error: geocoding is off; set REELDEX_GEOCODER=photon", file=sys.stderr)
        return 2
    if bool(args.all) == bool(args.refs):
        print("error: give --all or one or more REFs", file=sys.stderr)
        return 2
    with db.transaction(s) as conn:
        if args.all:
            q = "SELECT id FROM entries WHERE type = 'place' ORDER BY created_at, id"
            ids = [r["id"] for r in conn.execute(q)]
        else:
            ids = []
            for tok in args.refs:
                src = export.find_source(conn, tok)
                if src is None:
                    print(f"error: unknown source ref: {tok}", file=sys.stderr)
                    return 1
                for r in conn.execute(
                    "SELECT DISTINCT e.id FROM entries e JOIN evidence v ON v.entry_id = e.id "
                    "WHERE e.type = 'place' AND v.source_id = %s",
                    (src["id"],),
                ):
                    if r["id"] not in ids:
                        ids.append(r["id"])
        res = geocode_entries(conn, s, ids, force=args.force)
    print(f"places: {len(ids)}; " + ", ".join(f"{k} {v}" for k, v in res.items()))
    return 0


def cmd_autophoto(args) -> int:
    """Backfill automatic pictures for place and tool entries that have none (Wikidata / Commons /
    the website a video named). Polite, fail-soft; `--dry-run` only lists what would be stored."""
    from . import autophoto, export

    s = get_settings()
    if bool(args.all) == bool(args.refs):
        print("error: give --all or one or more REFs", file=sys.stderr)
        return 2
    with db.transaction(s) as conn:
        ids = None
        if args.refs:
            ids = []
            for tok in args.refs:
                src = export.find_source(conn, tok)
                if src is None:
                    print(f"error: unknown source ref: {tok}", file=sys.stderr)
                    return 1
                ids += [r["id"] for r in conn.execute(
                    "SELECT DISTINCT e.id FROM entries e JOIN evidence v ON v.entry_id = e.id "
                    "WHERE e.type IN ('place', 'tool') AND v.source_id = %s",
                    (src["id"],))]  # fmt: skip

        def report(row, found):
            p = row["payload"] or {}
            what = f"{found.source} {found.page_url or ''}" if found else "no match"
            print(f"{row['id']}  {p.get('name') or p.get('title')}: {what}")

        if args.dry_run:
            rows = autophoto.candidates(conn, s, ids, retry=args.retry)
            for r in rows[: args.limit]:
                print(f"{r['id']}  {(r['payload'] or {}).get('name')}: would look up")
            print(f"places due: {len(rows)}")
            return 0
        res = autophoto.run(conn, s, ids, retry=args.retry, limit=args.limit, report=report)
    print(", ".join(f"{k} {v}" for k, v in res.items()))
    return 0


def cmd_retry(args) -> int:
    s = get_settings()
    with db.transaction(s) as conn:
        n = queue.retry_failed(conn, uuid.UUID(args.id))
    print(f"requeued {n} job(s)")
    return 0


def cmd_vault_prune(args) -> int:
    """Delete vault notes of entries that no longer exist (never ones with owner notes)."""
    from .stages.render import Vault, prune_orphans

    s = get_settings()
    with db.transaction(s) as conn:
        removed = prune_orphans(conn, Vault(s.vault_dir))
    for rel in removed:
        print(f"removed {rel}.md")
    print(f"{len(removed)} orphaned note(s) removed")
    return 0


def cmd_reprocess(args) -> int:
    """Re-run sources from a stage onward (new features only apply to newly processed sources)."""
    from . import export
    from .pipeline import ReprocessError, reprocess

    if args.stage not in STAGE_ORDER:
        print(f"error: unknown stage {args.stage!r}; valid: {', '.join(STAGE_ORDER)}",
              file=sys.stderr)  # fmt: skip
        return 2
    if bool(args.refs) == bool(args.all):
        print("error: give REF(s) or --all", file=sys.stderr)
        return 2
    s = get_settings()
    rc = 0
    conn = db.connect(s)
    try:
        if args.all:
            srcs = conn.execute(
                "SELECT * FROM sources WHERE status = 'done' ORDER BY created_at, id"
            ).fetchall()
        else:
            srcs = []
            for tok in args.refs:
                src = export.find_source(conn, tok)
                if src is None:
                    print(f"error: unknown source ref: {tok}", file=sys.stderr)
                    rc = 1
                elif src["id"] not in {f["id"] for f in srcs}:
                    srcs.append(src)
        for src in srcs:
            try:
                first = reprocess(conn, s, src, args.stage)
                conn.commit()
            except ReprocessError as e:
                conn.rollback()
                print(f"error: {e}", file=sys.stderr)
                rc = 1
                continue
            rest = STAGE_ORDER[STAGE_ORDER.index(first) + 1 :]
            print(f"{src['ref']} queued from {first} (then: {' > '.join(rest)})")
    finally:
        conn.close()
    return rc


def cmd_memory_sync(args) -> int:
    """Backfill: push pointer documents of done sources to the memory sink."""
    from . import export
    from .stages import memory

    s = get_settings()
    if s.memory_sink != memory.SINK:
        print(f"error: REELDEX_MEMORY_SINK is {s.memory_sink!r}; set it to 'supermemory'",
              file=sys.stderr)  # fmt: skip
        return 2
    if bool(args.refs) == bool(args.all):
        print("error: give REF(s) or --all", file=sys.stderr)
        return 2
    conn = db.connect(s)
    rc = 0
    try:
        if args.all:
            srcs = conn.execute(
                "SELECT * FROM sources WHERE status = 'done' ORDER BY created_at, id"
            ).fetchall()
        else:
            srcs = []
            for tok in args.refs:
                src = export.find_source(conn, tok)
                if src is None:
                    print(f"error: unknown source ref: {tok}", file=sys.stderr)
                    rc = 1
                else:
                    srcs.append(src)
        for src in srcs:
            if args.dry_run:
                content, meta = memory.build_document(conn, src, s.output_language)
                print(f"--- {src['ref']} ({len(content)} chars) {json.dumps(meta)}\n{content}\n")
                continue
            res = memory.sync_source(s, conn, src)
            conn.commit()
            print(f"{src['ref']} {res}")
            rc = rc or (1 if res == "failed" else 0)
    finally:
        conn.close()
    return rc


def seed_from_env(settings, channel: str, pairs: dict) -> int:
    """The env allowlist is only a seed: entries not linked yet are linked, nothing is changed."""
    if not pairs:
        return 0
    conn = db.connect(settings)
    try:
        return accounts.seed_identities(conn, channel, pairs)
    finally:
        conn.close()


def cmd_bot(args) -> int:
    import asyncio
    from pathlib import Path

    from .bot import client as mclient

    s = get_settings()
    if args.bot_cmd == "register":
        token = Path(args.token_file).read_text().strip()
        path = Path(args.secrets_file) if args.secrets_file else s.matrix_credentials_path
        if path.exists():
            print(f"error: {path} already exists; refusing to overwrite", file=sys.stderr)
            return 1
        try:
            creds = asyncio.run(mclient.register_account(s.matrix_homeserver, args.username, token))
        except mclient.CredentialsError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        mclient.write_credentials(path, creds)
        print(f"registered {creds['user_id']}; credentials written to {path} (mode 600)")
        return 0

    from .bot.core import Bot

    try:
        seeded = seed_from_env(s, accounts.MATRIX, s.matrix_allowlist)
    except ValueError as e:
        print(f"error: REELDEX_MATRIX_ALLOWED_USERS: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001  (the bot must still start when Postgres is late)
        print(f"warning: could not seed Matrix identities from the environment: {e}",
              file=sys.stderr)  # fmt: skip
        seeded = 0
    if seeded:
        print(f"linked {seeded} Matrix identit(y/ies) from REELDEX_MATRIX_ALLOWED_USERS")

    async def main_async() -> None:
        client = await mclient.make_client(s)
        await Bot(client, s).run()

    try:
        asyncio.run(main_async())
    except (KeyboardInterrupt, mclient.CredentialsError) as e:
        if isinstance(e, mclient.CredentialsError):
            print(f"error: {e}", file=sys.stderr)
            return 1
    return 0


def cmd_telegram(args) -> int:
    import asyncio
    import logging

    from .telegram.api import TelegramApi
    from .telegram.core import TelegramBot

    s = get_settings()
    try:
        allow = s.telegram_allowlist
    except ValueError as e:
        print(f"error: REELDEX_TELEGRAM_ALLOWED_USERS: {e}", file=sys.stderr)
        return 2
    token = s.telegram_token()
    if not token:
        path = s.telegram_bot_token_file or (s.secrets_dir / "telegram_bot_token")
        print(f"error: no Telegram bot token in {path} (REELDEX_TELEGRAM_BOT_TOKEN_FILE); "
              "refusing to start", file=sys.stderr)  # fmt: skip
        return 2
    try:
        seeded = seed_from_env(s, accounts.TELEGRAM, allow)
    except Exception as e:  # noqa: BLE001  (the bot must still start when Postgres is late)
        print(f"warning: could not seed Telegram identities from the environment: {e}",
              file=sys.stderr)  # fmt: skip
        seeded = 0
    if seeded:
        print(f"linked {seeded} Telegram identit(y/ies) from REELDEX_TELEGRAM_ALLOWED_USERS")
    # httpx logs one INFO line per request (every long poll); the token is not in it (the API
    # client adds it below httpx), this only keeps the log quiet
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        asyncio.run(TelegramBot(TelegramApi(token, s.telegram_api_url), s).run())
    except KeyboardInterrupt:
        pass
    return 0


def _with_users(fn):
    """Run fn(conn) on its own connection, committing on success; returns its exit code."""
    s = get_settings()
    conn = db.connect(s)
    try:
        rc = fn(conn)
        conn.commit()
        return rc
    except accounts.AccountError as e:
        conn.rollback()
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        conn.close()


def cmd_user(args) -> int:
    return args.user_fn(args)


def user_list(args) -> int:
    def run(conn) -> int:
        rows = accounts.list_users(conn)
        if not rows:
            print("no users")
        for r in rows:
            ids = ", ".join(f"{c}:{i}" for c, i in r["identities"]) or "-"
            state = "DISABLED" if r["disabled_at"] else "active"
            print(f"{r['name']}\t{r['display_name'] or '-'}\t{ids}\t{state}\t"
                  f"{r['sources']} source(s)")
        return 0

    return _with_users(run)


def _set_disabled(args, disabled: bool) -> int:
    def run(conn) -> int:
        if not accounts.set_disabled(conn, args.name, disabled):
            print(f"error: no such user {args.name!r}", file=sys.stderr)
            return 1
        print(f"{args.name} {'disabled' if disabled else 'enabled'}")
        return 0

    return _with_users(run)


def user_disable(args) -> int:
    return _set_disabled(args, True)


def user_enable(args) -> int:
    return _set_disabled(args, False)


def user_delete(args) -> int:
    def run(conn) -> int:
        row = accounts.find_by_name(conn, args.name)
        if row is None:
            print(f"error: no such user {args.name!r}", file=sys.stderr)
            return 1
        if not args.yes:
            n = conn.execute("SELECT count(*) AS n FROM sources WHERE user_id = %s",
                             (row["id"],)).fetchone()["n"]  # fmt: skip
            print(f"This permanently deletes {args.name!r} with {n} source(s) and everything "
                  "else they own.")  # fmt: skip
            if input(f"Type the user name ({args.name}) to confirm: ").strip() != args.name:
                print("aborted; nothing was deleted", file=sys.stderr)
                return 1
        accounts.delete_account(conn, row["id"])
        print(f"{args.name} deleted; the worker removes their files and memory documents")
        return 0

    return _with_users(run)


def user_link(args) -> int:
    def run(conn) -> int:
        _uid, new = accounts.link(conn, args.name, args.channel, args.identity)
        print(f"{args.channel}:{args.identity.strip()} -> {args.name}"
              + ("" if new else " (already linked)"))
        return 0

    return _with_users(run)


def user_unlink(args) -> int:
    def run(conn) -> int:
        if not accounts.unlink(conn, args.channel, args.identity):
            print(f"error: {args.channel}:{args.identity} is not linked", file=sys.stderr)
            return 1
        print(f"unlinked {args.channel}:{args.identity.strip()}")
        return 0

    return _with_users(run)


def cmd_web(args) -> int:
    import uvicorn

    from .web.app import check_dev_user, create_app

    s = get_settings()
    try:
        check_dev_user(s, args.host)
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    port = args.port or s.web_port
    if s.web_dev_user:
        print("!" * 72 + f"\nWARNING: REELDEX_WEB_DEV_USER={s.web_dev_user!r}: NO AUTHENTICATION, "
              "everyone who can reach this port acts as that user.\nLocal development only.\n"
              + "!" * 72, file=sys.stderr)  # fmt: skip
    uvicorn.run(create_app(s), host=args.host, port=port, log_level=s.log_level.lower(),
                access_log=False, log_config=None)  # fmt: skip
    # log_config=None: uvicorn's records go through our handlers, so they reach web.log too
    return 0


WEB_HOST_DEFAULT = "127.0.0.1"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="reeldex")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate", help="apply DB migrations").set_defaults(fn=cmd_migrate)
    a = sub.add_parser("ingest", help="ingest a URL or local video file")
    a.add_argument("target")
    a.add_argument("--user", default=None)
    a.set_defaults(fn=cmd_ingest)
    w = sub.add_parser("worker", help="run the job worker")
    w.add_argument("--once", action="store_true", help="exit when no job is claimable")
    w.set_defaults(fn=cmd_worker)
    st = sub.add_parser("status", help="show a source and its stages")
    st.add_argument("id")
    st.set_defaults(fn=cmd_status)
    sh = sub.add_parser("show", help="print what reeldex knows about sources (read-only)")
    sh.add_argument("refs", nargs="*", help="refs (rx-k3f9qa or k3f9qa) or source UUIDs")
    sh.add_argument("--last", type=int, default=0, metavar="N", help="the owner's last N sources")
    sh.add_argument("--user", default=None, help="owner for --last (default: REELDEX_DEFAULT_USER)")
    sh.add_argument("--max-transcript-chars", type=int, default=12000)
    sh.set_defaults(fn=cmd_show)
    ax = sub.add_parser("ai-export", help="run the read-only export listener of the AI link")
    ax.add_argument("--host", default="127.0.0.1",
                    help="bind address (not 0.0.0.0 outside its own container)")
    ax.add_argument("--port", type=int, default=None, help="default: REELDEX_AI_EXPORT_PORT")
    ax.set_defaults(fn=cmd_ai_export)
    asx = sub.add_parser("ai-link-secret", help="create the signing secret of the AI link")
    asx.add_argument("--force", action="store_true", help="replace an existing secret")
    asx.set_defaults(fn=cmd_ai_link_secret)
    al = sub.add_parser("ai-link", help="print an expiring read-only link for a public AI")
    al.add_argument("--user", required=True)
    al.add_argument("refs", nargs="+", help="refs (rx-k3f9qa or k3f9qa), at most 20")
    al.set_defaults(fn=cmd_ai_link)
    ae = sub.add_parser("ask-eval", help="run a question set through the Ask pipeline (read-only)")
    ae.add_argument("--questions", metavar="FILE", help="JSON question set")
    ae.add_argument("--user", default=None, help="account to ask as (default: the file's user)")
    ae.add_argument("--out", default=None, metavar="DIR", help="default var/eval/runs/ask-<UTC>")
    ae.add_argument("--label", default=None)
    ae.add_argument("--case", action="append", metavar="ID", help="only this case (repeatable)")
    ae.add_argument("--compare", nargs=2, metavar=("RUN_A", "RUN_B"), help="compare two runs")
    ae.set_defaults(fn=cmd_ask_eval)
    ee = sub.add_parser("extract-eval", help="re-run extraction on stored inputs (read-only)")
    ee.add_argument("--user", default=None, help="owner for --last/--all (default: default user)")
    ee.add_argument("--source", action="append", metavar="REF", help="ref or UUID (repeatable)")
    ee.add_argument("--last", type=int, default=0, metavar="N", help="the owner's last N sources")
    ee.add_argument("--all", action="store_true", help="all done sources of the owner")
    ee.add_argument("--out", default=None, metavar="DIR", help="default var/eval/runs/extract-<T>")
    ee.add_argument("--label", default=None)
    ee.add_argument("--compare", nargs=2, metavar=("RUN_A", "RUN_B"), help="compare two runs")
    ee.set_defaults(fn=cmd_extract_eval)
    g = sub.add_parser("geocode", help="backfill coordinates for place entries (Photon)")
    g.add_argument("refs", nargs="*", help="source refs or UUIDs whose places to geocode")
    g.add_argument("--all", action="store_true", help="all place entries")
    g.add_argument("--force", action="store_true", help="also redo entries already tried")
    g.set_defaults(fn=cmd_geocode)
    ap = sub.add_parser("autophoto", help="backfill automatic pictures for places without one")
    ap.add_argument("refs", nargs="*", help="source refs or UUIDs whose places to look up")
    ap.add_argument("--all", action="store_true", help="all place entries")
    ap.add_argument("--retry", action="store_true", help="also look again where nothing matched")
    ap.add_argument("--limit", type=int, default=50, metavar="N", help="at most N places per run")
    ap.add_argument("--dry-run", action="store_true", help="list the places due, fetch nothing")
    ap.set_defaults(fn=cmd_autophoto)
    r = sub.add_parser("retry", help="requeue failed jobs of a source")
    r.add_argument("id")
    r.set_defaults(fn=cmd_retry)
    rp = sub.add_parser("reprocess", help="re-run sources from a stage onward")
    rp.add_argument("refs", nargs="*", help="refs (rx-k3f9qa) or source UUIDs")
    rp.add_argument("--from", dest="stage", default="fetch", metavar="STAGE",
                    help="first stage to re-run (default: fetch; see STAGE_ORDER)")
    rp.add_argument("--all", action="store_true", help="every done source")
    rp.set_defaults(fn=cmd_reprocess)
    vp = sub.add_parser("vault-prune", help="delete vault notes of entries that no longer exist")
    vp.set_defaults(fn=cmd_vault_prune)
    ms = sub.add_parser("memory-sync", help="push pointer documents to the memory sink (backfill)")
    ms.add_argument("refs", nargs="*", help="refs (rx-k3f9qa) or source UUIDs")
    ms.add_argument("--all", action="store_true", help="all done sources")
    ms.add_argument("--dry-run", action="store_true", help="print what would be sent")
    ms.set_defaults(fn=cmd_memory_sync)
    b = sub.add_parser("bot", help="run the Matrix capture bot (or: bot register)")
    b.set_defaults(fn=cmd_bot, bot_cmd="run")
    bsub = b.add_subparsers(dest="bot_cmd")
    bsub.add_parser("run", help="run the bot (default)")
    reg = bsub.add_parser("register", help="register the bot account with a registration token")
    reg.add_argument("--username", required=True, help="localpart, e.g. reeldex-bot")
    reg.add_argument("--token-file", required=True)
    reg.add_argument("--secrets-file", default=None, help="default: REELDEX_MATRIX_SECRETS_FILE")
    tg = sub.add_parser("telegram", help="run the optional Telegram capture bot (long polling)")
    tg.set_defaults(fn=cmd_telegram)
    wb = sub.add_parser("web", help="run the read-only web UI (behind oauth2-proxy)")
    wb.add_argument("--port", type=int, default=None, help="default: REELDEX_WEB_PORT (18170)")
    wb.add_argument("--host", default=WEB_HOST_DEFAULT,
                    help="bind address (default 127.0.0.1; 0.0.0.0 only inside the web container, "
                         "whose network only oauth2-proxy can reach)")  # fmt: skip
    wb.set_defaults(fn=cmd_web)
    us = sub.add_parser("user", help="accounts: list, disable, enable, delete, link, unlink")
    us.set_defaults(fn=cmd_user)
    usub = us.add_subparsers(dest="user_cmd", required=True)
    usub.add_parser("list", help="users, their identities and source counts").set_defaults(
        user_fn=user_list)
    for nm, fn, hp in (("disable", user_disable, "no login and no capture on any channel"),
                       ("enable", user_enable, "undo disable")):
        x = usub.add_parser(nm, help=hp)
        x.add_argument("name")
        x.set_defaults(user_fn=fn)
    x = usub.add_parser("delete", help="delete a user and all their data (files go via the worker)")
    x.add_argument("name")
    x.add_argument("--yes", action="store_true", help="do not ask")
    x.set_defaults(user_fn=user_delete)
    x = usub.add_parser("link", help="let a channel identity act as a user (created if new)")
    x.add_argument("name")
    x.add_argument("channel", choices=accounts.CHANNELS)
    x.add_argument("identity", help="Keycloak subject | @user:server | numeric Telegram id")
    x.set_defaults(user_fn=user_link)
    x = usub.add_parser("unlink", help="remove a link (the user and its data stay)")
    x.add_argument("channel", choices=accounts.CHANNELS)
    x.add_argument("identity")
    x.set_defaults(user_fn=user_unlink)
    args = p.parse_args(argv)
    if args.fn is cmd_bot and args.bot_cmd is None:
        args.bot_cmd = "run"
    s = get_settings()
    names = {cmd_worker: "worker", cmd_bot: "bot", cmd_telegram: "telegram", cmd_web: "web"}
    log_name = names.get(args.fn)  # only long-running processes get a file
    setup_logging(s.log_level, s.log_json, s.log_dir, log_name, s.log_keep_days)
    if args.fn is cmd_web and not db.is_sqlite_url(s.database_url):
        db.wait_for_schema(s)  # the web role cannot migrate: the worker does (app role)
    elif log_name and s.auto_migrate:  # a pulled image brings its schema: no separate step
        applied = db.migrate(s)
        if applied:
            logging.getLogger("reeldex.migrate").info("applied migrations: %s", ", ".join(applied))
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
