"""The menu preview parser: confident dish/price rows only, nothing guessed."""

from reeldex.web.menu_parse import MAX_NAME, parse_menu

PIPES = ("Speisekarte\n| Münchner Leberknödelsuppe | 5,50 € |\n"
         "| Hausgemachte Gulaschsuppe | 7,50 € |\n"
         "| Knusprige ½ Schweinshaxe | 17,50 € |")
TACOS = ("ALLE PREISE IN EURO.\nNACHOS & SALSA | 6\nHAUSG. MAISTORTILLA-CHIPS | SALSA PICANTE\n"
         "NACHOS & DIPS | 12\nHAUSG. MAISTORTILLA-CHIPS | SALSA PICANTE | SOUR-CREAM-DIP\n"
         "QUESADILLAS DE MANGO | 11")
COFFEE = ("All Coffee Menu\nExplore the full Kanso selection of coffee. ...\nRegular price\n"
          "€19,00\n\nper\n\n€13,00 - €55,00")
SOUP = ("A01. Peking Suppe\n1,5,c,q\nA02. Miso Suppe\nsauer scharf mit Eier,\n"
        "Würzige japanische Suppe\n6,90€\n4,90 €\n4,90 €")


def test_pipe_table():
    rows = parse_menu(PIPES)
    assert [(r["name"], r["price"]) for r in rows] == [
        ("Münchner Leberknödelsuppe", "5,50 €"), ("Hausgemachte Gulaschsuppe", "7,50 €"),
        ("Knusprige ½ Schweinshaxe", "17,50 €")]


def test_bare_prices_and_descriptions():
    rows = parse_menu(TACOS)
    assert [(r["name"], r["price"]) for r in rows] == [
        ("NACHOS & SALSA", "6 €"), ("NACHOS & DIPS", "12 €"), ("QUESADILLAS DE MANGO", "11 €")]
    assert rows[0]["desc"] == "HAUSG. MAISTORTILLA-CHIPS · SALSA PICANTE"
    assert rows[1]["desc"].endswith("SOUR-CREAM-DIP") and rows[2]["desc"] == ""


def test_trailing_price_with_leaders_and_section_header_is_no_description():
    rows = parse_menu("Vorspeisen\nBruschetta 7,50 €\nCarpaccio .... 12,90 €\n"
                      "Pizza Margherita 9,50\nDesserts\nTiramisu 6,50 EUR")
    assert [(r["name"], r["price"]) for r in rows] == [
        ("Bruschetta", "7,50 €"), ("Carpaccio", "12,90 €"), ("Pizza Margherita", "9,50 €"),
        ("Tiramisu", "6,50 €")]
    assert all(r["desc"] == "" for r in rows)


def test_messy_text_yields_nothing():
    assert parse_menu(COFFEE) == []   # prices without dish names
    assert parse_menu(SOUP) == []     # names and prices separated: never paired
    assert parse_menu("") == [] and parse_menu(None) == []
    assert parse_menu("Pizza 9,50 €\nPasta 8,50 €") == []  # two rows are not a menu we trust


def test_dedupe_and_caps():
    assert len(parse_menu("A Suppe 5,00 €\n" * 5 + "B Salat 6,00 €\nC Brot 3,00 €")) == 3
    long = "X" * 400
    text = f"{long} 5,00 €\nSuppe 5,00 €\nSalat 4,00 €\nBrot 3,00 €"
    assert parse_menu(text)[0]["name"] == "Suppe"
    rows = parse_menu(f"{'Käse ' * 30}| 5\nSuppe | 5\nSalat | 4\nBrot | 3")
    assert len(rows[0]["name"]) <= MAX_NAME


def pairs(text):
    return [(r["name"], r["price"]) for r in parse_menu(text)]


def test_drink_sizes_are_not_prices():
    drinks = ("Coca-Cola Zero\nOhne Zucker 0,33\nFanta\n0,33\nPfirsich-Eistee 0.33\n"
              "Zitronen-Eistee 0.33\nEffect\n0,25\nGoldberg Ginger Ale\n0.2\n"
              "Cola 0,5 l\nWasser 0,25 l\n")
    assert parse_menu(drinks) == []
    # a number below one is a price only with a currency mark
    assert pairs("Kugel Eis 0,80 €\nWasser 0,5 l\nSalat 4,50 €\nBrot 3,00 €") == [
        ("Kugel Eis", "0,80 €"), ("Salat", "4,50 €"), ("Brot", "3,00 €")]


def test_allergen_codes_leave_the_name():
    text = ("Marktbrettl 1,2,11,a,g,j . . . . . . 17,90\nShabu Shabu-WAGYU aus Japan G,L 199.00\n"
            "Sukiyaki-WAGYU aus Japan A,G,I\nShabu Shabu-WAGYU aus Japan G,\nSalat, Brot 5,00")
    assert pairs(text) == [("Marktbrettl", "17,90 €"), ("Shabu Shabu-WAGYU aus Japan", "199,00 €"),
                           ("Salat, Brot", "5,00 €")]


