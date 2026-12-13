"""plugin.py 与 image_helper.py 的契约测试：失败字典、工具描述、缓存、SSRF 拦截与图片处理。"""

import ast
import asyncio
import inspect
from base64 import b64encode
from io import BytesIO
from unittest.mock import Mock

import pytest
from PIL import Image

import image_helper
import plugin


class TestFailContract:
    def test_fail_fills_both_error_and_content(self):
        result = plugin.fail("出问题了")
        assert result == {"success": False, "error": "出问题了", "content": "出问题了"}

    def test_only_fail_builds_failure_dict(self):
        tree = ast.parse(inspect.getsource(plugin))
        parents = {
            child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)
        }

        def is_failure_dict(node: ast.Dict) -> bool:
            return any(
                isinstance(key, ast.Constant)
                and key.value == "success"
                and isinstance(value, ast.Constant)
                and value.value is False
                for key, value in zip(node.keys, node.values, strict=False)
            )

        builders = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict) or not is_failure_dict(node):
                continue
            owner = parents.get(node)
            while owner is not None and not isinstance(
                owner, (ast.FunctionDef, ast.AsyncFunctionDef)
            ):
                owner = parents.get(owner)
            builders.append(owner.name if owner is not None else None)
        assert builders == ["fail"]


class TestJobWatchConfig:
    def test_default_watch_window_is_twelve_minutes(self):
        assert plugin.JobsSection().job_watch_seconds == 720

    def test_watch_window_can_be_overridden(self):
        config = plugin.ArgoConfig(jobs=plugin.JobsSection(job_watch_seconds=30))
        assert config.jobs.job_watch_seconds == 30


class TestToolDescription:
    def test_kind_hint_is_generated_from_engine_map(self):
        for kind, spec in plugin.argo_cli.ENGINE_MAP.items():
            assert f"{kind}={spec.purpose}" in plugin._KIND_HINT

    def test_reverse_hint_is_generated_from_reverse_image_engines(self):
        for eng, desc in plugin.argo_cli.REVERSE_IMAGE_ENGINES.items():
            assert f"{eng}={desc}" in plugin._REVERSE_HINT

    def test_image_hint_is_generated_from_image_search_engines(self):
        for eng, desc in plugin.argo_cli.IMAGE_SEARCH_ENGINES.items():
            assert f"{eng}={desc}" in plugin._IMAGE_HINT


class TestImageSearchEngine:
    class _FakeWorker:
        def __init__(self):
            self.calls = []

        async def call_tool(self, name, arguments, timeout=0.0):
            self.calls.append((name, arguments))
            return {"count": 0, "results": []}

    def _instance(self):
        instance = plugin.ArgoPlugin()
        instance._plugin_config_instance = type(instance).get_config_model()()
        fake = self._FakeWorker()
        instance._get_worker = lambda: fake
        return instance, fake

    def test_pixiv_engine_is_forwarded(self):
        instance, fake = self._instance()
        out = asyncio.run(instance.handle_image_search(query="初音ミク", engine="pixiv"))
        assert out["success"] is False
        assert fake.calls[0][1]["engine"] == "pixiv"

    def test_default_engine_remains_metaso_image(self):
        instance, fake = self._instance()
        asyncio.run(instance.handle_image_search(query="风景"))
        assert fake.calls[0][1]["engine"] == "metaso_image"
        assert fake.calls[0][1]["mode"] == plugin.argo_cli.DEFAULT_MODE

    def test_unknown_engine_is_rejected_before_worker_call(self):
        instance, fake = self._instance()
        out = asyncio.run(instance.handle_image_search(query="初音ミク", engine="saucenao"))
        assert out["success"] is False
        assert "不支持的搜图引擎" in out["error"]
        assert fake.calls == []


class TestSendImage:
    def _instance(self):
        instance = plugin.ArgoPlugin()
        instance._plugin_config_instance = type(instance).get_config_model()()
        return instance

    def test_non_public_url_is_rejected(self):
        instance = self._instance()
        out = asyncio.run(instance.handle_send_image(image_url="http://127.0.0.1/a.jpg"))
        assert out["success"] is False
        assert "公网" in out["error"]

    def test_selected_image_comes_back_as_content_item(self, monkeypatch):
        instance = self._instance()
        calls = {}

        async def fake_download(image_url, **kwargs):
            calls["image_url"] = image_url
            calls["kwargs"] = kwargs
            return {"content_type": "image", "mime_type": "image/jpeg", "data": "AAAA"}

        monkeypatch.setattr(plugin.image_helper, "download_image_as_content_item", fake_download)
        out = asyncio.run(
            instance.handle_send_image(
                image_url="https://i.pximg.net/img-original/a.jpg",
                preview_url="https://i.pximg.net/c/600x1200/a.jpg",
            )
        )
        assert out["success"] is True
        assert len(out["content_items"]) == 1
        assert "attach_pic" in out["content"]
        assert calls["image_url"] == "https://i.pximg.net/img-original/a.jpg"
        assert calls["kwargs"]["preview_url"] == "https://i.pximg.net/c/600x1200/a.jpg"


