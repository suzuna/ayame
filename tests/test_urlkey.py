from ayame.urlkey import url_key


def test_url_key_ignores_scheme_and_host_case():
    assert url_key("http://Example.com/feed") == url_key("https://example.com/feed")
    assert url_key("https://example.com/feed") != url_key("https://example.com/feed/")
    assert url_key("https://example.com/feed?a=1") != url_key(
        "https://example.com/feed?a=2"
    )
    assert url_key("https://example.com:8443/feed") != url_key(
        "https://example.com/feed"
    )
    assert url_key("https://example.com/Feed") != url_key("https://example.com/feed")


def test_url_key_empty_path_is_the_root():
    assert url_key("https://example.com") == url_key("https://example.com/")
    assert url_key("https://example.com?a=1") == url_key("https://example.com/?a=1")
    assert url_key("https://example.com:8443") == url_key("https://example.com:8443/")
    assert url_key("https://example.com/") != url_key("https://example.com//")
