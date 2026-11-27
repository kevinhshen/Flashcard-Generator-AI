from flashcard_generator.grounding import card_source_flags, normalize, source_status

NOTES = "An address identifies one byte.\nA pointer   occupies four bytes."
NORMAL = normalize(NOTES)


def test_quote_found_exactly_counts_even_across_line_breaks_and_extra_spaces():
    assert source_status("An address identifies one byte. A pointer occupies four bytes.", NORMAL) == 1


def test_changed_wording_case_or_punctuation_is_not_found():
    assert source_status("An address identifies one byte", NORMAL) == 1  # a real substring still counts
    assert source_status("An address identifies a byte.", NORMAL) == 0
    assert source_status("an address identifies one byte.", NORMAL) == 0
    assert source_status("A pointer occupies four bytes!", NORMAL) == 0


def test_every_quote_on_a_pipeline_card_must_be_found():
    both = "An address identifies one byte.\n\nA pointer occupies four bytes."
    one_bad = "An address identifies one byte.\n\nA pointer occupies eight bytes."
    assert source_status(both, NORMAL) == 1
    assert source_status(one_bad, NORMAL) == 0


def test_no_quote_is_not_the_same_as_a_bad_quote():
    assert source_status("", NORMAL) is None
    assert source_status(None, NORMAL) is None
    assert source_status("  \n\n ", NORMAL) is None


def test_card_flags_keep_card_order():
    cards = [{"source": "An address identifies one byte."}, {"source": "made up"}, {"front": "no source key"}]
    assert card_source_flags(NOTES, cards) == [1, 0, None]