class TestCache:
    def _plugin(self) -> plugin.ArgoPlugin:
        return plugin.ArgoPlugin()

    def test_hit_moves_key_to_the_end(self):
        instance = self._plugin()
        instance._remember(("metaso", "a", 5, "fast"), "A")
        instance._remember(("metaso", "b", 5, "fast"), "B")
        instance._touch(("metaso", "a", 5, "fast"))
        assert list(instance._cache) == [("metaso", "b", 5, "fast"), ("metaso", "a", 5, "fast")]

    def test_capacity_evicts_least_recently_used(self):
        instance = self._plugin()
        keys = [("metaso", f"q{i}", 5, "fast") for i in range(plugin._CACHE_MAX)]
        for key in keys:
            instance._remember(key, key[1])
        instance._touch(keys[0])
        instance._remember(("metaso", "new", 5, "fast"), "new")
        assert keys[0] in instance._cache
        assert keys[1] not in instance._cache
        assert len(instance._cache) == plugin._CACHE_MAX


class TestSearchFallback:
    """垂直引擎空手时补一次综合检索，避免群友只看到「没找到」。"""

    class _FakeWorker:
        def __init__(self, replies):
            self.replies = list(replies)
            self.calls = []
            self.timeouts = []

        async def call_tool(self, name, arguments, timeout=0.0):
            self.calls.append((name, arguments))
            self.timeouts.append(timeout)
            return self.replies.pop(0)

    def _instance(self, replies):
        instance = plugin.ArgoPlugin()
        instance._plugin_config_instance = type(instance).get_config_model()()
        fake = self._FakeWorker(replies)
        instance._get_worker = lambda: fake
        return instance, fake

    def test_empty_vertical_result_falls_back_to_web_search(self):
        replies = [
            {"count": 0, "results": []},
            {"count": 1, "results": [{"title": "黑神话：悟空", "url": "https://example.com"}]},
        ]
        instance, fake = self._instance(replies)
        out = asyncio.run(instance.handle_search(query="黑神话 悟空", kind="game", max_results=3))
        assert out["success"] is True
        assert "已回退综合检索" in out["content"]
        engines = [args["engine"] for _, args in fake.calls]
        assert engines == ["steam", "metaso"]
        assert all(args["include_local"] is False for _, args in fake.calls)

    def test_explicit_engine_is_not_rerouted(self):
        replies = [{"count": 0, "results": []}]
        instance, fake = self._instance(replies)
        out = asyncio.run(instance.handle_search(query="黑神话 悟空", engine="steam"))
        assert out["success"] is True
        assert len(fake.calls) == 1

    def test_social_default_does_not_trigger_paid_search(self):
        instance, fake = self._instance([{"results": []}])
        asyncio.run(instance.handle_social_search(query="Python"))
        [(name, args)] = fake.calls
        assert name == "argo_social_search" and args["platforms"] == "bilibili"

    def test_x_aliases_share_one_paid_request_in_mixed_search(self):
        instance, fake = self._instance(
            [
                {"posts": [{"title": "B 站视频"}]},
                {"results": [{"title": "HN 主题", "source": "hackernews"}]},
                {
                    "posts": [
                        {
                            "source": "grok_x",
                            "url": "https://x.com/u/status/1",
                            "author": "u",
                            "text": "正文",
                        }
                    ]
                },
            ]
        )
        out = asyncio.run(
            instance.handle_social_search(
                query="Python",
                platforms="X,twitter, bilibili,HackerNews,x",
                mode="sentiment",
                max_results=1,
            )
        )
        assert out["success"] and all(s in out["content"] for s in ("B 站视频", "HN 主题", "@u"))
        [(_, social), (_, hn), (name, x)] = fake.calls
        assert social["platforms"] == "bilibili" and hn["engine"] == "hackernews"
        assert name == "argo_search" and x["domain"] == "social" and x["engine"] == "grok_x"
        assert x["platforms"] == "twitter" and x["mode"] == "sentiment" and not x["include_local"]
        assert fake.timeouts == [25.0, 25.0, 70.0]

    def test_paid_switch_disables_x_only_and_surfaces_partial_failure(self):
        instance, fake = self._instance([{"results": [{"title": "其他平台"}]}])
        instance.config.limits.enable_paid = False
        assert not asyncio.run(instance.handle_search(query="q", engine="grok_x"))["success"]
        assert not asyncio.run(instance.handle_social_search(query="q", platforms="x"))["success"]
        out = asyncio.run(instance.handle_social_search(query="q", platforms="twitter,v2ex"))
        assert out["success"] and "X 检索已关闭" in out["content"] and "其他平台" in out["content"]
        [(_, args)] = fake.calls
        assert args["platforms"] == "v2ex"

    def test_x_failure_keeps_other_results_without_local_files(self):
        instance, fake = self._instance(
            [
                {"posts": [{"title": "other"}, {"source": "local_files", "title": "private"}]},
                {"errors": ["grok_x: failed"]},
            ]
        )
        out = asyncio.run(instance.handle_social_search(query="q", platforms="twitter,bilibili"))
        assert out["success"] and "other" in out["content"] and "X 检索失败" in out["content"]
        assert "private" not in out["content"] and len(fake.calls) == 2

    @pytest.mark.parametrize(
        "reply", [{"error": "timeout"}, {"errors": ["failed"]}, {"results": []}]
    )
    def test_explicit_grok_failure_never_replays(self, monkeypatch, reply):
        instance, fake = self._instance([reply])
        cli = Mock(side_effect=AssertionError("no CLI fallback"))
        monkeypatch.setattr(plugin.argo_cli, "search", cli)
        out = asyncio.run(instance.handle_search(query="q", engine=" GroK_X "))
        assert not out["success"] and "X" in out["error"]
        assert fake.timeouts == [70.0] and fake.calls[0][1]["engine"] == "grok_x"
        cli.assert_not_called()

    @pytest.mark.parametrize("social", [False, True])
    def test_x_empty_citations_read_only_matching_public_posts(self, social):
        leads = [
            {
                "source": "grok_x",
                "url": f"https://x.com/i/status/{i}",
                "title": f"X 帖子 {i}",
                "snippet": "Grok 检索线索（未定位直接引用）",
            }
            for i in range(1, 6)
        ]
        post = {
            "url": "https://x.com/author/status/1",
            "snippet": "原帖内容",
            "source": "twitter_syndication",
        }
        instance, fake = self._instance(
            [
                {"results": leads},
                {"results": [post]},
                {"results": [post]},
            ]
        )
        request = (
            instance.handle_social_search(query="q", platforms="x")
            if social
            else instance.handle_search(query="q", engine="grok_x")
        )
        out = asyncio.run(request)
        assert out["success"]
        text = out["content"]
        assert "@author" in text and post["url"] in text and text.count("原帖内容") == 1
        assert "检索线索" not in text and "private" not in text and "X 帖子" not in text
        args = [a for _, a in fake.calls]
        assert [a["engine"] for a in args] == ["grok_x"] + ["twitter_syndication"] * 2
        assert [a["query"] for a in args[1:]] == ["1", "2"]
        assert all(a["include_local"] is False for a in args)

    def test_x_one_summary_skips_all_lookups(self):
        lead = {"source": "grok_x", "url": "https://x.com/i/status/1"}
        summary = dict(lead, url="https://x.com/a/status/2", snippet="有效摘要")
        instance, fake = self._instance([{"results": [lead, summary]}])
        out = asyncio.run(instance.handle_search(query="q", engine="grok_x"))
        assert len(fake.calls) == 1 and "有效摘要" in out["content"]
        assert lead["url"] not in out["content"]

    def test_x_unreadable_posts_are_not_hits(self):
        lead = {"source": "grok_x", "url": "https://x.com/i/status/1"}
        instance, fake = self._instance(
            [
                {"results": [lead, lead, dict(lead, url="https://x.com/i/status/2")]},
                {"results": [dict(lead, source="local_files", snippet="private")]},
                {"error": "private"},
            ]
        )
        out = asyncio.run(instance.handle_search(query="q", engine="grok_x"))
        assert not out["success"] and "private" not in out["error"]
        assert [a["query"] for _, a in fake.calls] == ["q", "1", "2"]

    def test_x_shared_deadline_preserves_first_post(self, monkeypatch):
        assert plugin.x_posts._READ_BUDGET == 3.0
        monkeypatch.setattr(plugin.x_posts, "_READ_BUDGET", 0.15)
        leads = [{"source": "grok_x", "url": f"https://x.com/i/status/{i}"} for i in (1, 2)]
        instance, fake = self._instance([])
        budgets = []

        async def read(name, args, timeout):
            if args["engine"] == "grok_x":
                return {"results": leads}
            budgets.append(timeout)
            if args["query"] == "2":
                await asyncio.Event().wait()
            await asyncio.sleep(0.03)
            return {
                "results": [
                    {
                        "source": "twitter_syndication",
                        "url": "https://x.com/a/status/1",
                        "snippet": "正文",
                    }
                ]
            }

        fake.call_tool = read
        request = instance.handle_search(query="q", engine="grok_x")
        out = asyncio.run(asyncio.wait_for(request, 1))
        assert out["success"] and "正文" in out["content"]
        assert 0 < budgets[1] < budgets[0] <= 0.15

    def test_unsupported_x_routes_blocked_but_post_lookup_preserved(self):
        instance, fake = self._instance([{"results": [{"title": "单帖"}]}])
        for engine in (
            "X",
            "twitter",
            "twitter_cli",
            "x_nitter",
            "fxtwitter",
            "grok_web",
            "github, Twitter_CLI",
            "grok_x,metaso",
        ):
            assert not asyncio.run(instance.handle_search(query="q", engine=engine))["success"]
        out = asyncio.run(instance.handle_fetch(url="https://x.com/u/status/1"))
        assert out["success"] and "单帖" in out["content"]
        [(_, args)] = fake.calls
        assert args["engine"] == "twitter_syndication" and not args["include_local"]

    def test_hackernews_uses_web_engine_without_local_files(self):
        rows = [
            {"source": "local_files", "title": "private"},
            {"source": "tavily", "title": "private"},
            {"source": "hackernews", "title": "Python release"},
        ]
        instance, fake = self._instance([{"results": rows}])
        out = asyncio.run(instance.handle_social_search(query="Python", platforms="hackernews"))
        assert "Python release" in out["content"] and "private" not in out["content"]
        [(name, args)] = fake.calls
        assert name == "argo_search" and args["engine"] == "hackernews"
        assert args["include_local"] is False and "platforms" not in args

    def test_hackernews_mixed_with_social_posts(self):
        instance, fake = self._instance(
            [
                {"posts": [{"source": "v2ex", "title": "V2EX topic"}]},
                {"results": [{"source": "hackernews", "title": "HN topic"}]},
            ]
        )
        out = asyncio.run(
            instance.handle_social_search(
                query="Python", platforms="v2ex, hackernews", mode="sentiment", max_results=1
            )
        )
        assert "V2EX topic" in out["content"] and "HN topic" in out["content"]
        [(name, social), _] = fake.calls
        assert name == "argo_social_search"
        assert social["platforms"] == "v2ex" and social["mode"] == "sentiment"

    def test_domain_filters_are_forwarded(self):
        replies = [{"count": 1, "results": [{"title": "t", "url": "https://example.com"}]}]
        instance, fake = self._instance(replies)
        out = asyncio.run(
            instance.handle_search(
                query="某政策",
                kind="news",
                include_domains=["gov.cn", "news.cn"],
                exclude_domains=["baijiahao.baidu.com"],
            )
        )
        assert out["success"] is True
        args = fake.calls[0][1]
        assert args["include_domains"] == ["gov.cn", "news.cn"]
        assert args["exclude_domains"] == ["baijiahao.baidu.com"]

    def test_domain_filters_bust_cache(self):
        replies = [{"count": 1, "results": [{"title": "t", "url": "https://example.com"}]}] * 3
        instance, fake = self._instance(replies)
        asyncio.run(instance.handle_search(query="某政策", include_domains=["gov.cn"]))
        asyncio.run(instance.handle_search(query="某政策", include_domains=["gov.cn"]))
        assert len(fake.calls) == 1
        asyncio.run(instance.handle_search(query="某政策", include_domains=["news.cn"]))
        assert len(fake.calls) == 2


