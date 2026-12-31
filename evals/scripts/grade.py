"""Grade saved answers by hand, to compare your grades with the LLM judge.

Usage (from evals/):
  python scripts/grade.py results/single-turn.json results/multi-step.json

Each question is asked twice, with different answers. Grades are saved to results/grades.json.
To add a note, write it after the grade, e.g. "n wrong stop".
"""

import json
import random
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

GRADES_FILE = Path(__file__).parents[1] / "results" / "grades.json"
ANSWERS_PER_QUESTION = 2
# The layout of lib/judgePrompt.txt.
JUDGE_PROMPT = re.compile(
    r"<Question>\n(.*)\n</Question>\n<Answer>\n(.*)\n</Answer>\n<Criterion>\n(.*)\n</Criterion>",
    re.DOTALL,
)


def load_judged_answers(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    answers = []
    for row in data["results"]["results"]:
        if row["gradingResult"] is None:  # no answer because of an API error
            continue
        for check in row["gradingResult"]["componentResults"]:
            if check["assertion"]["type"] == "llm-rubric":
                # Show exactly what the judge saw, also the timetable or alerts added to the answer.
                question, answer, criterion = JUDGE_PROMPT.search(
                    check["metadata"]["renderedGradingPrompt"]
                ).groups()
                answers.append(
                    {
                        "test": row["testCase"]["description"],
                        "model": row["provider"]["label"],
                        "question": question,
                        "criterion": criterion,
                        "answer": answer,
                        "judge_passed": check["pass"],
                    }
                )
    return answers


def main():
    answers = [answer for path in sys.argv[1:] for answer in load_judged_answers(path)]
    grades = json.loads(GRADES_FILE.read_text(encoding="utf-8")) if GRADES_FILE.exists() else []

    random.shuffle(answers)
    answers.sort(key=lambda answer: answer["judge_passed"])
    times_asked = Counter(grade["question"] for grade in grades)
    seen = {(grade["question"], grade["answer"]) for grade in grades}
    to_grade = []
    for answer in answers:
        key = (answer["question"], answer["answer"])
        if times_asked[answer["question"]] < ANSWERS_PER_QUESTION and key not in seen:
            times_asked[answer["question"]] += 1
            seen.add(key)
            to_grade.append(answer)
    random.shuffle(to_grade)

    for number, answer in enumerate(to_grade, 1):
        print(f"\n=== {number}/{len(to_grade)} ===")
        print(f"QUESTION:  {answer['question']}")
        print(f"CRITERION: {answer['criterion']}")
        print(f"ANSWER:    {answer['answer']}")

        choice = ""
        while choice not in ("y", "n", "q"):
            reply = input("Is the answer correct? [y/n, q = quit] ")
            choice, _, note = reply.strip().partition(" ")
        if choice == "q":
            break

        graded_at = datetime.now().isoformat(timespec="seconds")
        grades.append(
            {**answer, "my_grade": choice == "y", "note": note.strip(), "graded_at": graded_at}
        )
        GRADES_FILE.write_text(json.dumps(grades, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
