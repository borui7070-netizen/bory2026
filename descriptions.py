"""Chinese descriptions keyed by stable GitHub repository ID."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path


MODEL_URL = "https://argos-net.com/v1/translate-en_zh-1_9.argosmodel"
MODEL_SHA256 = "433e7c4f034d87fbe2353161e05f18646d7999452f801a4e1f0378522b9850ab"
ENGINE = "Argos en_zh 1.9 / CTranslate2 4.6.3"
HAN = re.compile(r"[\u3400-\u9fff]")
ENGLISH = set("""
a an the for and with that this from your into without using uses build building
built open source framework library tool toolkit collection software helps allows
provides manage generate development application applications learning language
models platform code data editor build create search deploy automate resources
""".split())


def _source_sentence(description):
    clean = " ".join(re.sub(r"https?://\S+", " ", description or "").split())
    # Recognize a Chinese sentence within a bilingual description. Kana and
    # Hangul distinguish Japanese/Korean text that also uses Han characters.
    parts = re.split(r"(?<=[。！？])|(?<=[.!?])\s+|\s+[|｜]\s+", clean)
    for part in parts:
        if re.search(r"[\u3040-\u30ff\uac00-\ud7af]", part):
            continue
        han = len(HAN.findall(part))
        if han >= 4 and han / max(1, len(part)) >= .20:
            return "zh", part.strip()
    first = next((part.strip() for part in parts if part.strip()), "")
    if not first:
        return "empty", ""
    words = set(re.findall(r"[A-Za-z]+", first.lower()))
    if (len(words & ENGLISH) >= 2 and not HAN.search(first)
            and sum(c.isascii() for c in first) / len(first) >= .88):
        return "en", first
    return "unknown", first


def _machine_worker(folder):
    """Bootstrap wheels into a temporary directory and translate *on this host*."""
    texts = json.load(sys.stdin)
    wheels = folder / "wheels"
    subprocess.run(
        [sys.executable, "-m", "pip", "--isolated", "--disable-pip-version-check",
         "install", "--target", str(wheels), "--only-binary=:all:", "--no-cache-dir",
         "--timeout", "20", "--retries", "1", "--index-url", "https://pypi.org/simple",
         "ctranslate2==4.6.3", "sentencepiece==0.2.1", "setuptools<81"],
        check=True, stdout=sys.stderr, timeout=240,
    )
    sys.path.insert(0, str(wheels))
    import ctranslate2
    import sentencepiece

    archive = folder / "model.zip"
    subprocess.run(
        ["curl", "--fail", "--silent", "--show-error", "--location", "--retry", "1",
         "--proto", "=https", "--proto-redir", "=https", "--max-time", "90",
         "--max-filesize", "70743021", "--output", str(archive), MODEL_URL],
        check=True,
    )
    with archive.open("rb") as local_file:
        digest = hashlib.sha256()
        while block := local_file.read(1024 * 1024):
            digest.update(block)
    if digest.hexdigest() != MODEL_SHA256:
        raise ValueError("Argos 模型 SHA-256 不匹配。")
    # Only open the fixed model and tokenizer assets, never archived programs.
    prefix = "translate-en_zh-1_9/"
    (folder / "model").mkdir()
    with zipfile.ZipFile(archive) as package:
        for name in ("sentencepiece.model", "model/config.json", "model/shared_vocabulary.json", "model/model.bin"):
            with package.open(prefix + name) as src, (folder / name).open("wb") as dest:
                shutil.copyfileobj(src, dest)
        metadata = json.loads(package.read(prefix + "metadata.json"))
    tokenizer = sentencepiece.SentencePieceProcessor(model_file=str(folder / "sentencepiece.model"))
    engine = ctranslate2.Translator(str(folder / "model"), device="cpu", compute_type="int8", intra_threads=2)
    target_prefix = metadata.get("target_prefix", "")
    results = {}
    for rid, text in texts.items():
        try:
            tokens = tokenizer.encode(text, out_type=str)
            result = engine.translate_batch([tokens], target_prefix=[[target_prefix]] if target_prefix else None,
                                            beam_size=4, replace_unknowns=True, length_penalty=.2)[0].hypotheses[0]
            if target_prefix and result[:1] == [target_prefix]:
                result = result[1:]
            translation = tokenizer.decode(result).replace("▁", " ").strip()
            if len(HAN.findall(translation)) >= 2:
                results[rid] = translation
        except (RuntimeError, ValueError, IndexError):
            continue
    print(json.dumps(results, ensure_ascii=False))


def _machine_translate(texts):
    # The child receives source text on stdin. Only wheel and model downloads
    # leave the host. It does not inherit any GitHub credential variables.
    allowed = ("HOME", "PATH", "TMPDIR", "LANG", "SYSTEMROOT", "HTTPS_PROXY", "HTTP_PROXY",
               "NO_PROXY", "https_proxy", "http_proxy", "no_proxy", "SSL_CERT_FILE")
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    with tempfile.TemporaryDirectory(prefix="top100-translation-") as tmp:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker", tmp],
            input=json.dumps(texts), capture_output=True, text=True, timeout=390, check=False, env=env,
        )
    if result.returncode:
        raise RuntimeError(f"离线翻译进程返回 {result.returncode}，请核对模型和 Python 轮包的可用性。")
    return json.loads(result.stdout)


def _remember(path, row):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as tmp:
        try:
            json.dump(row, tmp, ensure_ascii=False, indent=2)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def load_descriptions(root: Path, end: dict) -> dict[str, str]:
    root = Path(root)
    reviewed = {}
    catalog = root / "data" / "descriptions_zh.tsv"
    if catalog.exists():
        for line in catalog.read_text(encoding="utf-8-sig").splitlines():
            rid, _name, chinese = line.split("\t", 2)
            if rid in reviewed or not chinese.strip():
                raise ValueError(f"中文用途词表的 ID 重复或说明为空：{rid}")
            reviewed[rid] = chinese.strip()
    pending, cache = {}, {}
    for repo in end["repositories"][:100]:
        rid = str(repo["id"])
        if rid in reviewed:
            continue
        source = repo.get("description") or ""
        language, sentence = _source_sentence(source)
        if language == "zh":
            reviewed[rid] = "（仓库自述）" + sentence
        elif language == "empty":
            reviewed[rid] = "仓库未提供用途简介，待人工核实。"
        elif language == "unknown":
            reviewed[rid] = "仓库简介的语种或含义待人工核实。"
        else:
            digest = hashlib.sha256(source.encode()).hexdigest()
            path = root / "data" / "translations" / f"{rid}_{digest}.json"
            if path.is_file():
                try:
                    row = json.loads(path.read_text(encoding="utf-8"))
                    if (row["source_sha256"] == digest and row["repository_id"] == repo["id"]
                            and isinstance(row["translation"], str) and HAN.search(row["translation"])):
                        reviewed[rid] = "（机译）" + row["translation"]
                        continue
                except (OSError, ValueError, KeyError, TypeError):
                    print(f"已跳过仓库 {rid} 的无效机译缓存。", file=sys.stderr)
            reviewed[rid] = "仓库提供了英文简介，中文用途待核实。"
            cache[rid] = (path, digest)
            pending[rid] = sentence

    enabled = os.environ.get("TOP100_OFFLINE_TRANSLATE", "1" if os.environ.get("GITHUB_ACTIONS") == "true" else "0")
    if pending and enabled == "1":
        try:
            results = _machine_translate(pending)
        except (OSError, ValueError, subprocess.SubprocessError, RuntimeError) as exc:
            print(f"英文简介未取得机译结果：{exc}", file=sys.stderr)
            results = {}
        for rid, translated in results.items():
            if rid not in pending or not isinstance(translated, str) or not HAN.search(translated):
                continue
            path, digest = cache[rid]
            _remember(path, {"repository_id": int(rid), "source_sha256": digest,
                             "source_sentence": pending[rid], "translation": translated,
                             "engine": ENGINE, "model_sha256": MODEL_SHA256})
            reviewed[rid] = "（机译）" + translated
    return reviewed


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--worker":
    _machine_worker(Path(sys.argv[2]))