class TestImageHelper:
    def test_is_public_http_url_blocks_local_and_private(self):
        assert image_helper.is_public_http_url("https://i.pximg.net/img/a.jpg") is True
        assert image_helper.is_public_http_url("file:///C:/Windows/win.ini") is False
        assert image_helper.is_public_http_url("http://127.0.0.1:8080/a.jpg") is False
        assert image_helper.is_public_http_url("http://192.168.1.1/a.jpg") is False
        assert image_helper.is_public_http_url("http://localhost/a.jpg") is False

    def test_normalize_and_extract_message_images(self):
        buf = BytesIO()
        Image.new("RGB", (64, 48), color=(120, 180, 240)).save(buf, format="PNG")
        raw_bytes = buf.getvalue()
        b64 = b64encode(raw_bytes).decode("utf-8")

        msg = {
            "raw_message": [
                {"type": "text", "data": "看看这张图"},
                {"type": "image", "binary_data_base64": f"data:image/png;base64,{b64}"},
            ]
        }
        extracted = image_helper.extract_message_images(msg)
        assert len(extracted) == 1
        assert extracted[0][0] == "png"
        assert extracted[0][1] == raw_bytes

        norm = image_helper.normalize_image_bytes(raw_bytes)
        assert norm is not None
        fmt, out_b64, meta = norm
        assert fmt in {"jpeg", "png"}
        assert len(out_b64) > 20
        assert meta["original_width"] == 64
        assert meta["original_height"] == 48


