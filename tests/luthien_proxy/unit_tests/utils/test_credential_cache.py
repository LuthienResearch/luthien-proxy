"""Unit tests for in-process credential cache."""

import asyncio

import pytest

from luthien_proxy.utils.credential_cache import InProcessCredentialCache


class TestInProcessCredentialCache:
    @pytest.mark.asyncio
    async def test_get_returns_none_for_missing_key(self):
        cache = InProcessCredentialCache()
        assert await cache.get("missing") is None

    @pytest.mark.asyncio
    async def test_setex_and_get(self):
        cache = InProcessCredentialCache()
        await cache.setex("key1", 60, "value1")
        assert await cache.get("key1") == "value1"

    @pytest.mark.asyncio
    async def test_expired_key_returns_none(self):
        cache = InProcessCredentialCache()
        await cache.setex("key1", 0, "value1")  # expires immediately
        await asyncio.sleep(0.01)
        assert await cache.get("key1") is None

    @pytest.mark.asyncio
    async def test_delete_removes_key(self):
        cache = InProcessCredentialCache()
        await cache.setex("key1", 60, "value1")
        result = await cache.delete("key1")
        assert result is True
        assert await cache.get("key1") is None

    @pytest.mark.asyncio
    async def test_delete_missing_key_returns_false(self):
        cache = InProcessCredentialCache()
        result = await cache.delete("missing")
        assert result is False

    @pytest.mark.asyncio
    async def test_ttl_returns_remaining_seconds(self):
        cache = InProcessCredentialCache()
        await cache.setex("key1", 60, "value1")
        remaining = await cache.ttl("key1")
        assert 58 <= remaining <= 60

    @pytest.mark.asyncio
    async def test_ttl_missing_key_returns_negative(self):
        cache = InProcessCredentialCache()
        assert await cache.ttl("missing") == -2

    @pytest.mark.asyncio
    async def test_scan_iter_yields_matching_keys(self):
        cache = InProcessCredentialCache()
        await cache.setex("prefix:a", 60, "va")
        await cache.setex("prefix:b", 60, "vb")
        await cache.setex("other:c", 60, "vc")

        keys = [k async for k in cache.scan_iter(match="prefix:*")]
        assert set(keys) == {"prefix:a", "prefix:b"}

    @pytest.mark.asyncio
    async def test_scan_iter_skips_expired(self):
        cache = InProcessCredentialCache()
        await cache.setex("prefix:a", 0, "va")  # expired
        await cache.setex("prefix:b", 60, "vb")
        await asyncio.sleep(0.01)

        keys = [k async for k in cache.scan_iter(match="prefix:*")]
        assert keys == ["prefix:b"]

    @pytest.mark.asyncio
    async def test_scan_iter_allows_reads_writes_and_deletes_while_iterating(self):
        """Listing cached credentials reads each key, which moves it in the LRU order."""
        cache = InProcessCredentialCache()
        await cache.setex("prefix:a", 60, "va")
        await cache.setex("prefix:b", 60, "vb")
        await cache.setex("prefix:c", 60, "vc")

        seen = []
        async for key in cache.scan_iter(match="prefix:*"):
            seen.append((key, await cache.get(key)))
            await cache.setex("prefix:new", 60, "vn")
            await cache.delete("prefix:c")

        assert seen == [("prefix:a", "va"), ("prefix:b", "vb"), ("prefix:c", None)]
        assert await cache.get("prefix:new") == "vn"

    @pytest.mark.asyncio
    async def test_unlink_bulk_deletes(self):
        cache = InProcessCredentialCache()
        await cache.setex("a", 60, "va")
        await cache.setex("b", 60, "vb")
        await cache.setex("c", 60, "vc")

        count = await cache.unlink("a", "b")
        assert count == 2
        assert await cache.get("a") is None
        assert await cache.get("c") == "vc"


class TestInProcessCredentialCacheSizeLimit:
    """Every unknown credential adds an entry, so the cache must not grow without limit."""

    @pytest.mark.asyncio
    async def test_never_holds_more_than_max_entries(self):
        cache = InProcessCredentialCache(max_entries=3)
        for index in range(10):
            await cache.setex(f"key{index}", 60, "v")

        assert len([key async for key in cache.scan_iter(match="*")]) == 3

    @pytest.mark.asyncio
    async def test_drops_expired_entries_before_live_ones(self):
        cache = InProcessCredentialCache(max_entries=3)
        await cache.setex("live", 60, "v")
        await cache.setex("expired-1", 0, "v")
        await cache.setex("expired-2", 0, "v")
        await asyncio.sleep(0.01)

        await cache.setex("new", 60, "v")

        assert await cache.get("live") == "v"
        assert await cache.get("new") == "v"

    @pytest.mark.asyncio
    async def test_drops_least_recently_used_when_full(self):
        cache = InProcessCredentialCache(max_entries=2)
        await cache.setex("old", 60, "v")
        await cache.setex("recent", 60, "v")
        await cache.get("old")

        await cache.setex("new", 60, "v")

        assert await cache.get("old") == "v"
        assert await cache.get("recent") is None
        assert await cache.get("new") == "v"

    @pytest.mark.asyncio
    async def test_rewriting_a_key_does_not_evict_another(self):
        """A cache hit rewrites its entry (last_used_at), which must not push out other credentials."""
        cache = InProcessCredentialCache(max_entries=2)
        await cache.setex("a", 60, "v")
        await cache.setex("b", 60, "v1")

        await cache.setex("b", 60, "v2")

        assert await cache.get("a") == "v"
        assert await cache.get("b") == "v2"
