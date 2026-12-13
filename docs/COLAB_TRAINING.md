# Google Colab Training Guide

The GUI (and Antigravity MCP server) can package any subset of your scraped chats — specific channels, a curated **SET** (collection), tagged messages, starred highlights, date windows, or a single target user's reply style — into a ready-to-run Google Colab training bundle.

---

## Step 1: Curate & Export a Bundle

### From the Local GUI
1. Launch the GUI (`launch_gui.bat`).
2. Clean up your data first (optional):
   - Click `EX` on noisy channels or bot accounts in the left rail to exclude them from training.
   - Select specific messages to star, tag, exclude, or group into a named **SET**.
3. Narrow the scope in the left rail (check one or more **CHATS**, pick a **SET** or **TAG**, or focus a **USER**).
4. Click **TRAIN IN COLAB** in the top bar.
5. Configure the run:
   - **RUN NAME:** e.g. `general_qwen15b`.
   - **PAIRING:** `hybrid` (recommended), `reply` (strict replies only), or `adjacent`.
   - **TARGET USER:** If a user is focused, check this to train the assistant strictly on that user's replies (while still using other participants in the prompt context).
   - **GPU & BASE MODEL:** Pick a preset matching your Colab runtime.
   - **DATA TRANSFER:**
     - **GOOGLE DRIVE (recommended):** Enter your local Google Drive Desktop sync path (for example `G:\My Drive\discord_ai_trainer`). The bundle and `.ipynb` are automatically copied to `<drive_dir>\<run_name>\`, and Colab saves checkpoints straight back to Drive so disconnects can resume cleanly.
     - **UPLOAD ZIP IN COLAB:** No Drive required — upload `<run_name>_bundle.zip` directly when prompted in Cell 3.
6. Click **BUILD NOTEBOOK + DATASET**.

Generated files in `data/colab_exports/<run_name>/`:
- `train.jsonl` & `validation.jsonl` — scrubbed, anonymized prompt/completion pairs.
- `manifest.json` — exact run metadata, scope, pair counts, and hyperparameters.
- `<run_name>_bundle.zip` — compact archive for direct Colab upload.
- `train_<run_name>.ipynb` — self-contained `nbformat` v4.5 Colab notebook.

---

## GPU & Model Presets

| Preset | Colab Runtime | Recommended Base Models | Batch × Grad Accum | Max Seq Len | LoRA Rank |
| --- | --- | --- | --- | --- | --- |
| `colab_t4` | Free T4 (15 GB) | `Qwen2.5-0.5B`, `1.5B` (default), `3B` | `2 × 8` (eff. 16) | `384` | `16` |
| `colab_l4` | Pro L4 (24 GB) | `Qwen2.5-1.5B`, `3B` (default), `7B` | `4 × 4` (eff. 16) | `512` | `16` |
| `colab_a100` | Pro A100 (40/80 GB) | `Qwen2.5-3B`, `7B` (default) | `8 × 2` (eff. 16) | `512` | `32` |

All presets use 4-bit NF4 QLoRA, `paged_adamw_8bit`, gradient checkpointing, cosine LR schedule (`2e-4`), and **completion-only loss masking** (prompt tokens receive label `-100`, so the model is trained strictly on generating the reply).

---

## Step 2: Run in Google Colab

1. Open [colab.research.google.com](https://colab.research.google.com/).
2. Open `train_<run_name>.ipynb`:
   - **If synced to Google Drive:** Click the **Google Drive** tab → navigate to `discord_ai_trainer/<run_name>/train_<run_name>.ipynb`.
   - **If uploading locally:** Click **Upload** → choose `data/colab_exports/<run_name>/train_<run_name>.ipynb`.
3. Verify GPU runtime: **Runtime → Change runtime type → T4 / L4 / A100 GPU**.
4. Click **Runtime → Run all**:
   - **Cell 1:** Verifies CUDA GPU and bf16/fp16 support.
   - **Cell 2:** Installs `transformers`, `peft`, `accelerate`, `bitsandbytes`, `safetensors`.
   - **Cell 3:** Mounts Google Drive (or prompts you to upload `<run_name>_bundle.zip`).
   - **Cell 4:** Prints train/validation row counts and previews 3 scrubbed conversations.
   - **Cell 5:** Runs QLoRA training (automatically resuming from the latest checkpoint in `checkpoints/` if re-run after a disconnect).
   - **Cell 6:** Tests live replies right inside Colab.
   - **Cell 7:** Packages the adapter + tokenizer + `base_model.json` into `adapter_<run_name>.zip`, saves a copy to Drive (if enabled), and downloads it to your PC.

---

## Step 3: Use the Trained Adapter Locally

1. Unzip `adapter_<run_name>.zip` into:
   ```text
   models\<run_name>\
   ```
2. Start a local chat session:
   ```powershell
   .\.venv\Scripts\python.exe -m discord_ai_trainer.pipeline.chat --adapter models\<run_name>
   ```
   `chat.py` automatically reads `base_model.json` inside the adapter folder to load the matching `Qwen2.5` base model in 4-bit NF4 precision.
