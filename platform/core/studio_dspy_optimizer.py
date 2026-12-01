"""Isolated DSPy demonstration optimization. Read and write JSON on standard I/O."""

import json
import os
from pathlib import Path
import sys


def _deny_outbound(event, _):
    if event.startswith(("socket.", "subprocess.", "os.system", "os.startfile")):
        raise PermissionError("External capabilities are disabled")


def predict_label(pairs, x):
    closest = sorted(pairs, key=lambda pair: abs(pair[0] - x))[:2]
    if len(closest) == 1:
        return closest[0][1]
    (x0, y0), (x1, y1) = closest
    return y0 + (x - x0) * (y1 - y0) / (x1 - x0)


def optimize(train, validation, hints):
    import dspy

    class Mutation(dspy.Signature):
        """Propose a small pure integer expression in x that satisfies the examples."""

        parent: str = dspy.InputField()
        cases: str = dspy.InputField()
        expression: str = dspy.OutputField()

    class Program(dspy.Module):
        def __init__(self):
            self.mutate = dspy.Predict(Mutation)

    examples = [dspy.Example(parent=hints[0], cases=json.dumps([[x, y]]), expression=str(y))
                .with_inputs("parent", "cases") for x, y in train]
    # Hold out vectors when selecting k. Score how well the demonstrations explain
    # local behavior using interpolation between the two closest labeled inputs.
    winners = []
    for count in sorted(set([1, min(3, len(train)), min(6, len(train))])):
        program = dspy.LabeledFewShot(k=count).compile(Program(), trainset=examples, sample=False)
        pairs = [json.loads(example.cases)[0] for example in program.mutate.demos]
        passed = sum(predict_label(pairs, x) == y for x, y in validation)
        winners.append((passed, -count, pairs, program.mutate.signature.instructions))
    passed, negative, pairs, instruction = max(winners, key=lambda row: row[:2])
    return {"holdout_passed": passed, "holdout_cases": len(validation), "k": -negative,
            "baseline_passed": winners[0][0], "examples": pairs, "instruction": instruction}


if __name__ == "__main__":
    sys.addaudithook(_deny_outbound)
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    os.environ["LITELLM_TELEMETRY"] = "False"
    os.environ["DSPY_CACHEDIR"] = str(Path.cwd() / "cache")
    request = json.load(sys.stdin)
    sys.path.extend(sys.argv[1:])
    print(json.dumps(optimize(request["train"], request["validation"], request["seeds"])))
