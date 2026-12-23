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


def test_lean_from_attacks_on_one_side(cfg):
    t = LeanTagger(cfg.lexicon)
    for text, lean in {
        "Trump has spent a decade trying to destroy our democracy": "left",
        "#pedo_felon_rapist_trump #article2": "left",
        "Impeach this corrupt Trump clan": "left",
        "Crooked Biden sold us out": "right",
        "The Democrats are a pack of liars. Every one": "right",
        "Trump says the press is corrupt": "unclear",
        "Biden is not a crook": "unclear",
        "Trump calls Democrats corrupt": "unclear",             # both sides are named
        "Trump signs the bill. The weather was disgusting": "unclear",
        "This is corrupt": "unclear",
        "Trump meets Eisenkot in Florida": "unclear",
        "Trump tries hard to win. Trump has spent a decade trying to destroy our democracy. When the Democrats "
        "take power, they must act": "left",
        "Trump is corrupt. Biden is corrupt": "unclear",
        "Biden is senile. The Republicans must act": "right",
        "Trump is the most corrupt, dishonest president in US history": "left",
        "TRUMP CRIME FAMILY IN JAIL": "left",
        "Donald J. Trump and his criminal band will last for years": "left",
        # Real comments that a looser rule got wrong.
        "clowns to the left of me, jokers to the right": "unclear",
        "The Dems are not idiots and actually know the laws": "unclear",
        "To make Zelensky sorry for not lying about Biden for him": "unclear",
        "Trump proved that any moron can be president": "unclear",
        "Zelenskyy refused to give dirt on the Bidens, well, that explains how Dictator in Chief is siding": "unclear",
        "Trump's garbage was approved by a corrupt congress": "unclear",
    }.items():
        assert t.label(text)[0] == lean, text
    assert t.label("Crooked Biden sold us out")[1] == ["biden", "crooked"]
    assert t.label("MAGA cult liars vs radical left")[0] == "unclear"       # a tie stays a tie
    assert t.lean("Crooked Biden sold us out") == ("unclear", [])           # plays no part in flagging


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
    for reply in ("Lock him up", "Viva Trump", "Let them die in prison", "lol", "Um, no", "👏👏👏"):
        assert looks_english(reply), reply
    for reply in ("Esto es una vergüenza para todos", "C'est une honte pour la France", "Das ist nicht wahr"):
        assert not looks_english(reply), reply


def test_spam_pattern_ignores_news_about_apps(cfg):
    t = LeanTagger(cfg.lexicon)
    assert "spam_promo" not in t.tactics("Florida man arrested over threats in a neo-Nazi Telegram group")
    assert "spam_promo" in t.tactics("Join our Telegram for daily signals")
    assert "spam_promo" in t.tactics("WhatsApp: +1 555 0100 for details")
