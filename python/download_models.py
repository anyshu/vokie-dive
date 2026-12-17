import json
import os
from pathlib import Path
from huggingface_hub import snapshot_download

ROOT_DIR = Path(__file__).resolve().parent.parent
MODELS_JSON = ROOT_DIR / ".models.json"

JEV_REPO = "FunAudioLLM/Qwen-Audio-3.1-Jev-Tiny"
JEV_REV = "63057b786f90c0faf5a98ffaa285e05c9bb76a5d"
VLM_REPO = "mlx-community/Qwen3-VL-4B-Instruct-4bit"


def download_with_fallback(repo_id: str, revision: str | None = None) -> str:
    endpoints = [None, "https://hf-mirror.com"]
    last_err = None
    for ep in endpoints:
        try:
            if ep:
                os.environ["HF_ENDPOINT"] = ep
                print(f"[download] Trying mirror {ep} for {repo_id}...")
            else:
                os.environ.pop("HF_ENDPOINT", None)
                print(f"[download] Downloading {repo_id} (rev={revision or 'main'}) from huggingface.co...")
            path = snapshot_download(repo_id=repo_id, revision=revision)
            print(f"[download] OK: {repo_id} -> {path}")
            return path
        except Exception as exc:
            print(f"[download] Failed with endpoint={ep}: {exc}")
            last_err = exc
    raise RuntimeError(f"Failed to download {repo_id}: {last_err}")


def main() -> None:
    jev_path = download_with_fallback(JEV_REPO, revision=JEV_REV)
    vlm_path = download_with_fallback(VLM_REPO)
    data = {
        "jev_tiny": jev_path,
        "vlm": vlm_path,
    }
    MODELS_JSON.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[download] Saved model paths to {MODELS_JSON}")


if __name__ == "__main__":
    main()
