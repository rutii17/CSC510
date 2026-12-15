"""Extract structured recipes from cooking video transcripts, and evaluate them.

Install:  pip install torch transformers accelerate
Extract:  python recipe_extractor.py extract transcript.txt -o recipe.json
Evaluate: python recipe_extractor.py evaluate recipe.json verified.json

--shots takes an optional .txt file of worked examples, for a few-shot comparison.
"""
import argparse
import json
import re
from pathlib import Path

MODEL_NAME = "Qwen/Qwen2.5-1.-5B-Instruct" 

SCHEMA = """{
  "title": string or null,
  "servings": string or null,
  "total_time": string or null,
  "ingredients": [{"name": string, "quantity": string or null, "unit": string or null}],
  "steps": [{"instruction": string, "time": string or null}]
}"""

SYSTEM = f"""You extract recipes from cooking video transcripts.
Return only one JSON object with this structure:
{SCHEMA}
Rules:
- Use only information stated in the transcript. Use null for anything not stated.
- Ignore chit-chat, sponsor messages and stories.
- If the speaker corrects themselves, keep the corrected value.
- The transcript may contain speech recognition errors."""


def clean(text):
    """Remove caption timestamps, sound tags and extra whitespace."""
    text = re.sub(r"\d{1,2}:\d{2}(:\d{2})?([.,]\d+)?(\s*-->\s*)?", " ", text)
    text = re.sub(r"\[[^\]]*\]", " ", text)
    return " ".join(text.split())


def chunk(text, size=2000, overlap=200):
    """Split into overlapping word chunks."""
    words = text.split()
    return [" ".join(words[i:i + size])
            for i in range(0, max(len(words) - overlap, 1), size - overlap)]


def load_model(name):
    from transformers import AutoModelForCausalLM, AutoTokenizer
    tokenizer = AutoTokenizer.from_pretrained(name)
    model = AutoModelForCausalLM.from_pretrained(name, torch_dtype="auto", device_map="auto")

    def generate(system, user):
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": user}]
        inputs = tokenizer.apply_chat_template(
            messages, add_generation_prompt=True, return_dict=True,
            return_tensors="pt").to(model.device)
        output = model.generate(**inputs, max_new_tokens=4096, do_sample=False)
        return tokenizer.decode(output[0][inputs["input_ids"].shape[1]:],
                                skip_special_tokens=True)

    return generate


def parse_json(reply):
    start, end = reply.find("{"), reply.rfind("}")
    if start == -1 or end < start:
        raise ValueError("No JSON object in model reply")
    data = json.loads(reply[start:end + 1])
    if not isinstance(data.get("ingredients"), list) or not isinstance(data.get("steps"), list):
        raise ValueError("Reply needs 'ingredients' and 'steps' lists")
    return data


def ask(generate, system, user, retries=2):
    prompt = user
    for attempt in range(retries + 1):
        try:
            return parse_json(generate(system, prompt))
        except ValueError as error:  # includes JSONDecodeError
            if attempt == retries:
                raise
            prompt = f"{user}\n\nYour last reply was invalid ({error}). Return only valid JSON."


def extract(transcript, generate, shots=""):
    system = SYSTEM + (f"\n\nExamples:\n{shots}" if shots else "")
    parts = [ask(generate, system, f"Transcript:\n{c}") for c in chunk(clean(transcript))]
    if len(parts) == 1:
        return parts[0]
    merge = ("These recipes were extracted from consecutive, overlapping parts of one video. "
             "Merge them into one recipe. Remove duplicates, keep steps in order, and prefer "
             "later corrections. Do not add information.\n\n" + json.dumps(parts))
    return ask(generate, SYSTEM, merge)


# ---------- Evaluation ----------

def norm(value):
    words = re.findall(r"[a-z0-9./]+", str(value or "").lower())
    return " ".join(w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words)


def overlap_f1(a, b):
    a, b = set(norm(a).split()), set(norm(b).split())
    return 2 * len(a & b) / (len(a) + len(b)) if a and b else 0.0


def prf(matches, predicted, actual):
    p = matches / predicted if predicted else 0.0
    r = matches / actual if actual else 0.0
    f = 2 * p * r / (p + r) if p + r else 0.0
    return {"precision": round(p, 3), "recall": round(r, 3), "f1": round(f, 3)}


def evaluate(pred, gold, step_threshold=0.5):
    predicted = {norm(i["name"]): i for i in pred["ingredients"]}
    actual = {norm(i["name"]): i for i in gold["ingredients"]}
    shared = predicted.keys() & actual.keys()

    correct_qty = sum(
        all(norm(predicted[n].get(k)) == norm(actual[n].get(k)) for k in ("quantity", "unit"))
        for n in shared)

    # One-to-one greedy step matching by word overlap
    unused = [s["instruction"] for s in gold["steps"]]
    step_matches = 0
    for step in pred["steps"]:
        best = max(unused, key=lambda g: overlap_f1(step["instruction"], g), default=None)
        if best is not None and overlap_f1(step["instruction"], best) >= step_threshold:
            unused.remove(best)
            step_matches += 1

    return {
        "ingredients": prf(len(shared), len(predicted), len(actual)),
        "quantity_unit_accuracy": round(correct_qty / len(shared), 3) if shared else 0.0,
        "steps": prf(step_matches, len(pred["steps"]), len(gold["steps"])),
        "extra_ingredients": sorted(predicted.keys() - actual.keys()),
        "missed_ingredients": sorted(actual.keys() - predicted.keys()),
    }


def read(path):
    return Path(path).read_text(encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    ex = commands.add_parser("extract")
    ex.add_argument("transcript")
    ex.add_argument("-o", "--output", default="recipe.json")
    ex.add_argument("--model", default=MODEL_NAME)
    ex.add_argument("--shots")
    ev = commands.add_parser("evaluate")
    ev.add_argument("predicted")
    ev.add_argument("verified")
    args = parser.parse_args()

    if args.command == "extract":
        recipe = extract(read(args.transcript), load_model(args.model),
                         read(args.shots) if args.shots else "")
        text = json.dumps(recipe, indent=2, ensure_ascii=False)
        Path(args.output).write_text(text, encoding="utf-8")
        print(text)
    else:
        result = evaluate(json.loads(read(args.predicted)), json.loads(read(args.verified)))
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
