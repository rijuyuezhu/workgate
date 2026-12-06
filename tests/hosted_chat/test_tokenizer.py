"""Fixed Node o200k-base and exact original TypeScript chunk-loop vectors."""

import json
from pathlib import Path

import pytest

from workgate_chat.hosted_chat import tokenizer
from workgate_chat.hosted_chat.tokenizer import count_tokens

VECTORS = json.loads(
    (Path(__file__).parent / "fixtures/tokenizer_vectors.json").read_text(
        encoding="utf-8"
    )
)["vectors"]


@pytest.mark.parametrize("index", range(len(VECTORS)))
def test_js_o200k_base_token_parity(index):
    pytest.importorskip("tiktoken")
    case = VECTORS[index]
    assert count_tokens(case["text"]) == case["exact"]
    assert count_tokens(case["text"], exact=False) == case["bounded"]


def test_missing_tokenizer_falls_back_to_utf8_bytes(monkeypatch):
    def unavailable():
        raise ImportError("optional dependency unavailable")

    monkeypatch.setattr(tokenizer, "_encoding", unavailable)
    for case in VECTORS:
        text = case["text"]
        expected = len(text.encode("utf-8", "surrogatepass"))
        assert count_tokens(text) == expected
        assert count_tokens(text, exact=False) == expected
        assert expected >= case["exact"]


def test_corrupt_rank_data_is_rejected(monkeypatch):
    pytest.importorskip("tiktoken")
    tokenizer._encoding.cache_clear()
    monkeypatch.setattr(tokenizer, "_HASH", "bad")
    try:
        with pytest.raises(ValueError, match="integrity validation"):
            count_tokens("hello")
    finally:
        tokenizer._encoding.cache_clear()


def test_offline_tokenizer_never_downloads_and_parity(monkeypatch, tmp_path):
    import gzip

    tiktoken = pytest.importorskip("tiktoken")
    import tiktoken_ext.openai_public as upstream
    from tiktoken.load import load_tiktoken_bpe

    # Exercise the independent upstream constructor with the official bundled
    # ranks, including its integrity check, without requiring external DNS.
    source = (
        Path(tokenizer.__file__).parent / "encodings" / "o200k_base.tiktoken.gz"
    )
    ranks = tmp_path / "o200k_base.tiktoken"
    ranks.write_bytes(gzip.decompress(source.read_bytes()))

    def local_reference(path, *args, **kwargs):
        assert path.endswith("/o200k_base.tiktoken")
        return load_tiktoken_bpe(str(ranks), *args, **kwargs)

    monkeypatch.setattr(upstream, "load_tiktoken_bpe", local_reference)
    reference = tiktoken.Encoding(**upstream.o200k_base())

    def no_download(*args, **kwargs):
        pytest.fail("Bundled tokenizer attempted to download ranks")

    monkeypatch.setattr("tiktoken.load.load_tiktoken_bpe", no_download)
    monkeypatch.setattr(upstream, "load_tiktoken_bpe", no_download)
    tokenizer._encoding.cache_clear()
    for value in (
        "hello world",
        "南京大学",
        "a" * 400,
        "Multilingual: 你好, world!",
    ):
        assert count_tokens(value) == len(reference.encode(value))
        assert tokenizer._encoding().encode(value) == reference.encode(value)
