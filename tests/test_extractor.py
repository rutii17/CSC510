import json

import pytest

import recipe_extractor as r


def recipe(ingredients=(("flour", "2", "cup"),), steps=("Mix the flour.",)):
    return {
        "title": None, "servings": None, "total_time": None,
        "ingredients": [{"name": n, "quantity": q, "unit": u} for n, q, u in ingredients],
        "steps": [{"instruction": s, "time": None} for s in steps],
    }


# ---------- cleaning and chunking ----------

def test_clean_removes_timestamps_tags_and_extra_space():
    raw = "00:01 [Music] add   two eggs\n01:02:03 and mix [Applause]"
    assert r.clean(raw) == "add two eggs and mix"


def test_chunk_short_text_is_one_chunk():
    assert r.chunk("a b c") == ["a b c"]


def test_chunk_overlaps_and_covers_every_word():
    words = [f"w{i}" for i in range(4500)]
    chunks = r.chunk(" ".join(words))
    assert len(chunks) == 3
    covered = set(" ".join(chunks).split())
    assert covered == set(words)
    # consecutive chunks share the 200-word overlap
    assert chunks[0].split()[-200:] == chunks[1].split()[:200]


# ---------- reading model output ----------

def test_parse_json_ignores_text_around_the_object():
    reply = "Sure! Here you go:\n" + json.dumps(recipe()) + "\nHope that helps."
    assert r.parse_json(reply)["ingredients"][0]["name"] == "flour"


@pytest.mark.parametrize("reply", ["no json here", "{not valid}", '{"ingredients": []}',
                                   '{"ingredients": [], "steps": "oops"}'])
def test_parse_json_rejects_bad_replies(reply):
    with pytest.raises(ValueError):
        r.parse_json(reply)


def test_ask_retries_then_succeeds():
    replies = iter(["garbage", json.dumps(recipe())])
    calls = []

    def generate(system, user):
        calls.append(user)
        return next(replies)

    assert r.ask(generate, "sys", "user")["steps"]
    assert len(calls) == 2 and "invalid" in calls[1]


def test_ask_gives_up_after_retries():
    calls = []
    with pytest.raises(ValueError):
        r.ask(lambda s, u: calls.append(1) or "garbage", "sys", "user", retries=2)
    assert len(calls) == 3


# ---------- whole extraction ----------

def test_extract_short_transcript_makes_one_call():
    calls = []
    result = r.extract("whisk two eggs", lambda s, u: calls.append(1) or json.dumps(recipe()))
    assert len(calls) == 1 and result["ingredients"][0]["name"] == "flour"


def test_extract_long_transcript_chunks_then_merges():
    calls = []
    result = r.extract("word " * 4500, lambda s, u: calls.append(u) or json.dumps(recipe()))
    assert len(calls) == 4  # 3 chunks + 1 merge call
    assert "Merge" in calls[-1]
    assert result["steps"]


def test_extract_few_shot_examples_go_in_the_system_prompt():
    seen = []
    r.extract("whisk eggs", lambda s, u: seen.append(s) or json.dumps(recipe()), shots="EXAMPLE-123")
    assert "EXAMPLE-123" in seen[0]


# ---------- scoring ----------

def test_perfect_match_scores_one():
    score = r.evaluate(recipe(), recipe())
    assert score["ingredients"]["f1"] == 1.0
    assert score["quantity_unit_accuracy"] == 1.0
    assert score["steps"]["f1"] == 1.0


def test_missing_ingredient_lowers_recall_only():
    gold = recipe([("flour", "2", "cup"), ("sugar", "1", "tbsp")])
    score = r.evaluate(recipe(), gold)
    assert score["ingredients"]["precision"] == 1.0
    assert score["ingredients"]["recall"] == 0.5
    assert score["missed_ingredients"] == ["sugar"]


def test_invented_ingredient_lowers_precision_only():
    pred = recipe([("flour", "2", "cup"), ("vanilla", "1", "tsp")])
    score = r.evaluate(pred, recipe())
    assert score["ingredients"]["precision"] == 0.5
    assert score["ingredients"]["recall"] == 1.0
    assert score["extra_ingredients"] == ["vanilla"]


def test_wrong_quantity_is_caught_even_when_name_matches():
    score = r.evaluate(recipe([("flour", "3", "cup")]), recipe([("flour", "2", "cup")]))
    assert score["ingredients"]["f1"] == 1.0
    assert score["quantity_unit_accuracy"] == 0.0


def test_plural_and_case_differences_are_ignored():
    score = r.evaluate(recipe([("Eggs", "2", None)]), recipe([("egg", "2", None)]))
    assert score["ingredients"]["f1"] == 1.0


def test_a_gold_step_cannot_be_matched_twice():
    pred = recipe(steps=("Mix the flour well.", "Mix the flour well."))
    score = r.evaluate(pred, recipe(steps=("Mix the flour well.",)))
    assert score["steps"]["precision"] == 0.5
    assert score["steps"]["recall"] == 1.0


def test_unrelated_step_does_not_match():
    score = r.evaluate(recipe(steps=("Bake for an hour.",)), recipe(steps=("Whisk the eggs.",)))
    assert score["steps"]["f1"] == 0.0


def test_empty_prediction_scores_zero_without_crashing():
    empty = {"ingredients": [], "steps": []}
    score = r.evaluate(empty, recipe())
    assert score["ingredients"]["f1"] == 0.0 and score["steps"]["f1"] == 0.0
