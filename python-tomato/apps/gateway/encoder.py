"""Turns a sentence into a vector, on this machine's CPU. Similar meanings give close vectors."""

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

import numpy as np
import onnxruntime
from tokenizers import Tokenizer

from apps.gateway.encoder_files import FILES, REPOSITORY, REVISION, is_intact

log = logging.getLogger(__name__)
ENCODER_VERSION = f"{REPOSITORY}@{REVISION}"


class SentenceEncoder:
    """Mean pooling and scaling to length 1, as the model's own page describes."""

    def __init__(self, folder: Path) -> None:
        for name, digest in FILES.items():
            if not is_intact(folder / Path(name).name, digest):
                raise FileNotFoundError(f"{name} is missing or damaged in the encoder folder")
        tokenizer = Tokenizer.from_file(folder / "tokenizer.json")
        tokenizer.padding = tokenizer.truncation = None
        self._tokenizer = tokenizer.compile()
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = 1  # the thread pool below decides how much runs at once
        self._session = onnxruntime.InferenceSession(
            folder / "model.onnx", options, providers=["CPUExecutionProvider"]
        )

    def encode(self, text: str) -> list[float]:
        # Text that looks like one of the model's own markers, such as [SEP], stays plain text.
        encoding = self._tokenizer.encode(text, encode_special_tokens=True)
        ids = np.array([encoding.ids], dtype=np.int64)
        inputs = {
            "input_ids": ids,
            "attention_mask": np.ones_like(ids),
            "token_type_ids": np.zeros_like(ids),
        }
        vector = self._session.run(None, inputs)[0][0].mean(axis=0)
        return [float(value) for value in vector / np.linalg.norm(vector)]


@lru_cache(maxsize=1)
def load_encoder(folder: Path) -> SentenceEncoder:
    encoder = SentenceEncoder(folder)
    encoder.encode("The first call is slower, so it happens here.")
    return encoder


class EncoderPool:
    """Loads in the background, so the gateway serves at once. A few threads bound the CPU used."""

    def __init__(self, folder: Path, threads: int) -> None:
        self._folder = folder
        self._threads = ThreadPoolExecutor(threads, thread_name_prefix="encoder")
        self._encoder: SentenceEncoder | None = None
        self.not_ready: str | None = "warming_up"

    async def warm_up(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            self._encoder = await loop.run_in_executor(self._threads, load_encoder, self._folder)
        except Exception:  # whatever is wrong, requests must still work without the cache
            self.not_ready = "encoder_unavailable"
            log.exception("encoder_unavailable. scripts/setup.ps1 downloads it")
            return
        self.not_ready = None
        log.info("encoder_ready version=%s", ENCODER_VERSION)

    async def encode(self, text: str) -> list[float]:
        if self._encoder is None:
            raise RuntimeError("the encoder is not ready")
        loop = asyncio.get_running_loop()
        # Giving up on this also removes it from the queue, unless it has already started.
        return await loop.run_in_executor(self._threads, self._encoder.encode, text)

    def close(self) -> None:
        self._threads.shutdown(wait=False, cancel_futures=True)
