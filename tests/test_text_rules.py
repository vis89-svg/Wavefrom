from src.text_rules import clean, clean_fragment, format_fixes, learn_fixes, parse_fixes


def test_light_removes_sounds_and_stutters_only():
    out = clean("uh so so far the the answer is um yes", "light")
    assert out == "So far the answer is yes"


def test_light_keeps_real_doubles_and_meaningful_words():
    s = "I know that that is true. It was very very good. I like it."
    assert clean(s, "light") == s


def test_strong_drops_filler_you_know_and_like_but_not_real_uses():
    assert clean("because like you know the Groq plan.", "strong") == "Because the Groq plan."
    keep = "Do you know the way? I like it. It looks like rain. You know what, I agree."
    assert clean(keep, "strong") == keep


def test_word_fixes_are_whole_word_and_case_insensitive():
    fixes = {"GOG": "Groq", "detention": "dictation"}
    assert clean("the gog plan and the detention part", "off", fixes) == \
        "The Groq plan and the dictation part"
    assert clean("goggles", "off", fixes) == "Goggles"


def test_never_eats_a_real_sentence():
    assert clean("uh", "strong") == ""
    assert clean("you know like uh you know", "strong") != ""


def test_fragment_has_no_mid_sentence_capitals():
    assert clean_fragment(" uh the plan, i think", "light") == " the plan, I think"


def test_learn_fixes_skips_common_words_and_case_only_edits():
    assert learn_fixes("the GOG plan", "the Groq plan") == [("GOG", "Groq")]
    assert learn_fixes("the cat", "a cat") == []
    assert learn_fixes("hello world", "Hello World") == []


def test_fix_list_round_trip():
    fixes = {"GOG": "Groq", "detention": "dictation"}
    assert parse_fixes(format_fixes(fixes)) == fixes
    assert parse_fixes("a => b\nbad line\nc → d\n") == {"a": "b", "c": "d"}
