-- SQLite counterpart of Postgres migration 0030 (same statements, own numbering).
-- Where a stored menu came from, and which look-up rules last tried a food place without one
-- (homepage.py). The rows of 0029 are all menus of the place's own site.
--   menu_origin  site    the menu is on the place's own verified homepage
--                portal  a third-party menu portal (speisekarte.de ...) named the place, showed its
--                        street or postcode and its menu text held prices; menu_url is that page.
--                        Still OUR copy: shown with the portal's name, replaced as soon as the
--                        homepage yields a menu of its own
--   menu_rules   homepage.MENU_RULES_VERSION in force when the place was last looked at for a
--                menu. A food place with no menu and a lower number is looked at once more by the
--                background sweep after the rules changed (like dedupe's RULES_VERSION)
ALTER TABLE entry_websites
    ADD COLUMN menu_origin text NOT NULL DEFAULT 'site' CHECK (menu_origin IN ('site', 'portal'));
ALTER TABLE entry_websites ADD COLUMN menu_rules integer NOT NULL DEFAULT 0;
