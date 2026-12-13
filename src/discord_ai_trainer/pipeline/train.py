"""6 GB VRAM / 8 GB RAM QLoRA trainer with streaming, completion-only loss.

No Arrow cache, no full JSONL load, no preprocessing worker processes.
The dataset is read incrementally, and is restarted when --steps exceeds its size.
"""
from __future__ import annotations

import argparse
import json
import math
import random
from pathlib import Path


def count_examples(path: Path) -> int:
    with path.open("rb") as handle:
        return sum(1 for line in handle if line.strip())


def iter_shuffled_jsonl(path: Path, shuffle_buffer: int, seed: int):
    """Small bounded buffer randomizes training examples without loading the dataset."""
    rng = random.Random(seed)
    with path.open("r", encoding="utf-8") as file:
        buf: list[dict] = []
        for line in file:
            if not line.strip():
                continue
            item = json.loads(line)
            if len(buf) < shuffle_buffer:
                buf.append(item)
                continue
            pos = rng.randrange(len(buf))
            yield buf[pos]
            buf[pos] = item
        rng.shuffle(buf)
        yield from buf


def encode_pair(tokenizer, row: dict, max_length: int) -> dict | None:
    """Only assistant completion tokens get non-ignored labels.

    Qwen2.5 chat-template boundaries are checked rather than guessed so context
    tokens never accidentally receive target loss. Truncate context from left.
    """
    prompt = row["prompt"]
    completion = row["completion"]
    prefix = tokenizer.apply_chat_template(prompt, tokenize=True, add_generation_prompt=True)
    full = tokenizer.apply_chat_template(prompt + completion, tokenize=True, add_generation_prompt=False)
    if full[:len(prefix)] != prefix:
        raise ValueError("Chat template prefix mismatch; use a supported Qwen2.5 instruct tokenizer")
    answer_ids = full[len(prefix):]
    if not answer_ids:
        return None
    # Keep at least some of the prompt, even when someone posted an extremely long reply.
    answer_ids = answer_ids[:max_length - 48]
    prefix = prefix[-(max_length - len(answer_ids)):]
    if len(prefix) < 4:
        return None
    return {"input_ids": prefix + answer_ids,
            "attention_mask": [1] * (len(prefix) + len(answer_ids)),
            "labels": [-100] * len(prefix) + answer_ids}


class StreamingPairs:
    """Wrapped at runtime into torch.utils.data.IterableDataset for lazy imports."""
    def __init__(self, path: Path, tokenizer, max_length: int, buffer_size: int):
        self.path = path
        self.tokenizer = tokenizer
        self.max_length = max_length
        self.buffer_size = buffer_size

    def __iter__(self):
        pass_number = 0
        while True:
            produced = 0
            for row in iter_shuffled_jsonl(self.path, self.buffer_size, 42 + pass_number):
                sample = encode_pair(self.tokenizer, row, self.max_length)
                if sample:
                    produced += 1
                    yield sample
            if not produced:
                raise RuntimeError("No valid tokenized examples in dataset")
            pass_number += 1


class DynamicCollator:
    def __init__(self, pad_id: int):
        self.pad_id = pad_id

    def __call__(self, examples):
        import torch
        width = max(len(e["input_ids"]) for e in examples)
        return {
            "input_ids": torch.tensor([e["input_ids"] + [self.pad_id] * (width - len(e["input_ids"])) for e in examples], dtype=torch.long),
            "attention_mask": torch.tensor([e["attention_mask"] + [0] * (width - len(e["attention_mask"])) for e in examples], dtype=torch.long),
            "labels": torch.tensor([e["labels"] + [-100] * (width - len(e["labels"])) for e in examples], dtype=torch.long),
        }


