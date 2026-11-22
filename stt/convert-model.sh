#!/bin/sh
# Converts a Whisper fine-tune from Hugging Face (Transformers format) into CTranslate2 for faster-whisper,
# under /models/ct2/<name>. Runs inside the stt container (make stt-convert MODEL=org/name):
#   docker compose run --rm --entrypoint sh stt /srv/convert-model.sh LocalDoc/azerbaijani-whisper-turbo
# then set STT_MODEL_AZ=/models/ct2/azerbaijani-whisper-turbo in .env and restart stt.
set -eu
MODEL="${1:?usage: convert-model.sh <huggingface repo id> [quantization]}"
QUANT="${2:-float16}"
OUT="/models/ct2/$(basename "$MODEL")"
export PATH="$HOME/.local/bin:$PATH"

# The converter needs Transformers + PyTorch (CPU build); installed per run, not baked into the image.
pip install --user --quiet --extra-index-url https://download.pytorch.org/whl/cpu "transformers[torch]>=4.40,<5"

# preprocessor_config.json carries the 128 mel bins of v3/turbo models; tokenizer.json keeps the fine-tune's tokenizer.
ct2-transformers-converter --model "$MODEL" --output_dir "$OUT" --force \
  --copy_files tokenizer.json preprocessor_config.json --quantization "$QUANT"
echo "→ $OUT ready. Set STT_MODEL_<LANG>=$OUT in .env and run: docker compose up -d stt"
