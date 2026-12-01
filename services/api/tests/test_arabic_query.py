"""B6-1: Arabic query expansion (app/arabic_query.py). Pure functions, no database, no engine: case tables."""
from __future__ import annotations

import random

import pytest

from app.arabic_query import (ADD_PREFIXES, MAX_VARIANTS, STOPWORDS, STRIP_PREFIXES, clean, light, normalize, variants, word_alternatives)


@pytest.mark.parametrize("raw,want", [
    ("أحمد", "احمد"), ("إسلام", "اسلام"), ("آمن", "امن"), ("ٱلله", "الله"),                  # alef variants
    ("على", "على"), ("مستشفى", "مستشفي"), ("وعلى", "وعلى"), ("علي", "علي"),                                                    # ى -> ي
    ("الفَاتُورَةُ", "الفاتورة"), ("كَتَبَ", "كتب"), ("مُحَمَّد", "محمد"), ("اللّه", "الله"),  # tashkeel (shadda included)
    ("فــاتــورة", "فاتورة"), ("ـــ", ""),                                                     # tatweel
    ("  فاتورة \t  الكهرباء  ", "فاتورة الكهرباء"), ("a   b", "a b"),                   # whitespace
    ("ة", "ة"), ("مدرسة", "مدرسة"), ("ؤ ئ", "ؤ ئ"),                                           # untouched letters
    ("Invoice 2026", "Invoice 2026"), ("", ""),
])
def test_normalize(raw: str, want: str):
    assert normalize(raw) == want


def test_normalize_is_idempotent():
    for s in ("أَحْمَدُ إلى المَدْرَسَةِ", "الـــفاتورة", "  x  "):
        assert normalize(normalize(s)) == normalize(s)


def test_clean_removes_control_characters_and_edges():
    assert clean("  فاتورة\x00\x07\n ") == "فاتورة"
    assert clean("a\tb") == "a b"


# ── per-word alternatives ───────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("word,want", [
    ("فاتورة", ["الفاتورة", "وفاتورة", "والفاتورة", "بفاتورة", "بالفاتورة", "لفاتورة", "للفاتورة"]),
    ("الفاتورة", ["فاتورة"]),
    ("والفاتورة", ["فاتورة", "الفاتورة"]),
    ("بالمدرسة", ["مدرسة", "المدرسة"]),
    ("وبالمدرسة", ["مدرسة", "بالمدرسة"]),   # the longest prefix first, then the next one that is a prefix of the word
    ("للمدرسة", ["مدرسة", "لمدرسة"]),
    ("لبن", ["اللبن", "ولبن", "واللبن", "بلبن", "باللبن", "للبن", "لللبن"]),  # a root letter that looks like a prefix
])
def test_word_alternatives(word: str, want: list[str]):
    assert word_alternatives(word) == want


@pytest.mark.parametrize("word", ["", "ال", "في", "من", "بن", "لا", "وب", "a", "ab", "invoice", "2026", "ا", "ــــ"])
def test_a_word_shorter_than_three_letters_or_not_arabic_has_no_alternatives(word: str):
    assert word_alternatives(word) == []


def test_a_prefix_is_not_stripped_when_fewer_than_three_letters_would_remain():
    assert "له" not in word_alternatives("الله")     # الله -> له would be 2 letters
    assert word_alternatives("الله") == []
    assert word_alternatives("للتو") == ["لتو"]       # لل -> تو is too short; ل -> لتو keeps 3
    assert all(len(a) >= 3 for a in word_alternatives("وبال") + word_alternatives("بالو"))


def test_a_word_that_carries_the_article_is_not_given_another_prefix():
    for w in ("الكتاب", "والكتاب", "بالكتاب", "وبالكتاب", "للكتاب"):
        assert not any(a.startswith(("ال", "وال", "بال", "لل")) and len(a) > len(w) for a in word_alternatives(w)), w


# ── whole-query variants ────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("q,want", [
    ("فاتورة", ["فاتورة", "الفاتورة", "وفاتورة", "والفاتورة"]),
    ("الفاتورة", ["الفاتورة", "فاتورة"]),
    ("والكتاب", ["والكتاب", "كتاب", "الكتاب"]),
    ("بنك", ["بنك", "البنك", "وبنك", "والبنك"]),
    ("أحمد", ["أحمد", "الأحمد", "وأحمد", "احمد"]),            # prefixes keep the hamza; the hamza-less form takes the LAST slot
    ("الفَاتُورَة", ["الفَاتُورَة", "الفاتورة", "فاتورة"]),     # typed with tashkeel: as typed, normalised, then stripped
    ("فاتورة الكهرباء", ["فاتورة الكهرباء", "الفاتورة الكهرباء", "فاتورة كهرباء", "وفاتورة الكهرباء"]),  # words take turns
    ("في البنك", ["في البنك", "في بنك"]),                       # «في» (2 letters) is never touched
    ("ab", ["ab"]), ("في", ["في"]), ("it is", ["it is"]),
    ("invoice 2026", ["invoice 2026"]),
    ("فاتورة invoice", ["فاتورة invoice", "الفاتورة invoice", "وفاتورة invoice", "والفاتورة invoice"]),
])
def test_variants_table(q: str, want: list[str]):
    assert variants(q) == want