def main():
    ap = argparse.ArgumentParser(description="QLoRA: RTX 3050 6GB/8GB RAM presets")
    ap.add_argument("--data", type=Path, required=True, help="Folder with train.jsonl")
    ap.add_argument("--output", type=Path, default=Path("models/discord-3050"))
    ap.add_argument("--model", default="Qwen/Qwen2.5-0.5B-Instruct")
    ap.add_argument("--steps", type=int, default=300, help="Optimizer steps (default 300 for a short experiment)")
    ap.add_argument("--epochs", type=float, help="Optional estimated passes over training data; overrides --steps")
    ap.add_argument("--batch-size", type=int, default=1)
    ap.add_argument("--grad-accum", type=int, default=8)
    ap.add_argument("--max-length", type=int, default=256)
    ap.add_argument("--lora-r", type=int, default=8)
    ap.add_argument("--shuffle-buffer", type=int, default=64)
    ap.add_argument("--learning-rate", type=float, default=2e-4)
    ap.add_argument("--save-steps", type=int, default=200)
    ap.add_argument("--resume", type=Path, help="Resume from a checkpoint-NNN folder")
    args = ap.parse_args()
    data_file = args.data / "train.jsonl"
    if not data_file.is_file() or data_file.stat().st_size == 0:
        ap.error("Missing or empty train.jsonl: run prepare_dataset.py first")
    if (args.steps <= 0 or args.batch_size < 1 or args.grad_accum < 1 or args.max_length < 96
            or args.lora_r < 1 or args.shuffle_buffer < 1 or (args.epochs is not None and args.epochs <= 0)):
        ap.error("Invalid steps, batch, accumulation, length, LoRA rank, buffer or epochs")
    if args.epochs is not None:
        total = count_examples(data_file)  # streaming count, no records kept in memory
        args.steps = max(1, math.ceil(total * args.epochs / (args.batch_size * args.grad_accum)))
        print(f"{total:,} examples x {args.epochs} passes -> approximately {args.steps:,} optimizer steps")

    import torch
    from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
    from transformers import (AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig,
                              Trainer, TrainingArguments)
    from torch.utils.data import IterableDataset

    if not torch.cuda.is_available():
        raise SystemExit("Requires an NVIDIA GPU and CUDA-enabled PyTorch. Check torch.cuda.is_available().")
    print(f"GPU: {torch.cuda.get_device_name()} | VRAM {torch.cuda.get_device_properties(0).total_memory / 1024**3:.1f} GiB")
    use_bf16 = torch.cuda.is_bf16_supported()
    dtype = torch.bfloat16 if use_bf16 else torch.float16
    tokenizer = AutoTokenizer.from_pretrained(args.model, use_fast=True)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token
    tokenizer.padding_side = "right"
    model = AutoModelForCausalLM.from_pretrained(
        args.model,
        low_cpu_mem_usage=True,
        quantization_config=BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True,
            bnb_4bit_compute_dtype=dtype,
        ),
        dtype=dtype,
        device_map={"": torch.cuda.current_device()},
        attn_implementation="sdpa",
    )
    model.config.use_cache = False
    model = prepare_model_for_kbit_training(
        model, use_gradient_checkpointing=True,
        gradient_checkpointing_kwargs={"use_reentrant": False},
    )
    model = get_peft_model(model, LoraConfig(
        r=args.lora_r, lora_alpha=2 * args.lora_r, lora_dropout=0.05,
        bias="none", target_modules=["q_proj", "k_proj", "v_proj", "o_proj"],
        task_type="CAUSAL_LM",
    ))
    model.print_trainable_parameters()

    class TorchStream(IterableDataset):
        def __iter__(self):
            return iter(StreamingPairs(data_file, tokenizer, args.max_length, args.shuffle_buffer))

    settings = TrainingArguments(
        output_dir=str(args.output),
        max_steps=args.steps,
        per_device_train_batch_size=args.batch_size,
        gradient_accumulation_steps=args.grad_accum,
        learning_rate=args.learning_rate,
        warmup_ratio=0.03,
        lr_scheduler_type="cosine",
        weight_decay=0.0,
        optim="paged_adamw_8bit",
        gradient_checkpointing=True,
        gradient_checkpointing_kwargs={"use_reentrant": False},
        fp16=not use_bf16,
        bf16=use_bf16,
        save_strategy="steps", save_steps=args.save_steps, save_total_limit=1,
        logging_steps=10,
        report_to="none",
        eval_strategy="no",  # no additional evaluation VRAM/RAM allocation
        dataloader_num_workers=0,
        dataloader_pin_memory=False,
        remove_unused_columns=False,
        seed=42,
    )
    trainer = Trainer(model=model, args=settings, train_dataset=TorchStream(),
                      data_collator=DynamicCollator(tokenizer.pad_token_id))
    print("Streaming training started: only the adapter weights are updated.", flush=True)
    # For long RTX 3050 jobs, write metadata even if interrupted before the final save.
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "base_model.json").write_text(json.dumps({"model": args.model}, indent=2), encoding="utf-8")
    trainer.train(resume_from_checkpoint=str(args.resume) if args.resume else None)
    args.output.mkdir(parents=True, exist_ok=True)
    trainer.save_model(str(args.output))
    tokenizer.save_pretrained(str(args.output))
    (args.output / "base_model.json").write_text(json.dumps({"model": args.model}, indent=2), encoding="utf-8")
    print(f"LoRA adapter saved to {args.output}")


if __name__ == "__main__":
    main()