class TestReverseImageSelection:
    class _FakeWorker:
        def __init__(self):
            self.calls = []

        async def call_tool(self, name, arguments, timeout=0.0):
            self.calls.append((name, arguments))
            return {
                "count": 1,
                "results": [
                    {
                        "title": "匹配标题",
                        "url": "https://www.pixiv.net/artworks/1",
                        "snippet": "作者 X",
                    }
                ],
            }

    DESCRIPTIONS = [
        "粉色背景下，动漫角色芙兰朵露正悬空浮坐",
        "两个角色站在沙滩上，穿泳装",
    ]

    def _instance(self):
        instance = plugin.ArgoPlugin()
        instance._plugin_config_instance = type(instance).get_config_model()()
        fake = self._FakeWorker()
        instance._get_worker = lambda: fake
        instance._ctx = object()
        return instance, fake

    def _patch(self, monkeypatch, tmp_path, descriptions):
        async def fake_list(ctx, *, stream_id, msg_id):
            return list(descriptions)

        async def fake_resolve(ctx, *, stream_id, msg_id, image_index, temp_dir):
            out = tmp_path / f"img_{image_index}.jpg"
            out.write_bytes(b"\xff\xd8\xff\xe0" + bytes([image_index]) * 8)
            return out, None

        async def fake_download(*args, **kwargs):
            return None

        monkeypatch.setattr(image_helper, "list_chat_images", fake_list)
        monkeypatch.setattr(image_helper, "resolve_chat_image_to_file", fake_resolve)
        monkeypatch.setattr(image_helper, "download_image_as_content_item", fake_download)

    def test_hint_picks_the_matching_image(self, monkeypatch, tmp_path):
        instance, fake = self._instance()
        self._patch(monkeypatch, tmp_path, self.DESCRIPTIONS)
        out = asyncio.run(
            instance.handle_reverse_image(engine="saucenao", msg_id="m1", image_hint="芙兰朵露那张")
        )
        assert out["success"] is True
        assert len(fake.calls) == 1
        assert "命中图 0" in out["content"]

    def test_hint_miss_lists_descriptions_without_calling_worker(self, monkeypatch, tmp_path):
        instance, fake = self._instance()
        self._patch(monkeypatch, tmp_path, self.DESCRIPTIONS)
        out = asyncio.run(
            instance.handle_reverse_image(
                engine="saucenao", msg_id="m1", image_hint="完全不相干的描述"
            )
        )
        assert out["success"] is False
        assert fake.calls == []
        assert "芙兰朵露" in out["error"]
        assert "image_index" in out["error"]

    def test_multi_image_without_selection_reverses_each(self, monkeypatch, tmp_path):
        instance, fake = self._instance()
        self._patch(monkeypatch, tmp_path, self.DESCRIPTIONS)
        out = asyncio.run(instance.handle_reverse_image(engine="saucenao", msg_id="m1"))
        assert out["success"] is True
        assert len(fake.calls) == 2
        assert "图 0" in out["content"] and "图 1" in out["content"]

    def test_single_image_stays_one_search(self, monkeypatch, tmp_path):
        instance, fake = self._instance()
        self._patch(monkeypatch, tmp_path, self.DESCRIPTIONS[:1])
        out = asyncio.run(instance.handle_reverse_image(engine="saucenao", msg_id="m1"))
        assert out["success"] is True
        assert len(fake.calls) == 1

    def test_explicit_index_wins_over_hint(self, monkeypatch, tmp_path):
        instance, fake = self._instance()
        self._patch(monkeypatch, tmp_path, self.DESCRIPTIONS)
        out = asyncio.run(
            instance.handle_reverse_image(
                engine="saucenao",
                msg_id="m1",
                image_index=1,
                image_hint="芙兰朵露那张",
            )
        )
        assert out["success"] is True
        assert len(fake.calls) == 1
        assert "命中图" not in out["content"]
