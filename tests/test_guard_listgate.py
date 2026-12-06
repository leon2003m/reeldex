"""Exercise the exact list-completeness threshold and maximum output size."""

from reeldex.config import Settings
from reeldex.knowledge import EntryModel
from reeldex.listgate import ListItem, apply_gate


def gate(items_count, cap):
    settings = Settings(_env_file=None, extract_gate_min_items=3, extract_max_entries=cap,
                        extract_gate_llm=False)
    names = ["Alpha Market", "Bravo Market", "Charlie Market", "Delta Market", "Echo Market"]
    items = [ListItem(name=n, spans=[(1, 12, 2, 12)], quote=f"{n} 1.12.-2.12.")
             for n in names[:items_count]]
    entries = [EntryModel(type="place", title=names[0], name=names[0],
                          summary="A listed market.", confidence=0.9)]
    return apply_gate(settings, entries, items, {}, 2026, set(), "guard-test")


def test_exact_minimum_is_allowed_but_shorter_input_is_not_a_list():
    short, stats = gate(2, 10)
    assert len(short) == 1 and stats["added"] == 0
    enough, stats = gate(3, 10)
    assert [entry.title for entry in enough] == ["Alpha Market", "Bravo Market", "Charlie Market"]
    assert stats["added"] == 2
    assert all(entry.dates for entry in enough)


def test_entry_cap_stops_at_limit_and_larger_budget_allows_remaining_items():
    capped, stats = gate(5, 3)
    assert len(capped) == 3 and stats["added"] == 2
    allowed, stats = gate(5, 5)
    assert len(allowed) == 5 and stats["added"] == 4
