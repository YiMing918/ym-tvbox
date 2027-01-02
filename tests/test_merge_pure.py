# -*- coding: utf-8 -*-
"""Pure-function tests for merge.py (ym-tvbox).

These tests cover ONLY the deterministic, network-free helpers of
merge.py: URL canonicalisation / dedupe identity, type normalisation,
flag cleaning, address governance, relative-reference resolution,
jar pin governance and config-shape validation. They exist so that
when an upstream changes its config format, a broken assumption in
these helpers turns red here instead of silently corrupting the
merged product.

merge.py is import-safe (all work happens inside main() behind the
``if __name__ == "__main__"`` guard), so it is loaded directly from
the repository root with importlib. No test in this file touches
the network.
"""

import importlib.util
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_merge():
    spec = importlib.util.spec_from_file_location(
        "merge", REPO_ROOT / "merge.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


merge = _load_merge()


@pytest.fixture(autouse=True)
def _reset_jar_pins():
    """govern_jar/collect_jar_pins share the module-global JAR_PINS;
    keep every test independent of execution order."""
    merge.JAR_PINS.clear()
    yield
    merge.JAR_PINS.clear()


# ---------------------------------------------------------------------------
# module-level invariants (source table, 2026-11-24 https fix)
# ---------------------------------------------------------------------------

class TestSourceTable:
    def test_six_sources_in_priority_order(self):
        # 2027-01-01：og（欧歌，12 站全公告/配置/推送、影视 0）
        # 删除；fty（饭太硬 49 站，总和版真空白）加入，排 k4/org 前
        assert [tag for tag, _ in merge.SOURCES] == [
            "fm", "my", "wex", "fty", "k4", "org"]

    def test_cap_is_300(self):
        assert merge.CAP == 300

    def test_fty_mirror_first_original_fallback(self):
        fty_urls = dict(merge.SOURCES)["fty"]
        assert fty_urls[0].startswith(
            "https://raw.githubusercontent.com/58285474/")
        assert fty_urls[1] == "https://qist.wyfc.qzz.io/fty.json"


class TestQualityTrim:
    def _site(self, name, type_=3, api="csp_X", searchable=1):
        return {"name": name, "type": type_, "api": api,
                "searchable": searchable}

    def test_non_film_dropped_before_film(self):
        sites = [("org", self._site("听书专区")),
                 ("org", self._site("影视站A")),
                 ("k4", self._site("公告中心"))]
        report = {"org": 2, "k4": 1}
        kept, dropped = merge.trim_to_cap(sites, report, cap=1)
        assert [s["name"] for _, s in kept] == ["影视站A"]
        assert report == {"org": 1, "k4": 0}
        assert len(dropped) == 2

    def test_cms_and_seed_kept_last(self):
        sites = [("org", self._site("jar站")),
                 ("seed", self._site("采集站", type_=1,
                                      api="https://a.com/vod/"))]
        report = {"org": 1, "seed": 1}
        kept, dropped = merge.trim_to_cap(sites, report, cap=1)
        assert [t for t, _ in kept] == ["seed"]

    def test_under_cap_untouched(self):
        sites = [("fm", self._site("A"))]
        report = {"fm": 1}
        kept, dropped = merge.trim_to_cap(sites, report, cap=300)
        assert kept == sites and dropped == [] and report == {"fm": 1}

    def test_moyu_uses_https(self):
        my_urls = dict(merge.SOURCES)["my"]
        assert my_urls[0].startswith("https://")

    def test_wangerxiao_https_mirror_first_http_fallback(self):
        wex_urls = dict(merge.SOURCES)["wex"]
        assert wex_urls[0].startswith(
            "https://raw.githubusercontent.com/Lightconer/")
        assert wex_urls[1].startswith("http://")


# ---------------------------------------------------------------------------
# norm_api — CMS api canonicalisation
# ---------------------------------------------------------------------------

class TestNormApi:
    def test_scheme_and_host_lowered_path_case_preserved(self):
        # The old whole-URL lowercase merged endpoints whose paths
        # differ only by case; path case MUST survive.
        assert merge.norm_api("HTTPS://EXAMPLE.COM/API.PHP/Vod/") == \
            "https://example.com/API.PHP/Vod"

    def test_trailing_slashes_stripped(self):
        assert merge.norm_api("https://a.com/vod///") == "https://a.com/vod"

    def test_default_ports_dropped(self):
        assert merge.norm_api("http://a.com:80/vod") == "http://a.com/vod"
        assert merge.norm_api("https://a.com:443/vod") == "https://a.com/vod"

    def test_non_default_port_kept(self):
        assert merge.norm_api("http://a.com:8080/vod") == \
            "http://a.com:8080/vod"
        # 443 is only default for https, not for http
        assert merge.norm_api("http://a.com:443/vod") == \
            "http://a.com:443/vod"

    def test_fragment_dropped_query_case_preserved(self):
        assert merge.norm_api("https://a.com/vod?Token=AbC#frag") == \
            "https://a.com/vod?Token=AbC"

    def test_userinfo_preserved_host_lowered(self):
        assert merge.norm_api("http://user:pass@EXAMPLE.com/API") == \
            "http://user:pass@example.com/API"

    def test_surrounding_whitespace_stripped(self):
        assert merge.norm_api("  https://a.com/vod  ") == "https://a.com/vod"

    def test_no_hostname_falls_back_to_lowercased_whole(self):
        # csp_ engine names are not URLs: fallback lowercases everything.
        assert merge.norm_api("CSP_Foo//") == "csp_foo"

    def test_empty_and_none_do_not_crash(self):
        assert merge.norm_api("") == ""
        assert merge.norm_api(None) == "none"  # str(None) through fallback

    def test_distinct_paths_stay_distinct(self):
        assert merge.norm_api("https://a.com/Vod") != \
            merge.norm_api("https://a.com/vod")


# ---------------------------------------------------------------------------
# probe_key — dedupe / probe identity of a CMS endpoint
# ---------------------------------------------------------------------------

class TestProbeKey:
    def test_listing_params_are_not_identity(self):
        # The same station shipped as .../vod/ and .../vod/?ac=list
        # must dedupe to ONE endpoint.
        bare = merge.probe_key("https://a.com/api.php/provide/vod/")
        with_ac = merge.probe_key("https://a.com/api.php/provide/vod/?ac=list")
        assert bare == with_ac == "https://a.com/api.php/provide/vod"

    @pytest.mark.parametrize("param", ["ac", "ids", "pg", "wd", "t",
                                       "type", "area", "year", "lang",
                                       "letter", "state", "version",
                                       "by", "order", "at"])
    def test_every_volatile_param_stripped(self, param):
        assert merge.probe_key(f"https://a.com/vod?{param}=x") == \
            "https://a.com/vod"

    def test_meaningful_params_preserved(self):
        # Tokens / grouping params can carry meaning and MUST survive,
        # otherwise two different endpoints would merge into one.
        assert merge.probe_key("https://a.com/vod?ac=list&token=AbC") == \
            "https://a.com/vod?token=AbC"

    def test_blank_value_of_meaningful_param_preserved(self):
        assert merge.probe_key("https://a.com/vod?token=") == \
            "https://a.com/vod?token="

    def test_param_order_preserved(self):
        assert merge.probe_key("https://a.com/vod?b=1&token=x&a=2") == \
            "https://a.com/vod?b=1&token=x&a=2"

    def test_inherits_norm_api_canonicalisation(self):
        assert merge.probe_key("HTTPS://A.COM:443/Vod/?ac=list") == \
            "https://a.com/Vod"


# ---------------------------------------------------------------------------
# _to_int — the type-normalisation core
# ---------------------------------------------------------------------------

class TestToInt:
    @pytest.mark.parametrize("value,expected", [
        (3, 3), (0, 0), (-2, -2),
        ("3", 3), (" 3 ", 3), ("-2", -2), ("+4", 4), ("03", 3),
        (3.0, 3), ("3.0", 3), ("3.00", 3),
    ])
    def test_convertible(self, value, expected):
        assert merge._to_int(value) == expected

    @pytest.mark.parametrize("value", [
        True, False,          # bool is NOT an int here (explicit guard)
        3.5, "3.5", "abc", "", " ", None, "1e3", "0x10", [3], {"t": 3},
    ])
    def test_unconvertible_returns_none(self, value):
        assert merge._to_int(value) is None


# ---------------------------------------------------------------------------
# clean_sites — per-config site type normalisation
# ---------------------------------------------------------------------------

class TestCleanSites:
    def test_string_type_becomes_int(self):
        # A string "3" used to crash a >= comparison downstream and a
        # string "1" silently missed CMS probing.
        out = merge.clean_sites({"sites": [{"type": "3"}, {"type": "1"}]})
        assert [s["type"] for s in out] == [3, 1]

    def test_missing_and_garbage_type_default_to_zero(self):
        out = merge.clean_sites({"sites": [{"key": "a"},
                                           {"type": "x"},
                                           {"type": None}]})
        assert [s["type"] for s in out] == [0, 0, 0]

    def test_non_object_entries_dropped(self):
        out = merge.clean_sites({"sites": [{"type": 1}, "junk", 42, None]})
        assert out == [{"type": 1}]

    def test_sites_not_a_list_returns_empty(self):
        assert merge.clean_sites({"sites": {"a": 1}}) == []
        assert merge.clean_sites({}) == []
        assert merge.clean_sites({"sites": None}) == []

    def test_other_fields_untouched(self):
        site = {"key": "k", "name": "n", "type": "0", "api": "https://a.com"}
        out = merge.clean_sites({"sites": [site]})
        assert out[0]["api"] == "https://a.com"
        assert out[0]["type"] == 0


# ---------------------------------------------------------------------------
# clean_flag_value / flag lists
# ---------------------------------------------------------------------------

class TestCleanFlagValue:
    def test_literal_escape_residue_removed(self):
        # Double-escaped leftovers: the two characters backslash+n etc.
        assert merge.clean_flag_value("youku\\n") == "youku"
        assert merge.clean_flag_value("qq\\r\\t") == "qq"
        assert merge.clean_flag_value("a\\nb") == "ab"

    def test_real_control_characters_removed(self):
        assert merge.clean_flag_value("ab\ncd") == "abcd"
        assert merge.clean_flag_value("a\x00b\x1fc") == "abc"

    def test_whitespace_trimmed(self):
        assert merge.clean_flag_value("  mgtv  ") == "mgtv"

    def test_non_string_input_stringified(self):
        assert merge.clean_flag_value(123) == "123"
        assert merge.clean_flag_value(None) == "None"


# ---------------------------------------------------------------------------
# clean_parse / clean_parses — parses cleaning + URL governance
# ---------------------------------------------------------------------------

def _fresh_parse_stats():
    # stats dict shaped exactly like clean_parses builds internally
    _, stats = merge.clean_parses([])
    return stats


class TestCleanParse:
    def test_type_int_kept_and_counted(self):
        stats = _fresh_parse_stats()
        out = merge.clean_parse({"type": 1, "url": "https://a.com"}, stats)
        assert out["type"] == 1
        assert stats["type_already_int"] == 1

    def test_type_numeric_string_converted(self):
        stats = _fresh_parse_stats()
        out = merge.clean_parse({"type": "2"}, stats)
        assert out["type"] == 2
        assert stats["type_converted"] == 1

    def test_type_garbage_and_missing_default_to_zero(self):
        for entry in ({"type": "x"}, {"type": None}, {}, {"type": True}):
            stats = _fresh_parse_stats()
            out = merge.clean_parse(entry, stats)
            assert out["type"] == 0
            assert stats["type_defaulted"] == 1

    def test_player_type_converted_when_present(self):
        stats = _fresh_parse_stats()
        out = merge.clean_parse({"type": 0, "playerType": "2"}, stats)
        assert out["playerType"] == 2
        assert stats["playerType_converted"] == 1

    def test_player_type_unconvertible_is_dropped_not_invented(self):
        stats = _fresh_parse_stats()
        out = merge.clean_parse({"type": 0, "playerType": "x"}, stats)
        assert "playerType" not in out
        assert stats["playerType_dropped_invalid"] == 1

    def test_ext_flag_list_cleaned_and_deduped_after_cleaning(self):
        stats = _fresh_parse_stats()
        p = {"type": 0, "ext": {"flag": ["youku\\n", "youku", "", "qq"]}}
        out = merge.clean_parse(p, stats)
        assert out["ext"]["flag"] == ["youku", "qq"]
        assert stats["flag_entries_deduped"] == 1
        assert stats["flag_entries_dropped"] == 1

    def test_top_level_flag_string_cleaned(self):
        stats = _fresh_parse_stats()
        out = merge.clean_parse({"type": 0, "flag": "youku\\n"}, stats)
        assert out["flag"] == "youku"

    def test_input_dict_not_mutated(self):
        stats = _fresh_parse_stats()
        p = {"type": "1", "ext": {"flag": ["a\\n"]}}
        merge.clean_parse(p, stats)
        assert p["type"] == "1"
        assert p["ext"]["flag"] == ["a\\n"]


class TestCleanParses:
    def test_non_dict_entries_skipped(self):
        cleaned, stats = merge.clean_parses(
            ["junk", {"type": 1, "url": "https://a.com/p"}])
        assert len(cleaned) == 1
        assert stats["skipped_non_dict"] == 1
        assert stats["output"] == 1

    def test_pseudo_aggregator_entries_whitelisted(self):
        # Type-3 Demo/Web entries carry a keyword, not a URL; they
        # must survive the address governance that drops the rest.
        for url in ("Demo", "Web"):
            cleaned, stats = merge.clean_parses([{"type": 3, "url": url}])
            assert len(cleaned) == 1
            assert stats["pseudo_whitelisted"] == 1
        cleaned, _ = merge.clean_parses([{"type": "3", "url": "Demo"}])
        assert len(cleaned) == 1  # string type normalises before check

    def test_non_pseudo_keyword_url_dropped(self):
        cleaned, stats = merge.clean_parses([{"type": 3, "url": "Demo2"}])
        assert cleaned == []
        assert stats["dropped_invalid_url"] == 1

    def test_private_and_placeholder_urls_dropped(self):
        cleaned, stats = merge.clean_parses([
            {"type": 1, "url": "http://192.168.1.1/parse"},
            {"type": 1, "url": "https://example.com/parse"},
            {"type": 1, "url": "https://ok.example.org.evil.com/parse"},
        ])
        assert cleaned == []
        assert stats["dropped_loopback_private"] == 1
        assert stats["dropped_placeholder"] == 2

    def test_plain_http_public_parse_kept(self):
        cleaned, stats = merge.clean_parses(
            [{"type": 0, "url": "http://parse.abc-cdn.com/x"}])
        assert len(cleaned) == 1
        assert stats["output"] == 1


# ---------------------------------------------------------------------------
# lives_drop_reason — address governance categories
# ---------------------------------------------------------------------------

class TestLivesDropReason:
    @pytest.mark.parametrize("url", [
        "", "   ", None, 123, "ftp://a.com/x", "a.com/x", "http://",
        "https:///path-only",
    ])
    def test_invalid_url(self, url):
        assert merge.lives_drop_reason(url) == "invalid_url"

    @pytest.mark.parametrize("url", [
        "http://127.0.0.1/a", "http://192.168.0.1/", "http://10.0.0.5/",
        "http://172.16.0.9/", "http://[::1]/", "http://169.254.1.1/",
        "http://localhost/x", "http://foo.localhost/x",
        "http://nas.local/x", "http://box.lan/", "http://srv.internal/",
    ])
    def test_loopback_private(self, url):
        assert merge.lives_drop_reason(url) == "loopback_private"

    @pytest.mark.parametrize("url", [
        "http://example.com/x", "http://sub.example.org/",
        "https://yourdomain.com/", "http://www.your-domain.com/",
        "http://example.com.evil.com/",  # "example." bit anywhere
    ])
    def test_placeholder(self, url):
        assert merge.lives_drop_reason(url) == "placeholder"

    @pytest.mark.parametrize("url", [
        "https://live.fanmingming.com/tv/m3u/ipv6.m3u",
        "http://8.8.8.8/x",
        # proxy-wrapped: judged by the OUTER (public) host only
        "https://ghfast.top/https://raw.githubusercontent.com/a/b.m3u",
    ])
    def test_public_urls_kept(self, url):
        assert merge.lives_drop_reason(url) is None


# ---------------------------------------------------------------------------
# govern_lives with probing disabled — pure filtering path
# ---------------------------------------------------------------------------

class TestGovernLivesNoProbe:
    def test_filters_by_category_and_counts(self):
        candidates = [
            {"name": "ok", "url": "https://live.a.com/x.m3u"},
            {"name": "priv", "url": "http://192.168.1.1/x"},
            {"name": "ph", "url": "http://example.com/x"},
            {"name": "bad", "url": "notaurl"},
            "not-a-dict",
        ]
        kept, stats = merge.govern_lives(candidates, probe_enabled=False)
        assert [e["name"] for e in kept] == ["ok"]
        assert stats["input"] == 5
        assert stats["dropped_loopback_private"] == 1
        assert stats["dropped_placeholder"] == 1
        assert stats["dropped_invalid_url"] == 2
        assert stats["probe_skipped"] == 1
        assert stats["output"] == 1

    def test_empty_input(self):
        kept, stats = merge.govern_lives([], probe_enabled=False)
        assert kept == []
        assert stats["output"] == 0


# ---------------------------------------------------------------------------
# valid_cfg / load_cfg — source document shape
# ---------------------------------------------------------------------------

class TestValidCfg:
    @pytest.mark.parametrize("got,expected", [
        ({"sites": []}, True),
        ({"sites": [{"key": "a"}]}, True),
        ({"sites": {}}, False),
        ({"sites": None}, False),
        ({"error": "maintenance"}, False),   # maintenance payload
        ({"urls": []}, False),               # multi-config index
        ([], False),                          # JSON array
        (None, False),
        ("sites", False),
    ])
    def test_shape(self, got, expected):
        assert merge.valid_cfg(got) is expected


class TestLoadCfg:
    def test_plain_json(self):
        assert merge.load_cfg(b'{"sites": []}') == {"sites": []}

    def test_whole_line_comment_stripped(self):
        raw = b'// upstream comment\n{"sites": []}'
        assert merge.load_cfg(raw) == {"sites": []}

    def test_quoted_comment_line_is_not_stripped(self):
        # Guard (audit low-3): a // line containing quotes may be
        # string content; it must NOT be dropped, so this document
        # stays unparseable instead of being silently corrupted.
        raw = b'// "quoted" comment\n{"sites": []}'
        with pytest.raises(json.JSONDecodeError):
            merge.load_cfg(raw)

    def test_control_characters_in_strings_tolerated(self):
        # strict=False fallback: a literal tab inside a string value.
        assert merge.load_cfg(b'{"a": "x\ty"}') == {"a": "x\ty"}

    def test_invalid_utf8_bytes_ignored(self):
        assert merge.load_cfg(b'\xff\xfe{"sites": []}') == {"sites": []}


# ---------------------------------------------------------------------------
# relative references — _looks_like_rel_file / resolve_rel / resolve_site_refs
# ---------------------------------------------------------------------------

class TestLooksLikeRelFile:
    @pytest.mark.parametrize("value", [
        "./api/drpy2.min.js", "../lib/x.js", "api/x.js", "a/b/c.txt",
    ])
    def test_file_shapes(self, value):
        assert merge._looks_like_rel_file(value) is True

    @pytest.mark.parametrize("value", [
        "x.js",                 # bare filename: no dir component
        ".json/txt/ken.txt",    # format hint, NOT a path (documented)
        "https://a.com/x.js",   # absolute URL
        "csp_Xxx",              # engine name
        "", "   ", None, 123,
    ])
    def test_non_file_shapes(self, value):
        assert merge._looks_like_rel_file(value) is False


class TestResolveRel:
    BASE = "https://cfg.com/dir/config.json"

    def test_relative_resolved_against_serving_url(self):
        assert merge.resolve_rel("./a.js", self.BASE) == \
            "https://cfg.com/dir/a.js"
        assert merge.resolve_rel("api/x.js", self.BASE) == \
            "https://cfg.com/dir/api/x.js"
        assert merge.resolve_rel("../up.js", self.BASE) == \
            "https://cfg.com/up.js"

    def test_non_file_values_unchanged(self):
        assert merge.resolve_rel("token123", self.BASE) == "token123"
        assert merge.resolve_rel("https://a.com/x.js", self.BASE) == \
            "https://a.com/x.js"

    def test_no_base_unchanged(self):
        assert merge.resolve_rel("./a.js", "") == "./a.js"
        assert merge.resolve_rel("./a.js", None) == "./a.js"


class TestResolveSiteRefs:
    def test_api_jar_ext_resolved_others_untouched(self):
        s = {"key": "k", "api": "./api.js", "jar": "./j.jar",
             "ext": "rules/r.json", "name": "n"}
        out = merge.resolve_site_refs(s, "https://cfg.com/d/c.json")
        assert out["api"] == "https://cfg.com/d/api.js"
        assert out["jar"] == "https://cfg.com/d/j.jar"
        assert out["ext"] == "https://cfg.com/d/rules/r.json"
        assert s["api"] == "./api.js"  # original not mutated

    def test_non_string_fields_left_alone(self):
        s = {"api": "csp_X", "ext": {"token": "abc"}}
        out = merge.resolve_site_refs(s, "https://cfg.com/d/c.json")
        assert out["ext"] == {"token": "abc"}
        assert out["api"] == "csp_X"


# ---------------------------------------------------------------------------
# ext_digest / site_sig — jar-source dedupe identity
# ---------------------------------------------------------------------------

class TestExtDigest:
    def test_none_is_empty(self):
        assert merge.ext_digest(None) == ""

    def test_string_stripped_before_digest(self):
        assert merge.ext_digest(" abc ") == merge.ext_digest("abc")

    def test_known_sha1(self):
        assert merge.ext_digest("abc") == \
            "a9993e364706816aba3e25717850c26c9cd0d89d"

    def test_dict_key_order_irrelevant(self):
        assert merge.ext_digest({"b": 1, "a": 2}) == \
            merge.ext_digest({"a": 2, "b": 1})

    def test_any_content_difference_changes_digest(self):
        # Full-content digest, never truncated: two rule files that
        # differ anywhere MUST NOT collide.
        assert merge.ext_digest("rule-a") != merge.ext_digest("rule-b")
        assert merge.ext_digest({"a": 1}) != merge.ext_digest({"a": 2})


class TestSiteSig:
    def test_identical_sites_share_signature(self):
        s = {"api": "csp_X", "type": 3, "jar": "https://j.com/a.jar",
             "ext": "r1", "key": "k"}
        assert merge.site_sig(s, "") == merge.site_sig(dict(s), "")

    def test_same_engine_different_rules_are_different_sites(self):
        # THE wave3 dedupe fix: same api + jar but different ext must
        # both survive — the old api-only signature dropped one.
        a = {"api": "csp_X", "type": 3, "ext": "rule-1", "key": "k"}
        b = {"api": "csp_X", "type": 3, "ext": "rule-2", "key": "k"}
        assert merge.site_sig(a, "") != merge.site_sig(b, "")

    def test_different_key_is_different_site(self):
        a = {"api": "csp_X", "type": 3, "ext": "r", "key": "one"}
        b = {"api": "csp_X", "type": 3, "ext": "r", "key": "two"}
        assert merge.site_sig(a, "") != merge.site_sig(b, "")

    def test_different_type_is_different_site(self):
        a = {"api": "csp_X", "type": 3}
        b = {"api": "csp_X", "type": 4}
        assert merge.site_sig(a, "") != merge.site_sig(b, "")

    def test_spider_is_effective_jar_when_site_has_none(self):
        s = {"api": "csp_X", "type": 3, "ext": "r", "key": "k"}
        assert merge.site_sig(s, "https://j.com/spider.jar") != \
            merge.site_sig(s, "https://j.com/other.jar")
        assert merge.site_sig(s, "https://j.com/spider.jar") == \
            merge.site_sig({**s, "jar": "https://j.com/spider.jar"}, "")

    def test_jar_md5_suffix_not_part_of_identity(self):
        a = {"api": "csp_X", "type": 3, "jar": "https://j.com/a.jar;md5;AAA"}
        b = {"api": "csp_X", "type": 3, "jar": "https://j.com/a.jar;md5;BBB"}
        assert merge.site_sig(a, "") == merge.site_sig(b, "")


# ---------------------------------------------------------------------------
# site_addr_drop_reason — address governance for type>=2 sites
# ---------------------------------------------------------------------------

class TestSiteAddrDropReason:
    def test_private_api_dropped(self):
        s = {"api": "http://127.0.0.1:8080/vod"}
        assert merge.site_addr_drop_reason(s, "") == \
            ("api", "loopback_private")

    def test_placeholder_jar_via_spider_dropped(self):
        s = {"api": "csp_X"}
        assert merge.site_addr_drop_reason(
            s, "https://example.com/spider.jar") == ("jar", "placeholder")

    def test_non_http_api_not_judged(self):
        s = {"api": "csp_Xxx", "jar": ""}
        assert merge.site_addr_drop_reason(s, "") == (None, None)

    def test_invalid_url_reason_is_not_a_drop_here(self):
        # Only loopback/placeholder categories drop a site; a merely
        # unparseable api is some other layer's problem.
        s = {"api": "http://"}
        assert merge.site_addr_drop_reason(s, "") == (None, None)

    def test_public_api_and_jar_kept(self):
        s = {"api": "https://api.a.com/vod", "jar": "https://j.com/a.jar"}
        assert merge.site_addr_drop_reason(s, "") == (None, None)


# ---------------------------------------------------------------------------
# dep_urls_of — file dependencies of a site
# ---------------------------------------------------------------------------

class TestDepUrlsOf:
    def test_jar_pin_stripped(self):
        s = {"jar": "http://j.com/a.jar;md5;deadbeef"}
        assert merge.dep_urls_of(s) == ["http://j.com/a.jar"]

    def test_file_like_api_and_ext_included(self):
        s = {"api": "http://a.com/drpy2.min.js",
             "ext": "http://a.com/rules/r.json"}
        assert merge.dep_urls_of(s) == [
            "http://a.com/drpy2.min.js", "http://a.com/rules/r.json"]

    def test_cms_api_and_param_ext_not_dependencies(self):
        s = {"api": "https://a.com/api.php/provide/vod/",
             "ext": "token-string", "jar": "csp_local"}
        assert merge.dep_urls_of(s) == []

    def test_non_http_jar_not_a_dependency(self):
        assert merge.dep_urls_of({"jar": "./local.jar"}) == []
        assert merge.dep_urls_of({}) == []


# ---------------------------------------------------------------------------
# _dns_is_dead — temporary resolver failure is NOT death evidence
# ---------------------------------------------------------------------------

class TestDnsIsDead:
    @pytest.mark.parametrize("reason", [
        "Temporary failure in name resolution",
        "[Errno -3] Temporary failure in name resolution",
        "EAI_AGAIN",
    ])
    def test_temporary_failure_is_not_dead(self, reason):
        assert merge._dns_is_dead(reason) is False

    @pytest.mark.parametrize("reason", [
        "[Errno -2] Name or service not known",
        "getaddrinfo failed",
        "NameResolutionError: failed to resolve",
        "No address associated with hostname",
        "nodename nor servname provided, or not known",
    ])
    def test_permanent_failure_is_dead(self, reason):
        assert merge._dns_is_dead(reason) is True

    @pytest.mark.parametrize("reason", [
        "Connection refused", "timed out", "",
    ])
    def test_other_errors_are_not_dns_death(self, reason):
        assert merge._dns_is_dead(reason) is False


# ---------------------------------------------------------------------------
# _parse_is_pseudo — Demo/Web aggregator whitelist
# ---------------------------------------------------------------------------

class TestParseIsPseudo:
    @pytest.mark.parametrize("entry,expected", [
        ({"type": 3, "url": "Demo"}, True),
        ({"type": "3", "url": "Web"}, True),   # type normalised first
        ({"type": 3, "url": "demo"}, False),   # case-sensitive
        ({"type": 1, "url": "Demo"}, False),
        ({"url": "Demo"}, False),
        ({}, False),
    ])
    def test_whitelist(self, entry, expected):
        assert merge._parse_is_pseudo(entry) is expected


# ---------------------------------------------------------------------------
# _log_url — log lines never leak credentials
# ---------------------------------------------------------------------------

class TestLogUrl:
    def test_userinfo_stripped(self):
        assert merge._log_url("http://user:pass@example.com:8080/p?q=1") == \
            "http://example.com:8080/p?q=1"

    def test_fragment_dropped_and_truncated(self):
        out = merge._log_url("http://a.com/" + "x" * 200 + "#frag")
        assert len(out) == 80
        assert "#" not in out

    def test_plain_url_unchanged(self):
        assert merge._log_url("https://a.com/x") == "https://a.com/x"


# ---------------------------------------------------------------------------
# idn / _ascii_url — non-ASCII URLs made requestable
# ---------------------------------------------------------------------------

class TestIdnAndAsciiUrl:
    def test_idn_punycode_host(self):
        assert merge.idn("https://我不是.摸鱼儿.top") == \
            "https://xn--ihqu10cn4c.xn--v4q818bf34b.top"

    def test_ascii_url_encodes_host_and_path(self):
        assert merge._ascii_url("http://例子.com/直播/list.m3u") == \
            "http://xn--fsqu00a.com/%E7%9B%B4%E6%92%AD/list.m3u"

    def test_ascii_url_does_not_double_encode(self):
        assert merge._ascii_url("http://a.com/%E7%9B%B4/x.m3u") == \
            "http://a.com/%E7%9B%B4/x.m3u"


# ---------------------------------------------------------------------------
# govern_jar / collect_jar_pins — jar pin governance
# (JAR_PINS is reset by the autouse fixture above)
# ---------------------------------------------------------------------------

class TestGovernJar:
    def test_http_jar_without_pin_dropped(self):
        ns = {"key": "k", "jar": "http://j.com/a.jar"}
        assert merge.govern_jar(ns) is False

    def test_https_jar_without_pin_kept(self):
        ns = {"key": "k", "jar": "https://j.com/a.jar"}
        assert merge.govern_jar(ns) is True
        assert ns["jar"] == "https://j.com/a.jar"

    def test_http_jar_with_pin_kept_and_pin_learned(self):
        ns = {"key": "k", "jar": "http://j.com/a.jar;md5;ABC123"}
        assert merge.govern_jar(ns) is True
        assert merge.JAR_PINS["http://j.com/a.jar"] == "abc123"

    def test_unpinned_occurrence_inherits_known_pin(self):
        merge.JAR_PINS["http://j.com/a.jar"] = "abc123"
        ns = {"key": "k", "jar": "http://j.com/a.jar"}
        assert merge.govern_jar(ns) is True
        assert ns["jar"] == "http://j.com/a.jar;md5;abc123"

    def test_conflicting_pin_unified_to_first_seen(self):
        merge.JAR_PINS["https://j.com/a.jar"] = "first00"
        ns = {"key": "k", "jar": "https://j.com/a.jar;md5;second0"}
        assert merge.govern_jar(ns) is True
        assert ns["jar"] == "https://j.com/a.jar;md5;first00"

    def test_non_http_jar_untouched(self):
        for jar in ("./local.jar", "csp_engine", ""):
            ns = {"key": "k", "jar": jar}
            assert merge.govern_jar(ns) is True
            assert ns["jar"] == jar

    def test_missing_jar_untouched(self):
        assert merge.govern_jar({"key": "k"}) is True


class TestCollectJarPins:
    def test_first_seen_pin_wins_across_configs(self):
        cfgs = [
            ("a", {"spider": "http://j.com/s.jar;md5;SPIDER1",
                   "sites": [{"jar": "http://j.com/a.jar;md5;FIRST"}]}, ""),
            ("b", {"sites": [{"jar": "http://j.com/a.jar;md5;SECOND"},
                             {"jar": "http://j.com/s.jar;md5;OTHER"}]}, ""),
        ]
        merge.collect_jar_pins(cfgs)
        assert merge.JAR_PINS["http://j.com/a.jar"] == "first"
        assert merge.JAR_PINS["http://j.com/s.jar"] == "spider1"

    def test_precollection_makes_order_irrelevant(self):
        # Regression (audit 2026-11-23): an unpinned http jar whose
        # pinned twin appears in a LATER config must still inherit.
        cfgs = [
            ("a", {"sites": [{"key": "k", "jar": "http://j.com/a.jar"}]}, ""),
            ("b", {"sites": [{"jar": "http://j.com/a.jar;md5;PIN9"}]}, ""),
        ]
        merge.collect_jar_pins(cfgs)
        ns = {"key": "k", "jar": "http://j.com/a.jar"}
        assert merge.govern_jar(ns) is True
        assert ns["jar"] == "http://j.com/a.jar;md5;pin9"


# ---------------------------------------------------------------------------
# 2026-12-02 audit fixes — seed table, host fold, lives fixup,
# parses probe governance (disabled path only: no network here)
# ---------------------------------------------------------------------------

class TestSeedTable20261202:
    def test_baidu_seed_present(self):
        seeds = {k: a for k, _n, a in merge.SEED_SITES}
        assert seeds["bdzy"] == \
            "https://api.apibdzy.com/api.php/provide/vod/"

    def test_uku_seed_uses_new_host(self):
        seeds = {k: a for k, _n, a in merge.SEED_SITES}
        assert seeds["ukzy"].startswith("https://api.ukuapi88.com/")


class TestProbeKeyHostFold:
    def test_retired_uku_host_folds_onto_successor(self):
        assert merge.probe_key(
            "https://api.ukuapi.com/api.php/provide/vod/") == \
            merge.probe_key(
                "https://api.ukuapi88.com/api.php/provide/vod/")

    def test_other_hosts_untouched(self):
        assert merge.probe_key("https://api.ukuapi88.com/vod/?ac=list") == \
            "https://api.ukuapi88.com/vod"


class TestFixupLives:
    NIGX = ("https://down.nigx.cn/raw.githubusercontent.com/"
            "Kimentanm/aptv/master/m3u/iptv.m3u")
    RAW = ("https://raw.githubusercontent.com/"
           "Kimentanm/aptv/master/m3u/iptv.m3u")

    def test_proxy_wrapped_playlist_rewritten_and_merged(self):
        out = merge.fixup_lives([
            {"name": "Gather「果」", "url": self.NIGX},
            {"name": "Kimentanm", "url": self.NIGX},
            {"name": "other", "url": "https://live.a.com/x.m3u"},
        ])
        assert [e["name"] for e in out] == ["Kimentanm", "other"]
        assert out[0]["url"] == self.RAW

    def test_unrelated_entries_pass_through_untouched(self):
        entries = [{"name": "a", "url": "https://live.a.com/x.m3u"},
                   "not-a-dict"]
        assert merge.fixup_lives(entries) == entries


class TestGovernParsesNoProbe:
    def test_probe_disabled_keeps_everything(self):
        parses = [{"name": "a", "url": "https://jx.a.com/?url="},
                  {"name": "Demo", "type": 3, "url": "Demo"}]
        kept, stats = merge.govern_parses(parses, probe_enabled=False)
        assert kept == parses
        assert stats["probe_skipped"] == 2
        assert stats["output"] == 2


# ---------------------------------------------------------------------------
# 2026-12-02 外来清单核查并入 — new seed group + categories liveness
# (pure parts only: body verdicts and the health state transition)
# ---------------------------------------------------------------------------

class TestSeedTableExternal20261202:
    # 2026-12-30 死种子剔除后现行名单（四九/奇虎/可可/卧龙/金蝉/
    # 小绵阳/熊掌已删，见 TestSeedTable20261230）
    NEW_KEYS = ["xhzy", "fszy", "hyzy", "dytt",
                "tyzy", "xlzy", "xh4k",
                "ryzy", "zy360", "mxmv"]

    def test_seventeen_new_seeds_present(self):
        keys = [k for k, _n, _a in merge.SEED_SITES]
        for k in self.NEW_KEYS:
            assert k in keys
        assert len(keys) == 15 + 10 + 7 + 1  # 原15 + 外来现行10 + 12-30补强7 + 2027-01-01 DD资源1

    def test_chulian_official_source_not_merged(self):
        # 用户拍板：初恋官源（官源类、播放待验）本轮不并。
        apis = [a for _k, _n, a in merge.SEED_SITES]
        assert not any("adminqt.cn" in a for a in apis)

    def test_seed_keys_and_probe_keys_unique(self):
        keys = [k for k, _n, _a in merge.SEED_SITES]
        assert len(keys) == len(set(keys))
        pks = [merge.probe_key(a) for _k, _n, a in merge.SEED_SITES]
        assert len(pks) == len(set(pks))

    def test_xiaohu_seed_host_is_idna_encoded(self):
        seeds = {k: a for k, _n, a in merge.SEED_SITES}
        assert seeds["xhzy"].startswith("http://c.xn--")
        assert seeds["xhzy"].endswith(".icu/api.php/provide/vod/")

    def test_mingxing_mv_seed_uses_source_name(self):
        seeds = {k: (n, a) for k, n, a in merge.SEED_SITES}
        assert seeds["mxmv"] == ("明星MV", "https://mv.wogg.link/mv/vod")


class TestCatBodyVerdict:
    def test_sites_config_is_alive(self):
        v, _ = merge._cat_body_verdict(b'{"sites": [], "parses": []}')
        assert v == "alive"

    def test_urls_config_is_alive(self):
        v, _ = merge._cat_body_verdict('{"urls": [{"name": "x"}]}')
        assert v == "alive"

    def test_html_portal_is_dead(self):
        v, _ = merge._cat_body_verdict(
            b"<!DOCTYPE html><html><body>portal</body></html>")
        assert v == "dead"

    def test_empty_body_is_uncertain(self):
        assert merge._cat_body_verdict(b"  ")[0] == "uncertain"

    def test_opaque_shell_body_is_uncertain(self):
        # 加密壳的响应不是 JSON 也不是 HTML：无法从 runner 判定，
        # 绝不能算失败。
        assert merge._cat_body_verdict(b"aGVsbG8td29ybGQ=")[0] == \
            "uncertain"

    def test_json_without_structure_is_uncertain(self):
        assert merge._cat_body_verdict(
            b'{"msg": "maintenance"}')[0] == "uncertain"

    def test_sites_not_a_list_is_uncertain(self):
        assert merge._cat_body_verdict(
            b'{"sites": null}')[0] == "uncertain"


class TestUpdateCategoriesHealth:
    def test_alive_clears_counter(self):
        new, removed = merge.update_categories_health(
            {"u": 1}, {"u": "alive"})
        assert new == {} and removed == []

    def test_uncertain_leaves_counter_untouched(self):
        new, removed = merge.update_categories_health(
            {"u": 1}, {"u": "uncertain"})
        assert new == {"u": 1} and removed == []

    def test_first_dead_increments(self):
        new, removed = merge.update_categories_health(
            {}, {"u": "dead"})
        assert new == {"u": 1} and removed == []

    def test_second_consecutive_dead_removes(self):
        new, removed = merge.update_categories_health(
            {"u": 1}, {"u": "dead"})
        assert new == {} and removed == ["u"]

    def test_dead_after_uncertain_gap_still_counts(self):
        # uncertain 不清零：上一轮 dead、本轮 uncertain、下轮 dead
        # 仍是两次确认失败（中间只是没法判定，不是活过来）。
        new, removed = merge.update_categories_health(
            {"u": 1}, {"u": "dead"})
        assert removed == ["u"]

    def test_counters_for_gone_urls_are_pruned(self):
        new, removed = merge.update_categories_health(
            {"gone": 1, "u": 0}, {"u": "alive"})
        assert new == {} and removed == []

    def test_mixed_run(self):
        new, removed = merge.update_categories_health(
            {"a": 1, "b": 1},
            {"a": "dead", "b": "alive", "c": "dead", "d": "uncertain"})
        assert removed == ["a"]
        assert new == {"c": 1}


class TestIriToUri:
    def test_chinese_path_percent_encoded(self):
        u = merge._iri_to_uri("https://17264.kstore.space/哈基米.png")
        assert "%E5" in u and "哈" not in u
        assert u.startswith("https://17264.kstore.space/")

    def test_chinese_host_idna_encoded(self):
        u = merge._iri_to_uri("http://宝盒接口.top")
        assert u.startswith("http://xn--")

    def test_existing_escapes_and_ascii_untouched(self):
        u = "https://a.com/x%20y?q=1&r=%E4%B8%AD"
        assert merge._iri_to_uri(u) == u

    def test_port_and_query_preserved(self):
        u = merge._iri_to_uri("http://a.com:8080/p?ac=list")
        assert u == "http://a.com:8080/p?ac=list"


class TestCategoriesDedupe:
    def test_chinese_host_and_punycode_are_one_subscription(self):
        entries = [
            {"name": "宝盒", "url": "http://宝盒接口.top"},
            {"name": "宝盒接口（lhw828 收录）",
             "url": "http://xn--6orr3pi6g9uu.top"},
            {"name": "宝盒备用",
             "url": "https://cdn.jsdelivr.net/gh/guot55/yg@main/pg/bh.json"},
        ]
        kept, dropped = merge._categories_dedupe(entries)
        assert [e["name"] for e in kept] == ["宝盒", "宝盒备用"]
        assert dropped == ["宝盒接口（lhw828 收录）"]

    def test_root_slash_and_bare_host_dedupe(self):
        entries = [{"name": "a", "url": "https://a.com"},
                   {"name": "b", "url": "https://a.com/"}]
        kept, dropped = merge._categories_dedupe(entries)
        assert [e["name"] for e in kept] == ["a"]
        assert dropped == ["b"]

    def test_distinct_paths_and_non_http_entries_kept(self):
        entries = [{"name": "a", "url": "https://a.com/x.json"},
                   {"name": "b", "url": "https://a.com/y.json"},
                   {"name": "c", "url": "not-a-url"},
                   {"name": "d"}]
        kept, dropped = merge._categories_dedupe(entries)
        assert kept == entries
        assert dropped == []


class TestCatBodyVerdictJsonc:
    def test_comment_header_config_is_alive(self):
        body = ('// box.json\n// 说明：自动生成\n'
                '{"sites": [{"key": "a"}], "parses": []}').encode()
        assert merge._cat_body_verdict(body)[0] == "alive"

    def test_trailing_comma_config_is_alive(self):
        body = b'{"sites": [{"key": "a",}], "lives": [],}'
        assert merge._cat_body_verdict(body)[0] == "alive"

    def test_urls_array_sniff_is_alive(self):
        body = b'prefix {"urls": [ {"name": "x"} ]} suffix'
        assert merge._cat_body_verdict(body)[0] == "alive"

    def test_word_sites_without_array_key_stays_uncertain(self):
        body = b'{"msg": "no sites configured yet"}'
        assert merge._cat_body_verdict(body)[0] == "uncertain"


# ---------------------------------------------------------------------------
# 总和版 (tvbox-all) same-run mirror: build / sync / atomic write
# ---------------------------------------------------------------------------

class TestAllOutput:
    def _final(self):
        return {"spider": "https://example.com/spider.jar",
                "wallpaper": "https://t.mwm.moe/pc/",
                "lives": [{"name": "L1",
                           "url": "https://example.com/l.m3u"}],
                "sites": [{"key": "a", "name": "A", "type": 0,
                           "api": "https://example.com/a"},
                          {"key": "b", "name": "B", "type": 1,
                           "api": "https://example.com/b"}],
                "parses": [{"name": "P1", "type": 0,
                            "url": "https://example.com/p"}],
                "flags": [], "ads": []}

    def test_build_all_config_mirrors_counts(self):
        final = self._final()
        cfg = merge.build_all_config(final)
        assert cfg is not final
        assert len(cfg["sites"]) == len(final["sites"]) == 2
        assert len(cfg["parses"]) == len(final["parses"]) == 1
        assert len(cfg["lives"]) == len(final["lives"]) == 1
        assert cfg["spider"] == final["spider"]

    def test_build_all_config_rejects_non_dict(self):
        assert merge.build_all_config(None) is None
        assert merge.build_all_config([1, 2]) is None
        assert merge.build_all_config("x") is None

    def test_sync_all_output_writes_valid_json(self, tmp_path):
        path = tmp_path / "tvbox-all.json"
        assert merge.sync_all_output(self._final(), str(path)) is True
        got = json.loads(path.read_text(encoding="utf-8"))
        assert len(got["sites"]) == 2
        assert len(got["parses"]) == 1
        assert len(got["lives"]) == 1
        assert got["spider"] == "https://example.com/spider.jar"

    def test_sync_all_output_abort_writes_nothing(self, tmp_path):
        path = tmp_path / "tvbox-all.json"
        assert merge.sync_all_output(None, str(path)) is False
        assert not path.exists()

    def test_sync_all_output_incomplete_writes_nothing(self, tmp_path):
        path = tmp_path / "tvbox-all.json"
        bad = self._final()
        del bad["parses"]
        assert merge.sync_all_output(bad, str(path)) is False
        assert not path.exists()
        bad2 = self._final()
        bad2["spider"] = ""
        assert merge.sync_all_output(bad2, str(path)) is False
        assert not path.exists()

    def test_atomic_write_failure_keeps_previous(self, tmp_path):
        path = tmp_path / "tvbox-all.json"
        assert merge.sync_all_output(self._final(), str(path)) is True
        before = path.read_bytes()
        # Block the temp path with a directory so the write fails;
        # the previously written file must survive untouched.
        (tmp_path / "tvbox-all.json.tmp").mkdir()
        assert merge.sync_all_output(self._final(), str(path)) is False
        assert path.read_bytes() == before


# ---------------------------------------------------------------------------
# 画质诚实口径 + 实测证据（2026-12-12）
# ---------------------------------------------------------------------------
class TestHonestNameAndEvidence:
    def test_4k_claim_renamed(self):
        merge.RENAMED_QUALITY_CLAIMS.clear()
        assert merge.honest_name("👽️┆玩偶┆4K") == "👽️┆玩偶┆网盘"
        assert merge.honest_name("某站2160P") == "某站网盘"
        assert merge.honest_name("普通影视") == "普通影视"
        assert len(merge.RENAMED_QUALITY_CLAIMS) == 2

    def test_build_evidence_in_out(self):
        md, ev = merge.build_evidence(
            "2026-12-12",
            [{"key": "a", "name": "甲"}, {"key": "b", "name": "乙"}],
            [{"key": "a", "name": "甲"}, {"key": "c", "name": "丙"}],
            {"seed": 2}, {"x": "alive", "y": "dead", "z": "uncertain"},
            23, 8, [("玩偶4K", "玩偶网盘")])
        assert ev["in_out"] == {"in": ["乙"], "out": ["丙"]}
        assert ev["cms_probe"]["verdicts"] == {
            "alive": 1, "dead": 1, "uncertain": 1}
        assert "玩偶4K" in md and ev["counts"]["sites"] == 2

    def test_build_evidence_cms_uncertain_dead_names(self):
        # CMS 探活只报计数查不出是哪几家：不确定映射回站名，
        # 判死不在成品的只露 host+path（不带 query）。
        sites = [{"key": "a", "name": "甲站", "type": 1,
                  "api": "https://a.example/api.php/provide/vod/"}]
        verdicts = {merge.probe_key(sites[0]["api"]): "uncertain",
                    "https://dead.example/api.php/provide/vod/?k=secret":
                        "dead"}
        md, ev = merge.build_evidence(
            "2027-01-02", sites, [], {}, verdicts, 0, 0, [])
        assert ev["cms_probe"]["uncertain_names"] == ["甲站"]
        assert ev["cms_probe"]["dead_names"] == [
            "dead.example/api.php/provide/vod/"]
        assert "甲站" in md and "secret" not in md

    def test_build_evidence_categories_uncertain_names(self):
        cats = {"probed": 3, "alive": 1, "uncertain": 1,
                "dead_confirmed": 1, "removed": [],
                "uncertain_names": ["不确定甲"], "dead_names": ["死乙"]}
        md, ev = merge.build_evidence(
            "2027-01-02", [], [], {}, {}, 0, 0, [], categories=cats)
        assert ev["categories_probe"]["uncertain_names"] == ["不确定甲"]
        assert "不确定甲" in md and "死乙" in md


# ---------------------------------------------------------------------------
# SSRF address guard (2026-12-17 audit): type 0/1 CMS apis skipped
# site_addr_drop_reason, and probes followed redirects unchecked.
# Blocked URLs are refused before connecting, so these tests still
# touch no network.
# ---------------------------------------------------------------------------

class TestSsrfAddressGuard:
    @pytest.mark.parametrize("url", [
        "http://127.0.0.1/api", "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/x", "http://192.168.1.1/x", "http://[::1]/x",
        # inet_aton spellings of 127.0.0.1 resolvers still accept
        "http://127.1/x", "http://0x7f000001/x", "http://2130706433/x",
        "http://0177.0.0.1/x",
        # trailing-dot hostnames resolve the same
        "http://localhost./x", "http://127.0.0.1./x",
        # CGNAT shared space, IPv4-mapped loopback
        "http://100.64.0.1/x", "http://[::ffff:127.0.0.1]/x",
    ])
    def test_nonpublic_spellings_blocked(self, url):
        assert merge.lives_drop_reason(url) == "loopback_private"

    @pytest.mark.parametrize("url", [
        "https://8.8.8.8/x", "http://103.217.190.91/x",
        "https://api.a.com/vod",
    ])
    def test_public_kept(self, url):
        assert merge.lives_drop_reason(url) is None

    @pytest.mark.parametrize("t", [0, 1, 3])
    def test_site_addr_check_covers_every_type(self, t):
        s = {"type": t, "api": "http://127.0.0.1:8080/vod"}
        assert merge.site_addr_drop_reason(s, "") == \
            ("api", "loopback_private")

    def test_cms_private_api_is_dead_not_uncertain(self):
        # Used to be probed, verdict "uncertain", site shipped.
        verdict, _ = merge._cms_attempt("http://127.0.0.1:9/api")
        assert verdict == "dead"
        verdict, _ = merge._cms_attempt(
            "http://169.254.169.254/latest/meta-data/")
        assert verdict == "dead"

    def test_cat_private_url_is_dead(self):
        verdict, _ = merge._cat_attempt("http://10.0.0.1/x.json")
        assert verdict == "dead"

    def test_dep_private_initial_is_uncertain_not_probed(self):
        # App-local ext service (127.0.0.1:9978) ships legitimately:
        # never probed from the runner, never a reason to drop.
        verdict, detail = merge._dep_attempt(
            "http://127.0.0.1:9978/file/fatcat/kk.txt")
        assert verdict == "uncertain"
        assert "not probed" in detail

    def test_urlopen_refuses_blocked_initial_url(self):
        import urllib.request
        for url in ("http://127.0.0.1/x", "ftp://8.8.8.8/x",
                    "file:///etc/passwd"):
            with pytest.raises(merge._BlockedURL):
                merge.urlopen(urllib.request.Request(url), timeout=1)

    def test_redirect_to_private_blocked_public_allowed(self):
        import urllib.request
        handler = merge._SafeRedirectHandler()
        req = urllib.request.Request("https://a.com/x",
                                     headers={"User-Agent": "t"})
        for target in ("http://127.0.0.1/admin",
                       "http://169.254.169.254/latest/meta-data/",
                       "//10.0.0.1/x", "ftp://b.com/y"):
            with pytest.raises(merge._BlockedURL) as ei:
                handler.redirect_request(req, None, 302, "Found",
                                         {}, target)
            assert ei.value.redirect is True
        ok = handler.redirect_request(req, None, 302, "Found", {},
                                      "https://b.com/y")
        assert ok.full_url == "https://b.com/y"
        rel = handler.redirect_request(req, None, 302, "Found", {},
                                       "/relative")
        assert rel.full_url == "https://a.com/relative"

    @pytest.mark.parametrize("attempt,url", [
        ("_cms_attempt", "https://a.com/api"),
        ("_dep_attempt", "https://a.com/x.js"),
        ("_cat_attempt", "https://a.com/x.json"),
    ])
    def test_blocked_redirect_is_dead_candidate(self, monkeypatch,
                                                attempt, url):
        def raiser(req, timeout=None):
            raise merge._BlockedURL("redirect to blocked",
                                    redirect=True)
        monkeypatch.setattr(merge, "urlopen", raiser)
        verdict, _ = getattr(merge, attempt)(url)
        assert verdict == "dead"

    def test_fetch_blocked_not_retried(self, monkeypatch):
        calls = []

        def raiser(req, timeout=None):
            calls.append(1)
            raise merge._BlockedURL("blocked address")
        monkeypatch.setattr(merge, "urlopen", raiser)
        with pytest.raises(merge._BlockedURL):
            merge.fetch("https://a.com/x.json")
        assert len(calls) == 1


class TestSsrfSameClassRecheck:
    """2026-12-17 full-repo recheck: ext URLs, global spider,
    lives epg/logo, lives/parses redirect verdicts."""

    def test_ext_private_dropped_app_local_exempt(self):
        base = {"type": 3, "api": "csp_X"}
        assert merge.site_addr_drop_reason(
            {**base, "ext": "http://169.254.169.254/rule.json"},
            "") == ("ext", "loopback_private")
        assert merge.site_addr_drop_reason(
            {**base, "ext": {"site": ["https://a.com/x",
                                      "http://10.0.0.1/y"]}},
            "") == ("ext", "loopback_private")
        # app-local file service ships legitimately
        assert merge.site_addr_drop_reason(
            {**base, "ext": "http://127.0.0.1:9978/file/fatcat/kk.txt"},
            "") == (None, None)
        assert merge.site_addr_drop_reason(
            {**base, "ext": "plain-token"}, "") == (None, None)

    def test_global_spider_private_blocked(self):
        assert merge.spider_addr_blocked(
            "http://127.0.0.1/spider.jar;md5;abc") is True
        assert merge.spider_addr_blocked(
            "https://169.254.169.254/spider.jar") is True
        assert merge.spider_addr_blocked(
            "https://a.com/spider.jar;md5;abc") is False

    def test_lives_private_epg_stripped_playlist_kept(self):
        kept, stats = merge.govern_lives(
            [{"name": "x", "url": "https://a.com/x.m3u",
              "epg": "http://192.168.1.1/epg.xml",
              "logo": "https://a.com/logo.png"}],
            probe_enabled=False)
        assert len(kept) == 1
        assert "epg" not in kept[0]
        assert kept[0]["logo"] == "https://a.com/logo.png"
        assert stats["stripped_epg_logo"] == 1

    def test_live_and_parse_blocked_redirect_dead(self, monkeypatch):
        def raiser(req, timeout=None):
            raise merge._BlockedURL("redirect to blocked",
                                    redirect=True)
        monkeypatch.setattr(merge, "urlopen", raiser)
        assert merge._parse_attempt("https://a.com/parse")[0] == "dead"
        assert merge._live_attempt(
            "https://a.com/x.m3u", "", 4)[0] == "dead"


# ---------------------------------------------------------------------------
# 2026-12-30 全网 CMS 扫描补强 + 直播多上游 + 成人守卫 + 禁搜标记
# ---------------------------------------------------------------------------

class TestSeedTable20261230:
    def test_strong_seeds_added_dead_removed(self):
        keys = [k for k, _n, _a in merge.SEED_SITES]
        for k in ("jjzy", "xgzy", "jlzy", "iqzy", "jyzy", "subo", "wjzy"):
            assert k in keys
        for k in ("sjzy", "qhzy", "kkzy", "xzzy", "xmy", "wlzy", "jczy"):
            assert k not in keys

    def test_dd_seed_added_20270101(self):
        seeds = {k: a for k, _n, a in merge.SEED_SITES}
        assert seeds["ddzy"] == "https://dd.jzcbed.xyz/api.php/provide/vod/"

    def test_tianya_uses_current_host(self):
        seeds = {k: a for k, _n, a in merge.SEED_SITES}
        assert seeds["tyzy"].startswith("https://tyyszyapi.com/")

    def test_no_search_hosts(self):
        assert merge.is_no_search_api("https://sdzyapi.com/api.php/provide/vod/")
        assert merge.is_no_search_api("https://tyyszyapi.com/api.php/provide/vod/")
        assert merge.is_no_search_api("https://api.wujinapi.net/api.php/provide/vod/")
        assert merge.is_no_search_api("https://caiji.kuaichezy.org/api.php/provide/vod/")
        assert not merge.is_no_search_api("https://api.guangsuapi.com/api.php/provide/vod/")
        assert not merge.is_no_search_api("")


class TestAdultGuard:
    def test_adult_name_and_api_dropped(self):
        assert merge.adult_drop_reason({"name": "成人专区", "api": "https://a.com/vod"})
        assert merge.adult_drop_reason({"name": "黄色仓库", "api": "https://a.com/vod"})
        assert merge.adult_drop_reason({"name": "某站", "api": "https://a.com/adult/vod"})
        assert merge.adult_drop_reason(
            {"name": "x", "api": "https://example.com/m3u/Adult.m3u"})

    def test_normal_sites_kept(self):
        # 普通 CMS 站名不含成人词不误杀（站内伦理分类不看站名判定）
        assert merge.adult_drop_reason(
            {"name": "光速资源", "key": "gszy",
             "api": "https://api.guangsuapi.com/api.php/provide/vod/"}) is None
        assert merge.adult_drop_reason({"name": "伦理剧场", "api": "https://a.com/vod"}) is None
        for _k, n, a in merge.SEED_SITES:
            assert merge.adult_drop_reason({"name": n, "key": _k, "api": a}) is None

    def test_shipped_categories_pass_adult_guard(self):
        # 2027-01-01 晚事故：新收 3 条分类版条目名带「成人站 0」，
        # 成人守卫把它们整条删掉并改写分类文件，又因 changed
        # 没算 adult_entries 留下未暂存改动，Commit 步 pull
        # --rebase 连败 3 次。现行分类版每条都必须过守卫，
        # 条目名里不许出现成人词（哪怕是「成人站 0」这种声明）。
        cats = json.loads(
            (REPO_ROOT / "tvbox-categories.json").read_text(
                encoding="utf-8"))["urls"]
        assert cats
        for e in cats:
            assert merge.adult_drop_reason(
                {"name": e.get("name"), "key": "",
                 "api": e.get("url")}) is None, e.get("name")

    def test_clean_sites_drops_adult_and_records(self):
        merge.ADULT_DROPPED.clear()
        out = merge.clean_sites({"sites": [
            {"key": "a", "name": "成人站", "type": 1, "api": "https://a.com/vod"},
            {"key": "b", "name": "正常站", "type": 1, "api": "https://b.com/vod"}]})
        assert [s["key"] for s in out] == ["b"]
        assert merge.ADULT_DROPPED == ["成人站"]

    def test_seed_lives_zero_adult_and_expanded(self):
        assert len(merge.SEED_LIVES) == 10
        for e in merge.SEED_LIVES:
            assert merge.lives_drop_reason(e["url"]) is None
        assert merge.lives_drop_reason(
            "https://example.com/m3u/Adult.m3u"
        ) == "adult_public"


class TestSyncReadmeLists:
    """README 收录名单随成品同步（2027-01-01 审计：标题 268、
    展开名单只剩 196 个旧名）。"""

    SAMPLE = (
        "- **sites（站点）**：9 条（上限 300）——采集站（走资源站接口的）"
        "9 个 + 爬虫站（走解析规则抓取的）9 个\n"
        "- **parses（解析线路）**：9 条解析\n"
        "共 **1 个站点**、**1 条解析线路**、**1 个直播源**\n\n"
        "### 采集站（1 个，完整名单随管线每日同步）\n\n旧采集\n\n"
        "### 爬虫站点（1 个）\n\n<details>\n"
        "<summary>展开完整名单（影视）</summary>\n\n旧爬虫\n\n</details>\n\n"
        "### 解析线路（1 条）\n\n旧解析\n\n"
        "### 直播源（1 个）\n\n旧直播\n")

    def test_regenerates_counts_and_lists(self):
        out = merge.sync_readme_lists(
            self.SAMPLE,
            [{"name": "采集甲", "type": 1},
             {"name": "爬虫乙", "type": 3},
             {"name": "爬虫丙", "type": 3}],
            [{"name": "解析甲"}, {"name": "解析乙"}],
            [{"name": "直播甲"}])
        assert "**sites（站点）**：3 条" in out
        assert "采集站（走资源站接口的）1 个 + 爬虫站（走解析规则抓取的）2 个" in out
        assert "**parses（解析线路）**：2 条" in out
        assert "共 **3 个站点**、**2 条解析线路**、**1 个直播源**" in out
        assert "### 采集站（1 个" in out and "采集甲" in out
        assert "### 爬虫站点（2 个）" in out
        assert "爬虫乙、爬虫丙" in out
        assert "旧爬虫" not in out and "旧采集" not in out
        assert "解析甲、解析乙" in out and "直播甲" in out

    def test_idempotent_and_missing_section_noop(self):
        sites = [{"name": "采集甲", "type": 1}]
        once = merge.sync_readme_lists(self.SAMPLE, sites, [], [])
        assert merge.sync_readme_lists(once, sites, [], []) == once
        assert merge.sync_readme_lists("无关文本", sites, [], []) == "无关文本"
        assert merge.sync_readme_lists(self.SAMPLE, [], [], []) == self.SAMPLE