def test_dash_prices_and_list_markers():
    rows = pairs("Suppe 7,-€\nSteak 18,-€\nWagyu 60,- €\n- Salat 4,50 €")
    assert rows == [("Suppe", "7 €"), ("Steak", "18 €"), ("Wagyu", "60 €"), ("Salat", "4,50 €")]


def test_portal_list_format():
    text = ("- Other Drinks\n- Fisch\n"
            "- Pizza 10 € mit Rindersalami Wahl aus: mit Aubergine, mit Basilikum, und mehr. 12 €\n"
            "- Spaghetti mit Sahne, Speck, Eigelb und Grana Padano DOP 12 €\n"
            "- Seafood* Garnelen in mediterraner ... 8 €\n"
            "- Alkoholfreie Getränke Lemonaid LimetteSpezilRedbull ColaChari Tea Mate")
    assert parse_menu(text) == []  # two safe rows only: fallback; ambiguous Pizza line is out
    rows = parse_menu(text + "\n- Tiramisu 6 €")
    assert [r["name"] for r in rows] == [
        "Spaghetti", "Seafood* Garnelen in mediterraner", "Tiramisu"]
    assert rows[0]["desc"].startswith("mit Sahne, Speck") and rows[0]["price"] == "12 €"


def test_one_decimal_prices():
    text = "Pizza Margherita 8,5\nSalat 7,5 €\nBrot € 3.50\nSuppe 4,5€\nKaffee | 2,5\nTee 3,5 EUR"
    assert pairs(text) == [("Pizza Margherita", "8,5 €"), ("Salat", "7,5 €"), ("Brot", "3,50 €"),
                           ("Suppe", "4,5 €"), ("Kaffee", "2,5 €"), ("Tee", "3,5 €")]


def test_sizes_with_one_decimal_are_still_no_prices():
    drinks = "Cola 0,5 l\nWasser 1,5 l\nApfelschorle 0,3l\nBier 0,5\nSaft 0,2 L\nSekt 0,1l\n"
    assert parse_menu(drinks) == []


def test_price_on_the_line_below_the_name():
    text = ("Vorspeisen\nBruschetta\n7,50\nCarpaccio vom Rind\n12,90 €\nPizza Margherita\n9,-\n"
            "Tiramisu\n€ 6,50")
    assert pairs(text) == [("Bruschetta", "7,50 €"), ("Carpaccio vom Rind", "12,90 €"),
                           ("Pizza Margherita", "9 €"), ("Tiramisu", "6,50 €")]


def test_price_below_needs_a_name_directly_above():
    text = "Bruschetta\n7,50\n\n12,90\nCarpaccio\n\n9,50\nSalat\n5,50\nSuppe\n4,50"
    assert pairs(text) == [("Bruschetta", "7,50 €"), ("Salat", "5,50 €"), ("Suppe", "4,50 €")]
    assert parse_menu("Regular price\n€19,00\nper\n€13,00\nTee\n4,50") == []


BARE_DISHES = [("TRUFFLE POLENTA FRIES", "8", "Knusprige Polenta-Pommes · Parmesan · Trüffel-Mayo"),
               ("CORN RIBS", "7", "Geröstete Mais-Ribs · Miso-Butter · Limette"),
               ("BREAKING BREAD", "3,5", "wenn Ihr mehr Brot zum Dippen braucht"),
               ("SMOKED TOMATO & BURRATA", "14", "Intensiv geräucherte Tomaten · Burrata"),
               ("PULLED PORK BURGER", "13", "Brioche · Coleslaw · BBQ-Sauce"),
               ("CAESAR SALAD", "11", "Romana · Parmesan · Croutons"),
               ("MAC AND CHEESE", "9", "Cheddar · Röstzwiebeln")]


def _bare_menu(dishes=BARE_DISHES):
    return "\n".join(f"{n}\n{p}\n{d}" for n, p, d in dishes)


def test_bare_price_layout_gives_rows_with_description():
    rows = parse_menu("Speisen\n" + _bare_menu())
    assert [(r["name"], r["price"]) for r in rows[:3]] == [
        ("TRUFFLE POLENTA FRIES", "8 €"), ("CORN RIBS", "7 €"), ("BREAKING BREAD", "3,5 €")]
    assert len(rows) == len(BARE_DISHES)
    assert rows[0]["desc"] == "Knusprige Polenta-Pommes · Parmesan · Trüffel-Mayo"
    assert rows[2]["desc"] == "wenn Ihr mehr Brot zum Dippen braucht"


def test_bare_integers_elsewhere_stay_no_rows():
    assert parse_menu("Öffnungszeiten\nMo-Fr\n11\nbis\n22\nSa\n12\nbis\n23\nSo\nRuhetag") == []
    counters = "\n".join(f"{n}\n{w}" for n, w in [(25, "Jahre"), (120, "Mitarbeiter"),
                                                 (3, "Standorte"), (40, "Partner")] * 3)
    assert parse_menu(counters) == []
    steps = "\n".join(f"{i}\nSchritt {i} erledigen\nund weiter" for i in range(1, 9))
    assert parse_menu(steps) == []
