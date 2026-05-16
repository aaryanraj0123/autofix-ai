"""
AutoFix AI v5.0 — QLoRA Fine-tuning Script
Model: Qwen2.5-Coder-7B-Instruct via Unsloth (2× faster, 70% less VRAM)
Platform: Google Colab (T4 16GB) or Kaggle (2× T4, 30hr/week)
Cost: $0

Setup:
    pip install "unsloth[colab-new] @ git+https://github.com/unslothai/unsloth.git"
    pip install datasets trl

Dataset sources (all free):
    1. CommitPackFT-Instruct: chargoddard/commitpack-ft-instruct
    2. SWE-rebench: nebius/SWE-rebench
    3. BugsInPy: git clone https://github.com/soarsmu/BugsInPy
    4. Your own mined SO data (see scripts/dataset/)
"""
from __future__ import annotations
import json
import os
from pathlib import Path

# ── Install check ─────────────────────────────────────────────────────────────
try:
    from unsloth import FastLanguageModel
except ImportError:
    raise RuntimeError(
        "Install Unsloth first:\n"
        "  pip install 'unsloth[colab-new] @ git+https://github.com/unslothai/unsloth.git'"
    )

from datasets import Dataset, load_dataset, concatenate_datasets
import torch
from trl import SFTTrainer
from transformers import TrainingArguments

# ── Config ────────────────────────────────────────────────────────────────────
MODEL_NAME    = "unsloth/Qwen2.5-Coder-7B-Instruct-bnb-4bit"
MAX_SEQ_LEN   = 4096
LOAD_IN_4BIT  = True
LORA_RANK     = 16        # 16 is sweet spot for code tasks (vs 8 for text)
LORA_ALPHA    = 32        # 2× rank
LORA_DROPOUT  = 0.05
BATCH_SIZE    = 2
GRAD_ACCUM    = 8         # effective batch = 16
LR            = 2e-4
EPOCHS        = 3
OUTPUT_DIR    = "./autofix_qwen25_coder_7b"
PUSH_TO_HUB   = False     # set True + HF_TOKEN env var to upload
HF_REPO       = "your-username/autofix-repair-7b"  # change this

# ── Repair prompt template ────────────────────────────────────────────────────
SYSTEM_PROMPT = """You are AutoFix AI, an expert Python bug repair engine.
Analyze the error and generate a minimal, correct patch.
Respond with only a JSON object:
{"patch": "unified diff or code fix", "explanation": "one sentence", "confidence": 0.9}
Do NOT include markdown code blocks. Output JSON only."""


def format_sample(error_type: str, traceback: str, fix: str, explanation: str = "") -> dict:
    """Format a training sample in ShareGPT/ChatML format."""
    return {
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"## Error Type\n{error_type}\n\n## Traceback\n```\n{traceback[:2000]}\n```\n\nGenerate the repair JSON."},
            {"role": "assistant", "content": json.dumps({
                "patch": fix[:1500],
                "explanation": explanation or f"Fixed {error_type}",
                "confidence": 0.90,
            }, ensure_ascii=False)},
        ]
    }


def load_commitpackft(max_samples: int = 50_000) -> Dataset:
    """Load CommitPackFT-Instruct (Python fix commits)."""
    print("Loading CommitPackFT-Instruct...")
    ds = load_dataset("chargoddard/commitpack-ft-instruct", split="train", streaming=True)
    samples = []
    for row in ds:
        if len(samples) >= max_samples:
            break
        if row.get("lang", "") != "python":
            continue
        # Filter to fix/bug commits only
        msg = (row.get("instruction", "") + row.get("commit_message", "")).lower()
        if not any(k in msg for k in ("fix", "bug", "patch", "error", "resolve")):
            continue
        input_text = row.get("input", "")
        output_text = row.get("output", "")
        if not input_text or not output_text or len(output_text) < 20:
            continue
        samples.append(format_sample(
            "Python bug fix",
            input_text,
            output_text,
            msg[:100]
        ))
    print(f"  → {len(samples)} CommitPackFT samples")
    return Dataset.from_list(samples)


def load_swe_rebench(max_samples: int = 10_000) -> Dataset:
    """Load SWE-rebench Python tasks."""
    print("Loading SWE-rebench...")
    try:
        ds = load_dataset("nebius/SWE-rebench", split="train", streaming=True)
        samples = []
        for row in ds:
            if len(samples) >= max_samples:
                break
            problem = row.get("problem_statement", "")
            patch   = row.get("patch", "")
            if not problem or not patch or len(patch) < 50:
                continue
            samples.append(format_sample("SWE task", problem[:1000], patch, ""))
        print(f"  → {len(samples)} SWE-rebench samples")
        return Dataset.from_list(samples)
    except Exception as e:
        print(f"  WARNING: SWE-rebench load failed: {e}")
        return Dataset.from_list([])


def load_synthetic_patterns() -> Dataset:
    """Load AutoFix AI's own seed patterns (from seeds/seed_patterns.py)."""
    print("Loading AutoFix AI seed patterns...")
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent))
    try:
        from seeds.seed_patterns import SEED_PATTERNS
        samples = []
        for p in SEED_PATTERNS:
            # Create N variations per pattern by varying phrasing
            for variation in range(5):
                samples.append(format_sample(
                    p["error_type"],
                    f"Traceback (most recent call last):\n  ...\n{p['error_type']}: {p['error_message_template']}",
                    p["fix_code"],
                    p["fix_description"],
                ))
        print(f"  → {len(samples)} synthetic pattern samples")
        return Dataset.from_list(samples)
    except ImportError as e:
        print(f"  WARNING: seed_patterns import failed: {e}")
        return Dataset.from_list([])


