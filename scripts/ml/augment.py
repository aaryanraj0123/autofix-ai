"""
AutoFix AI v5.0 — Synthetic Traceback Augmentation
Generate varied tracebacks from known error patterns.
Augmentation makes the model robust to path/line/version variation.

Augmentation strategies:
  1. Vary file paths (/home/user → /app → /workspace)
  2. Vary line numbers
  3. Vary package versions in error messages
  4. Add intermediate stack frames
  5. Vary function names in frames
  6. Mix Python versions in sys.version strings

Usage:
    python scripts/ml/augment.py --pattern=ModuleNotFoundError --count=100
    python scripts/ml/augment.py --input=data/bugsinpy_training.jsonl --output=data/augmented.jsonl
"""
from __future__ import annotations
import argparse, json, random, re
from pathlib import Path

FAKE_PATHS = [
    "/app/{module}.py",
    "/home/user/project/{module}.py",
    "/workspace/src/{module}.py",
    "/usr/local/lib/python3.12/site-packages/{module}.py",
    "/opt/app/{module}.py",
    "/{module}.py",
]

FAKE_FUNCTIONS = [
    "main", "run", "execute", "process", "handle", "start",
    "startup", "init", "setup", "configure", "load", "fetch",
]


def augment_traceback(
    traceback: str,
    error_type: str,
    patch: str,
    n: int = 5,
    rng: random.Random | None = None,
) -> list[dict]:
    """Generate n augmented variants of a (traceback, patch) pair."""
    if rng is None:
        rng = random.Random(42)

    augmented = []
    modules = re.findall(r"No module named '([^']+)'", traceback)
    module = modules[0] if modules else "unknown_module"

    for i in range(n):
        # Vary path
        path_template = rng.choice(FAKE_PATHS)
        path = path_template.format(module=module.replace(".", "/"))

        # Vary line number
        line_no = rng.randint(1, 500)

        # Vary function
        func = rng.choice(FAKE_FUNCTIONS)

        # Reconstruct traceback
        new_tb = (
            f"Traceback (most recent call last):\n"
            f'  File "{path}", line {line_no}, in {func}\n'
            f"    import {module}\n"
            f"{error_type}: No module named '{module}'\n"
        )

        # Sometimes add an extra frame
        if rng.random() < 0.3:
            extra_path = rng.choice(FAKE_PATHS).format(module="caller")
            extra_line = rng.randint(1, 200)
            extra_func = rng.choice(FAKE_FUNCTIONS)
            new_tb = (
                f"Traceback (most recent call last):\n"
                f'  File "{extra_path}", line {extra_line}, in {extra_func}\n'
                f"    from {module} import something\n"
                f'  File "{path}", line {line_no}, in {func}\n'
                f"    import {module}\n"
                f"{error_type}: No module named '{module}'\n"
            )

        augmented.append({
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are AutoFix AI. Given a Python error, output a minimal repair JSON: "
                        '{"patch": "...", "explanation": "...", "confidence": 0.9}. '
                        "Output JSON only."
                    ),
                },
                {
                    "role": "user",
                    "content": f"## Python Error\n```\n{new_tb}\n```\n\nGenerate the repair.",
                },
                {
                    "role": "assistant",
                    "content": json.dumps({
                        "patch": patch,
                        "explanation": f"Install missing package: {module}",
                        "confidence": 0.98,
                    }),
                },
            ],
            "metadata": {
                "augmented": True,
                "variant": i + 1,
                "error_type": error_type,
                "module": module,
                "origin": "synthetic_augmentation",
            },
        })

    return augmented


def augment_jsonl(input_path: str, output_path: str, multiplier: int = 3) -> None:
    """Augment an existing JSONL training file."""
    samples = []
    with open(input_path) as f:
        for line in f:
            if line.strip():
                samples.append(json.loads(line))

    rng = random.Random(42)
    all_samples = list(samples)  # keep originals

    for sample in samples:
        msgs = sample.get("messages", [])
        if len(msgs) < 3:
            continue
        user_content = msgs[1].get("content", "")
        tb_match = re.search(r"```\n(.*?)\n```", user_content, re.DOTALL)
        if not tb_match:
            continue
        traceback = tb_match.group(1)
        meta = sample.get("metadata", {})
        error_type = meta.get("error_type", "ModuleNotFoundError")

        # Extract patch from assistant message
        try:
            assistant = json.loads(msgs[2]["content"])
            patch = assistant.get("patch", "")
        except (json.JSONDecodeError, KeyError):
            continue

        augmented = augment_traceback(traceback, error_type, patch, multiplier, rng)
        all_samples.extend(augmented)

    with open(output_path, "w") as f:
        for sample in all_samples:
            f.write(json.dumps(sample, ensure_ascii=False) + "\n")

    originals = len(samples)
    augmented_count = len(all_samples) - originals
    print(f"✓ Augmentation complete:")
    print(f"  Original samples:   {originals}")
    print(f"  Augmented samples:  {augmented_count}")
    print(f"  Total:              {len(all_samples)}")
    print(f"  Output:             {output_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="AutoFix AI training data augmentation")
    parser.add_argument("--input", help="Input JSONL training file")
    parser.add_argument("--output", help="Output augmented JSONL file")
    parser.add_argument("--multiplier", type=int, default=3, help="Augmentation factor")
    args = parser.parse_args()

    if args.input and args.output:
        augment_jsonl(args.input, args.output, args.multiplier)
    else:
        # Demo mode
        samples = augment_traceback(
            "Traceback:\n  File 'app.py'\nModuleNotFoundError: No module named 'sqlalchemy'",
            "ModuleNotFoundError", "pip install sqlalchemy", 3
        )
        print(f"Generated {len(samples)} augmented samples")
        for i, s in enumerate(samples, 1):
            tb = re.search(r"```\n(.*?)\n```", s["messages"][1]["content"], re.DOTALL)
            print(f"\n  Variant {i}: {tb.group(1)[:100] if tb else 'N/A'}")
