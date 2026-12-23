from polibot.dedupe import near_duplicate_groups
from polibot.lean import LeanTagger
from polibot.text import KeywordMatcher, html_to_text, ngrams, normalize, tokens


def test_normalize_strips_links_and_mentions():
    assert normalize("Look @someone https://t.co/x  THIS’s it") == "look this's it"


def test_html_to_text():
    assert html_to_text("<p>Hello <a href='x'>#tag</a><br>world &amp; you</p>") == "Hello #tag world & you"


def test_ngrams_skip_stopword_edges_and_generic_words():
    grams = ngrams(tokens("Stop the steal now, they know it"))
    assert "stop the steal" in grams
    assert "the steal" not in grams          # starts with a stopword
    assert "know" not in grams               # generic single word
    assert "steal" in grams


def test_ngrams_keep_hashtags_separate():
    grams = ngrams(tokens("Vote today #VoteBlue now"))
    assert "#voteblue" in grams
    assert not any("#voteblue " in g or " #voteblue" in g for g in grams)


def test_keyword_matcher_case_rules():
    m = KeywordMatcher(["ICE", "=House", "tax cuts", "2028"])
    assert m.matches("ICE agents arrived")
    assert not m.matches("ice cream truck")          # acronym is case-sensitive
    assert m.matches("The House voted")
    assert not m.matches("my house is cold")         # '=' forces exact case
    assert m.matches("new TAX CUTS plan")            # normal keywords ignore case
    assert m.matches("tax-cuts debate")              # space matches a hyphen too
    assert m.matches("the 2028 race")
    assert not m.matches("taxation")


def test_lean_tagger(cfg):
    t = LeanTagger(cfg.lexicon)
    assert t.lean("The radical left wants open borders")[0] == "right"
    assert t.lean("The MAGA cult cheered again")[0] == "left"
    assert t.lean("Big rally tonight #MAGA")[0] == "right"
    assert t.lean("Both parties are the same, it's the uniparty")[0] == "other"
    lean, terms = t.lean("MAGA cult vs radical left")
    assert lean == "unclear" and terms                # a tie is never given a side
    assert t.lean("I had lunch today")[0] == "unclear"
    assert t.lean("I'm prolife and proud")[0] == "right"  # hyphen optional


def test_tactics(cfg):
    t = LeanTagger(cfg.lexicon)
    assert "identity_claim" in t.tactics("As a lifelong Democrat I can't support this")
    assert "demobilization" in t.tactics("Don't even bother to vote")
    assert "conspiracy" in t.tactics("Do your own research")
    assert "engagement_bait" in t.tactics("RT if you agree!")
    assert t.tactics("The committee meets on Tuesday") == []


def test_near_duplicates_grouped_and_short_ignored():
    texts = [
        "The open borders crowd will never admit what this is doing to our towns",
        "The open borders crowd will never admit what this is doing to our towns!!",
        "the open borders crowd will never admit what this is doing to our town",
        "A completely different comment about the budget hearing and its schedule",
        "So true",
        "So true",
    ]
    groups = near_duplicate_groups(texts)
    assert len(groups) == 1
    assert sorted(groups[0]) == [0, 1, 2]


def test_looks_english():
    from polibot.text import looks_english

    assert looks_english("The Senate passed the bill late on Thursday after a long debate in the chamber")
    assert not looks_english("Além dos animais, a equipe da Delegacia de Proteção ao Meio Ambiente apreendeu duas armas")
    assert looks_english("#ICE #raids #Chicago")            # too short to judge
    assert looks_english("ICE raids continue in Chicago, Democrats object")


def test_spam_pattern_ignores_news_about_apps(cfg):
    t = LeanTagger(cfg.lexicon)
    assert "spam_promo" not in t.tactics("Florida man arrested over threats in a neo-Nazi Telegram group")
    assert "spam_promo" in t.tactics("Join our Telegram for daily signals")
    assert "spam_promo" in t.tactics("WhatsApp: +1 555 0100 for details")
