"""Low VRAM text chat with a Qwen2.5 0.5B Discord QLoRA adapter."""
from __future__ import annotations

import argparse
import json
from collections import deque
from pathlib import Path
from .prepare_dataset import SYSTEM, format_context, scrub


def main():
    ap = argparse.ArgumentParser(description="Chat locally with the trained Discord AI")
    ap.add_argument("--adapter", type=Path, default=Path("models/discord-3050"))
    ap.add_argument("--model", help="Base model override")
    ap.add_argument("--max-new-tokens", type=int, default=80)
    ap.add_argument("--max-input-tokens", type=int, default=256)
    ap.add_argument("--temperature", type=float, default=0.8)
    args = ap.parse_args()
    if args.temperature <= 0 or args.max_new_tokens < 1 or args.max_input_tokens < 32:
        ap.error("Invalid generation arguments")

    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

    if not torch.cuda.is_available():
        raise SystemExit("CUDA GPU is required for this 4-bit launcher")
    meta = args.adapter / "base_model.json"
    model_id = args.model or (json.loads(meta.read_text(encoding="utf-8"))["model"] if meta.is_file() else None)
    if not model_id:
        ap.error("Specify --model; adapter metadata not found")
    dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    tokenizer = AutoTokenizer.from_pretrained(str(args.adapter), use_fast=True)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token
    base = AutoModelForCausalLM.from_pretrained(
        model_id, low_cpu_mem_usage=True,
        quantization_config=BitsAndBytesConfig(
            load_in_4bit=True, bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=dtype),
        device_map={"": torch.cuda.current_device()}, dtype=dtype, attn_implementation="sdpa",
    )
    model = PeftModel.from_pretrained(base, str(args.adapter))
    model.eval()
    history: deque[dict] = deque(maxlen=5)
    print("Ready. /reset clears the conversation; /exit quits. Replies are AI-generated.")
    while True:
        try:
            user_text = input("You: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if user_text == "/exit":
            break
        if user_text == "/reset":
            history.clear()
            continue
        if not user_text:
            continue
        history.append({"author_id": "human", "text": scrub(user_text)})
        prompt = [{"role": "system", "content": SYSTEM},
                  {"role": "user", "content": format_context(list(history))}]
        input_ids = tokenizer.apply_chat_template(prompt, tokenize=True, add_generation_prompt=True,
                                                  return_tensors="pt")[:, -args.max_input_tokens:].to(model.device)
        with torch.inference_mode():
            generated = model.generate(
                input_ids=input_ids, attention_mask=torch.ones_like(input_ids),
                do_sample=True, temperature=args.temperature, top_p=0.9,
                max_new_tokens=args.max_new_tokens,
                pad_token_id=tokenizer.eos_token_id,
                eos_token_id=tokenizer.eos_token_id,
                use_cache=True,
            )
        answer = tokenizer.decode(generated[0, input_ids.shape[-1]:], skip_special_tokens=True).strip()
        print("AI:", answer)
        if answer:
            history.append({"author_id": "ai", "text": scrub(answer)})


if __name__ == "__main__":
    main()

