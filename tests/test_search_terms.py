"""Inicio search: words in any order, accents ignored, regex characters literal."""
import re

from app.services import search_terms as st


def _rx(word):
    return re.compile(st.word_pattern(word), re.IGNORECASE)


def test_words_split_lower_and_strip_accents():
    assert st.words("  Balatas   JETTA ") == ["balatas", "jetta"]
    assert st.words("Camión baléro") == ["camion", "balero"]


def test_words_drop_punctuation_only_and_cap_at_five():
    assert st.words("(+.)") == []
    assert st.words("") == []
    assert st.words(None) == []
    assert st.words("a b c d e f g") == ["a", "b", "c", "d", "e"]


def test_words_are_cut_at_40_characters():
    assert st.words("x" * 100) == ["x" * 40]


def test_word_pattern_ignores_accents_both_ways():
    assert _rx("camion").search("Camión de carga")
    assert _rx("camion").search("CAMION")
    assert _rx("balero").search("Baléro")
    assert _rx("nino").search("Niño")


def test_word_pattern_is_literal():
    assert _rx("a+b").search("a+b")
    assert not _rx("a+b").search("aab")
    assert _rx("(1)").search("faro (1)")


def test_match_clause_one_or_per_word_on_every_field():
    clause = st.match_clause("jetta bal")
    assert len(clause["$and"]) == 2
    first = clause["$and"][0]["$or"]
    fields = [next(iter(c)) for c in first if "$expr" not in c]
    assert fields == list(st.TEXT_FIELDS)
    assert all(c[f]["$options"] == "i" for c, f in zip(first, fields))
    years = [c for c in first if "$expr" in c]
    assert len(years) == 1 and years[0]["$expr"]["$regexMatch"]["options"] == "i"


def test_match_clause_none_without_words():
    assert st.match_clause("(") is None
    assert st.match_clause("   ") is None


def test_match_clause_adds_shops_when_given():
    clause = st.match_clause("franco jetta", shop_ids_for=lambda pattern: ["g9"] if pattern == st.word_pattern("franco") else [])
    assert {"creatorGroup": {"$in": ["g9"]}} in clause["$and"][0]["$or"]
    assert not any("creatorGroup" in c for c in clause["$and"][1]["$or"])
