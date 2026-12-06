-- A menu that exists only as pictures on the place's own site is read by OCR (homepage.py): its
-- text is stored like any menu, menu_kind 'image' says where the text came from (no menu_pdf).
-- The CHECK of 0029 knew html and pdf only. menu_rules is not touched: raising
-- homepage.MENU_RULES_VERSION makes the sweep look at food places without a menu once more.
ALTER TABLE entry_websites DROP CONSTRAINT IF EXISTS entry_websites_menu_kind_check;
ALTER TABLE entry_websites
    ADD CONSTRAINT entry_websites_menu_kind_check CHECK (menu_kind IN ('html', 'pdf', 'image'));
