"""Build a Google Colab training bundle (dataset + notebook + zip) from the catalog.

Output folder ``data/colab_exports/<run>/`` contains::

    train.jsonl  validation.jsonl  manifest.json
    <run>_bundle.zip           (upload this to Colab if you are not using Drive)
    train_<run>.ipynb          (open in Colab, Runtime > Run all)

If ``drive_dir`` points at a Google Drive Desktop sync folder the same files are
copied to ``<drive_dir>/<run>/`` so the notebook can read them from Drive and keep
checkpoints across Colab disconnects.
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..pipeline.prepare_dataset import SYSTEM, build_dataset_from_catalog
from ..storage import db as catalog

PRESETS: dict[str, dict] = {
    "colab_t4": {"label": "Colab Free T4 (15 GB)", "batch_size": 2, "grad_accum": 8, "max_length": 384, "lora_r": 16,
                 "models": ["Qwen/Qwen2.5-0.5B-Instruct", "Qwen/Qwen2.5-1.5B-Instruct", "Qwen/Qwen2.5-3B-Instruct"]},
    "colab_l4": {"label": "Colab Pro L4 (24 GB)", "batch_size": 4, "grad_accum": 4, "max_length": 512, "lora_r": 16,
                 "models": ["Qwen/Qwen2.5-1.5B-Instruct", "Qwen/Qwen2.5-3B-Instruct", "Qwen/Qwen2.5-7B-Instruct"]},
    "colab_a100": {"label": "Colab Pro A100 (40/80 GB)", "batch_size": 8, "grad_accum": 2, "max_length": 512,
                   "lora_r": 32, "models": ["Qwen/Qwen2.5-3B-Instruct", "Qwen/Qwen2.5-7B-Instruct"]},
}
DEFAULT_MODEL = {"colab_t4": "Qwen/Qwen2.5-1.5B-Instruct", "colab_l4": "Qwen/Qwen2.5-3B-Instruct",
                 "colab_a100": "Qwen/Qwen2.5-7B-Instruct"}


def sanitize_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", name or "").strip("_")[:60] or "discord_run"


def _lines(text: str) -> list[str]:
    return text.strip("\n").splitlines(keepends=True)


def _md(text: str) -> dict:
    return {"cell_type": "markdown", "metadata": {}, "source": _lines(text)}


def _code(text: str) -> dict:
    return {"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [], "source": _lines(text)}


CELL_ENV = '''
import subprocess
print(subprocess.run(["nvidia-smi"], capture_output=True, text=True).stdout)
import torch
assert torch.cuda.is_available(), "No GPU: Runtime > Change runtime type > choose a GPU, then re-run."
print("GPU:", torch.cuda.get_device_name(0), "| bf16 supported:", torch.cuda.is_bf16_supported())
print("VRAM: %.1f GiB" % (torch.cuda.get_device_properties(0).total_memory / 1024**3))
'''

CELL_INSTALL = '''
import subprocess, sys
subprocess.check_call([sys.executable, "-m", "pip", "install", "-q",
                       "transformers>=4.51,<5", "peft>=0.17,<1", "accelerate>=1.7,<2",
                       "bitsandbytes>=0.46,<1", "safetensors>=0.5"])
print("dependencies ready")
'''

CELL_DATA = '''
# "drive": read the bundle from Google Drive (best: checkpoints survive disconnects)
# "upload": upload the <run>_bundle.zip file (or train.jsonl) from your computer
TRANSFER_MODE = __TRANSFER_MODE__
RUN_NAME = __RUN__
DRIVE_SUBDIR = __DRIVE_SUBDIR__

import os, zipfile
if TRANSFER_MODE == "drive":
    from google.colab import drive
    drive.mount("/content/drive")
    DATA_DIR = f"/content/drive/MyDrive/{DRIVE_SUBDIR}/{RUN_NAME}"
    OUT_DIR = DATA_DIR + "/checkpoints"
else:
    from google.colab import files
    os.makedirs("/content/dataset", exist_ok=True)
    for name in files.upload():
        if name.endswith(".zip"):
            zipfile.ZipFile(name).extractall("/content/dataset")
        else:
            os.replace(name, "/content/dataset/" + name)
    DATA_DIR = "/content/dataset"
    OUT_DIR = "/content/out"
os.makedirs(OUT_DIR, exist_ok=True)
TRAIN_FILE = DATA_DIR + "/train.jsonl"
assert os.path.exists(TRAIN_FILE), "train.jsonl not found in " + DATA_DIR
print("data:", DATA_DIR)
'''

CELL_PREVIEW = '''
import json
def count_lines(path):
    with open(path, "rb") as fh:
        return sum(1 for line in fh if line.strip())
print("train rows:", count_lines(TRAIN_FILE))
VAL_FILE = DATA_DIR + "/validation.jsonl"
print("validation rows:", count_lines(VAL_FILE) if os.path.exists(VAL_FILE) else 0)
with open(TRAIN_FILE, encoding="utf-8") as fh:
    for _ in range(3):
        row = json.loads(fh.readline())
        print("---\\n" + row["prompt"][1]["content"] + "\\n=> " + row["completion"][0]["content"])
'''

CELL_TRAIN = '''
import json, math, random
import torch
from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
from transformers import (AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig, Trainer, TrainingArguments)
from transformers.trainer_utils import get_last_checkpoint

MODEL_ID = __MODEL_ID__
MAX_LENGTH = __MAX_LENGTH__
BATCH_SIZE = __BATCH_SIZE__
GRAD_ACCUM = __GRAD_ACCUM__
LORA_R = __LORA_R__
EPOCHS = __EPOCHS__
LEARNING_RATE = 2e-4

use_bf16 = torch.cuda.is_bf16_supported()
dtype = torch.bfloat16 if use_bf16 else torch.float16
tokenizer = AutoTokenizer.from_pretrained(MODEL_ID, use_fast=True)
if tokenizer.pad_token is None:
    tokenizer.pad_token = tokenizer.eos_token
tokenizer.padding_side = "right"


def encode_pair(row):
    """Loss only on the assistant completion; context tokens are masked with -100."""
    prompt, completion = row["prompt"], row["completion"]
    prefix = tokenizer.apply_chat_template(prompt, tokenize=True, add_generation_prompt=True)
    full = tokenizer.apply_chat_template(prompt + completion, tokenize=True, add_generation_prompt=False)
    if hasattr(prefix, "input_ids"):
        prefix, full = prefix["input_ids"], full["input_ids"]
    if full[:len(prefix)] != prefix:
        raise ValueError("Chat template prefix mismatch; use a Qwen2.5 instruct model")
    answer = full[len(prefix):][:MAX_LENGTH - 48]
    if not answer:
        return None
    prefix = prefix[-(MAX_LENGTH - len(answer)):]
    if len(prefix) < 4:
        return None
    return {"input_ids": prefix + answer, "attention_mask": [1] * (len(prefix) + len(answer)),
            "labels": [-100] * len(prefix) + answer}


class PairDataset(torch.utils.data.Dataset):
    def __init__(self, path):
        with open(path, encoding="utf-8") as fh:
            self.lines = [line for line in fh if line.strip()]
    def __len__(self):
        return len(self.lines)
    def __getitem__(self, index):
        for step in range(50):  # skip the rare unusable row
            sample = encode_pair(json.loads(self.lines[(index + step) % len(self.lines)]))
            if sample:
                return sample
        raise RuntimeError("Too many unusable rows in a row")


def collate(examples):
    width = max(len(e["input_ids"]) for e in examples)
    pad = tokenizer.pad_token_id
    return {
        "input_ids": torch.tensor([e["input_ids"] + [pad] * (width - len(e["input_ids"])) for e in examples]),
        "attention_mask": torch.tensor([e["attention_mask"] + [0] * (width - len(e["attention_mask"])) for e in examples]),
        "labels": torch.tensor([e["labels"] + [-100] * (width - len(e["labels"])) for e in examples]),
    }


model = AutoModelForCausalLM.from_pretrained(
    MODEL_ID, low_cpu_mem_usage=True, torch_dtype=dtype, device_map={"": 0},
    quantization_config=BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                           bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=dtype))
model.config.use_cache = False
model = prepare_model_for_kbit_training(model, use_gradient_checkpointing=True,
                                        gradient_checkpointing_kwargs={"use_reentrant": False})
model = get_peft_model(model, LoraConfig(
    r=LORA_R, lora_alpha=2 * LORA_R, lora_dropout=0.05, bias="none", task_type="CAUSAL_LM",
    target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"]))
model.print_trainable_parameters()

dataset = PairDataset(TRAIN_FILE)
print("training rows:", len(dataset))
trainer = Trainer(
    model=model, train_dataset=dataset, data_collator=collate,
    args=TrainingArguments(
        output_dir=OUT_DIR, num_train_epochs=EPOCHS, per_device_train_batch_size=BATCH_SIZE,
        gradient_accumulation_steps=GRAD_ACCUM, learning_rate=LEARNING_RATE, warmup_ratio=0.03,
        lr_scheduler_type="cosine", optim="paged_adamw_8bit", gradient_checkpointing=True,
        gradient_checkpointing_kwargs={"use_reentrant": False}, fp16=not use_bf16, bf16=use_bf16,
        save_strategy="steps", save_steps=200, save_total_limit=2, logging_steps=10,
        report_to="none", remove_unused_columns=False, dataloader_num_workers=2, seed=42))
last_checkpoint = get_last_checkpoint(OUT_DIR) if os.path.isdir(OUT_DIR) else None
if last_checkpoint:
    print("resuming from", last_checkpoint)
trainer.train(resume_from_checkpoint=last_checkpoint)
print("training finished")
'''

CELL_TEST = '''
SYSTEM_PROMPT = __SYSTEM__
model.config.use_cache = True
model.eval()

def reply(message, max_new_tokens=80):
    content = "Conversation:\\n[Member 1]: " + message + "\\n\\nWrite a natural reply (text only):"
    chat = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": content}]
    ids = tokenizer.apply_chat_template(chat, tokenize=True, add_generation_prompt=True, return_tensors="pt")
    if hasattr(ids, "input_ids"):
        ids = ids["input_ids"]
    ids = ids.to(model.device)
    with torch.inference_mode():
        out = model.generate(input_ids=ids, attention_mask=torch.ones_like(ids), do_sample=True,
                             temperature=0.8, top_p=0.9, max_new_tokens=max_new_tokens,
                             pad_token_id=tokenizer.eos_token_id)
    return tokenizer.decode(out[0, ids.shape[-1]:], skip_special_tokens=True).strip()

for sample in ["anyone playing tonight?", "what do you think about that?", "good morning"]:
    print(sample, "->", reply(sample))
'''

CELL_PACKAGE = '''
import shutil
ADAPTER_DIR = "/content/adapter_" + RUN_NAME
trainer.save_model(ADAPTER_DIR)
tokenizer.save_pretrained(ADAPTER_DIR)
with open(ADAPTER_DIR + "/base_model.json", "w", encoding="utf-8") as fh:
    json.dump({"model": MODEL_ID}, fh, indent=2)
archive = shutil.make_archive("/content/adapter_" + RUN_NAME, "zip", ADAPTER_DIR)
print("adapter zip:", archive)
if TRANSFER_MODE == "drive":
    shutil.copy(archive, DATA_DIR + "/")
    print("also saved to Drive:", DATA_DIR)
from google.colab import files
files.download(archive)
# Locally: unzip into  models/__RUN__/  then run:  python -m discord_ai_trainer.pipeline.chat --adapter models/__RUN__
'''


def build_notebook(run: str, manifest: dict, transfer_mode: str, drive_subdir: str) -> dict:
    cfg = manifest["training"]

    def fill(template: str, **values) -> str:
        text = template.strip("\n")
        for key, value in values.items():
            text = text.replace(f"__{key}__", json.dumps(value))
        return text.replace("__RUN__", run)

    cells = [
        _md(f"# Discord AI trainer: `{run}`\n\n"
            f"- **Model:** `{cfg['model_id']}`  |  **GPU preset:** {cfg['gpu_label']}\n"
            f"- **Pairs:** {manifest['stats']['train']:,} train / {manifest['stats']['validation']:,} validation "
            f"({manifest['config'].get('mode', 'hybrid')} mode)\n"
            f"- **Created:** {manifest['created_at']}\n\n"
            "Run all cells (Runtime > Run all). In `drive` mode the dataset is read from Google Drive and "
            "checkpoints are saved there, so a disconnect can be resumed by running the notebook again. "
            "Only train on chats you have permission to use."),
        _md("## 1. GPU check"), _code(CELL_ENV),
        _md("## 2. Install dependencies"), _code(CELL_INSTALL),
        _md("## 3. Load dataset"),
        _code(fill(CELL_DATA, TRANSFER_MODE=transfer_mode, RUN=run, DRIVE_SUBDIR=drive_subdir)),
        _md("## 4. Dataset preview"), _code(CELL_PREVIEW),
        _md("## 5. Train (QLoRA, completion-only loss)"),
        _code(fill(CELL_TRAIN, MODEL_ID=cfg["model_id"], MAX_LENGTH=cfg["max_length"], BATCH_SIZE=cfg["batch_size"],
                   GRAD_ACCUM=cfg["grad_accum"], LORA_R=cfg["lora_r"], EPOCHS=cfg["epochs"])),
        _md("## 6. Try it"), _code(fill(CELL_TEST, SYSTEM=SYSTEM)),
        _md("## 7. Package and download the adapter"), _code(fill(CELL_PACKAGE)),
    ]
    return {"cells": cells, "nbformat": 4, "nbformat_minor": 5,
            "metadata": {"accelerator": "GPU", "colab": {"provenance": [], "gpuType": "T4"},
                         "kernelspec": {"display_name": "Python 3", "name": "python3"},
                         "language_info": {"name": "python"}}}


def export_for_colab(conn: sqlite3.Connection, config: dict, base_dir: Path,
                     progress: Callable[[str], None] | None = None) -> dict:
    """Build the bundle described by ``config`` and record it in the catalog."""
    say = progress or (lambda _m: None)
    preset_key = config.get("gpu_preset") or "colab_t4"
    if preset_key not in PRESETS:
        raise ValueError(f"Unknown gpu_preset {preset_key!r}; choose from {sorted(PRESETS)}")
    preset = PRESETS[preset_key]
    model_id = config.get("model_id") or DEFAULT_MODEL[preset_key]
    transfer_mode = config.get("transfer_mode", "drive")
    if transfer_mode not in ("drive", "upload"):
        raise ValueError("transfer_mode must be 'drive' or 'upload'")
    drive_subdir = config.get("drive_subdir") or "discord_ai_trainer"

    base_dir = Path(base_dir)
    run = sanitize_name(config.get("name") or "discord_run")
    out_dir, n = base_dir / run, 2
    while out_dir.exists():
        out_dir, run, n = base_dir / f"{sanitize_name(config.get('name') or 'discord_run')}_{n}", \
            f"{sanitize_name(config.get('name') or 'discord_run')}_{n}", n + 1

    say("Building training pairs from the catalog")
    pair_cfg = {k: v for k, v in config.items() if k not in ("name", "gpu_preset", "model_id", "transfer_mode",
                                                              "drive_dir", "drive_subdir", "epochs")}
    stats = build_dataset_from_catalog(conn, out_dir, pair_cfg)
    if stats["train"] == 0:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise ValueError("No training pairs were produced for this selection. Try mode 'hybrid', "
                         "a larger scope, or turn off 'starred only'.")

    training = {"model_id": model_id, "gpu_preset": preset_key, "gpu_label": preset["label"],
                "batch_size": preset["batch_size"], "grad_accum": preset["grad_accum"],
                "max_length": preset["max_length"], "lora_r": preset["lora_r"],
                "epochs": float(config.get("epochs") or 1.0)}
    manifest = {"run": run, "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "config": pair_cfg, "stats": stats, "training": training, "transfer_mode": transfer_mode}
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    say("Writing notebook")
    notebook = build_notebook(run, manifest, transfer_mode, drive_subdir)
    notebook_path = out_dir / f"train_{run}.ipynb"
    notebook_path.write_text(json.dumps(notebook, indent=1), encoding="utf-8")

    say("Zipping bundle")
    zip_path = out_dir / f"{run}_bundle.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name in ("train.jsonl", "validation.jsonl", "manifest.json"):
            bundle.write(out_dir / name, name)

    drive_target = None
    if config.get("drive_dir"):
        say("Copying to Google Drive folder")
        drive_target = Path(config["drive_dir"]) / run
        drive_target.mkdir(parents=True, exist_ok=True)
        for item in (*(out_dir / n for n in ("train.jsonl", "validation.jsonl", "manifest.json")),
                     zip_path, notebook_path):
            shutil.copy2(item, drive_target / item.name)

    export_id = catalog.record_export(
        conn, name=run, output_dir=str(out_dir), notebook_path=str(notebook_path), zip_path=str(zip_path),
        drive_dir=str(drive_target) if drive_target else None, mode=pair_cfg.get("mode", "hybrid"),
        model_id=model_id, gpu_preset=preset_key, train_count=stats["train"], val_count=stats["validation"],
        config_json=json.dumps(manifest))
    say("Done")
    return {"export_id": export_id, "run": run, "output_dir": str(out_dir), "notebook": str(notebook_path),
            "zip": str(zip_path), "drive_dir": str(drive_target) if drive_target else None, "stats": stats,
            "training": training}
