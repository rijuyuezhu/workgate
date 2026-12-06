"""Tests for NFKC/CJK/IDF lexical memory retrieval (#455 / #476)."""

from workgate_chat.hosted_chat.memory.memory import MemoryRepository
from workgate_chat.hosted_chat.memory.memory_retrieval import (
    normalize,
    rank_memories,
    search_memories,
    snippet_for_query,
    terms,
)
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase


def test_normalize_and_cjk_terms() -> None:
    assert normalize("Hello_World") == "hello_world"
    assert normalize("Ｖ６．０．６") == "v6.0.6"
    extracted = terms("请帮我查看 分布式执行器 v6.0.6 配置")
    assert "分布" in extracted
    assert "分布式" in extracted
    assert "执行器" in extracted
    assert "v6" in extracted or "0" in extracted
    # Single-char CJK run is preserved.
    assert "猫" in terms("猫")


def test_rank_memories_identifier_precision_idf_and_cjk() -> None:
    entries = [
        {
            "key": "release_old",
            "value": "Upgraded from v6.0.40 with job_tail_extra enabled",
            "updated_at": "2026-11-30T10:00:00+00:00",
        },
        {
            "key": "release_exact",
            "value": "Pinned v6.0.4 and fixed job_tail quoting on Windows",
            "updated_at": "2026-11-01T10:00:00+00:00",
        },
        {
            "key": "cjk_note",
            "value": "分布式执行器 dom 运行在 Linux 上",
            "updated_at": "2026-11-20T10:00:00+00:00",
        },
    ]

    # Exact identifier match beats prefix-extended identifier (v6.0.4 vs v6.0.40).
    res_ver = rank_memories("v6.0.4", entries)
    assert res_ver[0]["key"] == "release_exact"

    res_ident = rank_memories("job_tail", entries)
    assert res_ident[0]["key"] == "release_exact"

    # Exact key match gets highest priority.
    res_key = rank_memories("cjk_note", entries)
    assert res_key[0]["key"] == "cjk_note"

    # CJK bigram/trigram query finds Chinese note.
    res_cjk = rank_memories("分布式执行器", entries)
    assert res_cjk[0]["key"] == "cjk_note"

    # Empty query returns all with include_unmatched or score=1.0.
    assert len(rank_memories("", entries)) == 3
    assert (
        len(rank_memories("nonexistent_xyz", entries, include_unmatched=True))
        == 3
    )


def test_snippet_for_query_centers_match_and_maps_unicode() -> None:
    short = "short text"
    assert snippet_for_query(short, "short", size=50) == short

    # Unicode expansion (ß -> ss) must still slice valid original text.
    long_text = ("straße " * 80) + "TARGET_IDENTIFIER_99 " + ("tail " * 80)
    excerpt = snippet_for_query(long_text, "TARGET_IDENTIFIER_99", size=80)
    assert "TARGET_IDENTIFIER_99" in excerpt
    assert excerpt.startswith("…")
    assert excerpt.endswith("…")


def test_search_memories_respects_owner_and_content_filters(tmp_path) -> None:
    db = SQLiteDatabase(tmp_path / "chat")
    repo = MemoryRepository(db)
    repo.write(
        "alice", "pref_editor", "Uses Neovim with Ruff", token_limit=5000
    )
    repo.write(
        "alice",
        "secret_note",
        "Contains FORBIDDEN_SECRET value",
        token_limit=5000,
    )
    repo.write("bob", "pref_editor", "Uses Neovim on bob", token_limit=5000)

    filters = {
        "memories": {
            "pii": {
                "starterPatterns": [],
                "customPatterns": [
                    {
                        "id": "s",
                        "label": "secret",
                        "regex": "FORBIDDEN_SECRET",
                    }
                ],
                "action": "block",
            }
        }
    }
    results = search_memories(repo, "alice", "Neovim", filters=filters)
    assert [r["key"] for r in results] == ["pref_editor"]

    blocked = search_memories(
        repo, "alice", "FORBIDDEN_SECRET", filters=filters
    )
    assert blocked == []
