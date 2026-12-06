# reeldex-matrix: local Matrix spike (LOCAL ONLY)

Tuwunel v1.9.4 (`ghcr.io/matrix-construct/tuwunel:v1.9.4`), federation off, bound to 127.0.0.1:18008,
server name `reeldex.local`. Registration only with the token in `secrets/reg_token` (gitignored).
Bot: matrix-nio 0.26 with vodozemac (no libolm needed), venv in `bot/.venv`.

## Start / stop
    cd dev/matrix                                 # from the repo root
    docker compose -p reeldex-matrix up -d        # homeserver
    docker compose -p reeldex-matrix ps           # should say (healthy)
    docker compose -p reeldex-matrix down         # stop (data/ is kept)
    # bot (first run registers @reeldexbot1 with the token; creds in secrets/, crypto store in bot/store/)
    (nohup bot/.venv/bin/python bot/bot.py > bot/bot.log 2>&1 & echo $! > bot/bot.pid)
    kill $(cat bot/bot.pid)
    # venv from scratch: python3 -m venv bot/.venv && bot/.venv/bin/pip install 'matrix-nio[e2e]'

## Tests
    curl -s http://127.0.0.1:18008/_matrix/client/versions
    bot/.venv/bin/python test_e2ee.py     # encrypted DM: URL + file -> decrypted replies, prints RESULT: PASS
(`test_e2ee.py` creates a fresh DM room each run as user @testuser5; state in `test/`, gitignored.)
Sliding sync: POST /_matrix/client/unstable/org.matrix.simplified_msc3575/sync (Bearer token) is served.

## Notes / gotchas
- nio's plain `sync()` does not upload device keys; the test calls `keys_upload()`. The bot uses `sync_forever()`.
- nio does not query/claim keys by itself; the bot calls `keys_query/keys_claim/share_group_session` before sending
  (otherwise the user's devices never get the megolm key and replies stay undecryptable).
- Tuwunel UIA registration needs the `session` echoed back; nio's `register_with_token` fails, so common.py does it with aiohttp.
- Do not delete secrets/*.json: passwords are random and not recoverable (accounts would have to be recreated under new names).
- Elsewhere: uses rocksdb_allow_fallocate=false because `/` is btrfs.
