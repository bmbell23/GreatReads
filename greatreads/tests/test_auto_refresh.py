import re


def test_page_carries_the_build_the_server_reports(client):
    # #482: an open page reloads when these two differ, so a fresh one must match.
    html = client.get("/library").text
    assert "/js/auto_refresh.js" in html
    page = re.search(r'GR_PAGE_BUILD = "([^"]+)"', html).group(1)
    assert page == client.get("/api/build-time").json()["built"]
