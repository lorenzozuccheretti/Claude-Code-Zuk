from sf_radar.textutil import canonical_url, html_to_text, normalize_title, strip_publisher_suffix


def test_canonical_url_drops_tracking_fragment_and_trailing_slash():
    a = canonical_url("https://WWW.Salesforce.com/news/stories/x/?bc=OTH&utm_source=rss#top")
    b = canonical_url("https://www.salesforce.com/news/stories/x")
    assert a == b


def test_canonical_url_keeps_meaningful_params_sorted():
    assert canonical_url("https://h.com/a?type=1&id=9") == "https://h.com/a?id=9&type=1"


def test_normalize_title_matches_across_quote_styles_and_case():
    assert normalize_title("Salesforce’s “New” Pricing!") == normalize_title("salesforce's \"new\" pricing")


def test_strip_publisher_suffix():
    assert strip_publisher_suffix("Big news - Salesforce Ben", "Salesforce Ben") == "Big news"
    assert strip_publisher_suffix("Schedule Visits | Hjælp til Salesforce - Salesforce", "Salesforce") == "Schedule Visits"
    assert strip_publisher_suffix("- Salesforce Ben", "Salesforce Ben") == ""
    assert strip_publisher_suffix("Spring '27 - What changes", None) == "Spring '27 - What changes"


def test_html_to_text_removes_scripts_and_blank_lines():
    html = "<p>Hello <b>there</b></p><script>x()</script>\n\n<p>Bye</p>"
    assert html_to_text(html) == "Hello\nthere\nBye"
    assert html_to_text(None) is None