def test_the_original_is_always_first_exactly_as_typed():
    for q in ("أحمد", "الفَاتُورَة", "  فاتورة  ", "فــاتورة"):
        assert variants(q)[0] == q.strip()


def test_at_most_four_variants_including_the_original():
    for q in ("فاتورة", "أحمد", "فاتورة الكهرباء والماء", "كتاب مدرسة بنك شركة", "وبالمدرسة"):
        v = variants(q)
        assert 1 <= len(v) <= MAX_VARIANTS == 4, q
    assert len(variants("فاتورة", limit=2)) == 2 and variants("فاتورة", limit=1) == ["فاتورة"] and variants("فاتورة", limit=0) == []


def test_no_variant_is_repeated():
    for q in ("فاتورة", "فاتورة فاتورة", "الفاتورة فاتورة", "أحمد احمد", "بنك بنك بنك"):
        v = variants(q)
        assert len(v) == len(set(v)), (q, v)


def test_empty_and_blank_queries_have_no_variants():
    assert variants("") == [] and variants("   \x00 ") == []


def test_no_variants_for_tokens_under_three_letters():
    assert variants("لا") == ["لا"] and variants("و ب ل") == ["و ب ل"] and variants("من في عن") == ["من في عن"]


def test_deterministic_across_calls_and_hash_seeds():
    q = "فاتورة الكهرباء والماء"
    first = variants(q)
    for _ in range(50):
        assert variants(q) == first
    random.seed(1)
    assert variants(q) == first


def test_variants_stay_within_the_engines_length_limit():
    long_q = "ك" * 199
    v = variants(long_q)
    assert v[0] == long_q and all(len(x) <= 200 for x in v)
    assert variants("ك" * 300)[0] == "ك" * 200  # never over what the engine takes


def test_prefix_tables_are_the_contract_set():
    assert set(ADD_PREFIXES) == {"ال", "و", "وال", "ب", "بال", "ل", "لل"}
    assert set(ADD_PREFIXES) <= set(STRIP_PREFIXES)


# ── B6 review: prefix variants keep the correct spelling ────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("q,want", [
    ("الأسبوع", ["الأسبوع", "أسبوع", "الاسبوع"]),                     # never «اسبوع» (a hamza-less stem that matches nothing correctly spelled)
    ("مستشفى", ["مستشفى", "المستشفى", "ومستشفى", "مستشفي"]),          # never «المستشفي» before the correct «المستشفى»
    ("بالمستشفى", ["بالمستشفى", "مستشفى", "المستشفى", "بالمستشفي"]),
    ("إسلام", ["إسلام", "الإسلام", "وإسلام", "اسلام"]),
    ("آخر", ["آخر", "الآخر", "وآخر", "اخر"]),
])
def test_prefix_variants_are_built_from_the_hamza_preserving_form(q, want):
    assert variants(q) == want


@pytest.mark.parametrize("q", ["على", "في", "من", "إلى", "الى", "عن", "وعلى", "فعلى", "هذا", "التي"])
def test_a_common_word_never_becomes_another_word(q):
    assert variants(q) == [q]
    assert word_alternatives(q) == []


def test_on_is_never_respelled_into_the_name_ali_nor_prefixed():
    for q in ("على الفاتورة", "تحدث على الفاتورة", "فاتورة على"):
        for v in variants(q):
            assert "علي" not in v.split() and "العلى" not in v.split() and "وعلى" not in v.split() and "بعلى" not in v.split(), (q, v)
    assert variants("علي")[0] == "علي"  # the name itself is an ordinary word


def test_a_stripped_stem_under_three_letters_is_never_produced():
    for w in ("بعد", "لكن", "وفي", "بن", "الله", "للتو", "بيد", "ولد", "وقت", "عمل", "بنك", "بيت"):
        for a in word_alternatives(w):
            assert len(a) >= 3, (w, a)
    assert word_alternatives("بعد") == [] and word_alternatives("لكن") == [] and word_alternatives("وفي") == []


def test_the_hamza_less_form_has_the_last_slot_and_is_never_crowded_out():
    v = variants("أحمد")
    assert v[-1] == "احمد" and len(v) == 4
    assert variants("فاتورة")[-1] == "والفاتورة"   # nothing to respell: prefix variants fill all slots
    v = variants("الفَأَسْبُوع")
    assert v[0] == "الفَأَسْبُوع" and v[1] == light("الفَأَسْبُوع") and v[-1] == normalize("الفَأَسْبُوع") and len(v) <= 4


def test_stopwords_table_is_what_the_review_named():
    assert {"على", "في", "من", "إلى", "عن"} <= STOPWORDS