def prepare_dataset() -> Dataset:
    """Combine all data sources."""
    datasets_to_combine = []

    # Source 1: CommitPackFT (biggest source)
    datasets_to_combine.append(load_commitpackft(50_000))

    # Source 2: SWE-rebench
    datasets_to_combine.append(load_swe_rebench(10_000))

    # Source 3: AutoFix AI seed patterns (high quality)
    datasets_to_combine.append(load_synthetic_patterns())

    combined = concatenate_datasets([d for d in datasets_to_combine if len(d) > 0])
    combined = combined.shuffle(seed=42)
    print(f"\nTotal training samples: {len(combined)}")
    return combined


def apply_chat_template(examples, tokenizer):
    """Convert messages to the model's chat format."""
    texts = []
    for msgs in examples["messages"]:
        text = tokenizer.apply_chat_template(
            msgs,
            tokenize=False,
            add_generation_prompt=False,
        )
        texts.append(text)
    return {"text": texts}


def train():
    """Main training loop."""
    print(f"Loading {MODEL_NAME}...")
    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=MODEL_NAME,
        max_seq_length=MAX_SEQ_LEN,
        dtype=None,          # auto-detect: bfloat16 on A100/H100, float16 on T4
        load_in_4bit=LOAD_IN_4BIT,
    )

    # Add LoRA adapters
    model = FastLanguageModel.get_peft_model(
        model,
        r=LORA_RANK,
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                        "gate_proj", "up_proj", "down_proj"],
        lora_alpha=LORA_ALPHA,
        lora_dropout=LORA_DROPOUT,
        bias="none",
        use_gradient_checkpointing="unsloth",  # 30% less VRAM
        random_state=42,
        use_rslora=True,    # Rank Stabilized LoRA — better convergence
    )
    model.print_trainable_parameters()

    # Load dataset
    dataset = prepare_dataset()

    # Apply chat template
    dataset = dataset.map(
        lambda ex: apply_chat_template(ex, tokenizer),
        batched=True,
        remove_columns=["messages"],
    )

    # Training arguments
    training_args = TrainingArguments(
        output_dir=OUTPUT_DIR,
        num_train_epochs=EPOCHS,
        per_device_train_batch_size=BATCH_SIZE,
        gradient_accumulation_steps=GRAD_ACCUM,
        warmup_ratio=0.05,
        learning_rate=LR,
        lr_scheduler_type="cosine",
        fp16=not torch.cuda.is_bf16_supported(),
        bf16=torch.cuda.is_bf16_supported(),
        optim="adamw_8bit",
        weight_decay=0.01,
        seed=42,
        save_strategy="epoch",
        logging_steps=50,
        report_to="none",  # change to "wandb" if you want logging
        dataloader_num_workers=0,
    )

    trainer = SFTTrainer(
        model=model,
        tokenizer=tokenizer,
        train_dataset=dataset,
        dataset_text_field="text",
        max_seq_length=MAX_SEQ_LEN,
        dataset_num_proc=2,
        packing=True,    # pack multiple short examples into one sequence
        args=training_args,
    )

    print("\n=== Starting training ===")
    stats = trainer.train()
    print(f"\n=== Training complete ===")
    print(f"  Loss: {stats.training_loss:.4f}")
    print(f"  Steps: {stats.global_step}")

    # Save GGUF for llama.cpp deployment (Q4_K_M = best quality/size)
    print("\nSaving model + GGUF...")
    model.save_pretrained_merged(OUTPUT_DIR, tokenizer, save_method="merged_16bit")
    model.save_pretrained_gguf(OUTPUT_DIR, tokenizer, quantization_method="q4_k_m")
    print(f"  Saved to {OUTPUT_DIR}/")
    print(f"  GGUF: {OUTPUT_DIR}/*.gguf")

    # Push to HuggingFace Hub
    if PUSH_TO_HUB and os.environ.get("HF_TOKEN"):
        model.push_to_hub_gguf(HF_REPO, tokenizer, quantization_method="q4_k_m",
                                token=os.environ["HF_TOKEN"])
        print(f"  Uploaded to https://huggingface.co/{HF_REPO}")

    return OUTPUT_DIR


def quick_test(model_path: str):
    """Quick inference test on a sample error."""
    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=model_path,
        max_seq_length=MAX_SEQ_LEN,
        load_in_4bit=True,
    )
    FastLanguageModel.for_inference(model)

    test_input = format_sample(
        "ModuleNotFoundError",
        "Traceback (most recent call last):\n  File 'app.py', line 1\n    import sqlalchemy\nModuleNotFoundError: No module named 'sqlalchemy'",
        "",
    )
    msgs = test_input["messages"][:-1]  # remove expected answer

    inputs = tokenizer.apply_chat_template(
        msgs, tokenize=True, add_generation_prompt=True, return_tensors="pt"
    ).to("cuda")

    outputs = model.generate(
        input_ids=inputs,
        max_new_tokens=256,
        temperature=0.1,
        do_sample=True,
    )
    response = tokenizer.decode(outputs[0][inputs.shape[1]:], skip_special_tokens=True)
    print("\n=== Test inference ===")
    print(response)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--test-only", action="store_true")
    parser.add_argument("--model-path", default=OUTPUT_DIR)
    args = parser.parse_args()

    if args.test_only:
        quick_test(args.model_path)
    else:
        path = train()
        quick_test(path)
