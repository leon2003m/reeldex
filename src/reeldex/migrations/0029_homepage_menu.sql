-- Official homepage and menu (Speisekarte) of a place entry (homepage.py).
-- NOTE: numbered 0029; if another branch also adds 0029, renumber this file at merge (nothing
-- else refers to the number).
--
-- One row per place entry once it has been looked at. Everything here was found and verified by
-- our own code; an external service is never the storage:
--   state       set   a homepage was found and verified (url, source)
--               none  looked up, nothing verified; looked up again after homepage_retry_days
--   source      osm / wikidata   the website tag of the matched OpenStreetMap object / its
--                                Wikidata item (the object was matched by name and position)
--               source / search / agent   a page the video's own links or a web search (maybe
--                                led by the model) named, and code found the place's name and
--                                location on it
--   food        the place serves food or drink (OSM amenity or the extracted category): only
--               those get a menu lookup
--   menu_state  NULL not looked at, set a menu was found and verified, none no menu found
--   menu_url    where the menu was found; menu_text its text (HTML page or PDF text layer);
--               menu_pdf the PDF file itself, when the menu is a PDF: both are OUR copy and are
--               shown even when the site is gone
--   menu_fetched_at / menu_checked_at   when the copy was taken / last compared with the site;
--               menu_fails counts consecutive failed re-checks (the copy is kept)
CREATE TABLE entry_websites (
    entry_id uuid PRIMARY KEY REFERENCES entries(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    state text NOT NULL CHECK (state IN ('set', 'none')),
    url text,
    source text CHECK (source IN ('osm', 'wikidata', 'source', 'search', 'agent')),
    food boolean NOT NULL DEFAULT false,
    checked_at timestamptz NOT NULL DEFAULT now(),
    menu_state text CHECK (menu_state IN ('set', 'none')),
    menu_url text,
    menu_kind text CHECK (menu_kind IN ('html', 'pdf')),
    menu_text text,
    menu_pdf bytea,
    menu_hash text,
    menu_fetched_at timestamptz,
    menu_checked_at timestamptz,
    menu_fails integer NOT NULL DEFAULT 0,
    CHECK ((state = 'set') = (url IS NOT NULL)),
    CHECK ((menu_state = 'set') = (menu_url IS NOT NULL))
);
CREATE INDEX entry_websites_user_idx ON entry_websites (user_id);
