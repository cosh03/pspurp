

def test_latest_release_found_when_list_lags():
    """GitHub's release list can lag behind a new release; /releases/latest is merged in."""
    import json
    from pspurp.core import updates
    old = [{"tag_name": "v0.2.0", "assets": []}]
    new = {"tag_name": "v0.3.0", "html_url": "u", "assets": [
        {"name": "PSPURP-0.3.0-windows.exe", "browser_download_url": "w", "size": 1}]}

    def fetch(url):
        return json.dumps(new if url == updates.LATEST_URL else old).encode()
    res = updates.check_for_updates("0.2.0", fetch=fetch, engine_build_installed=0)
    assert res.app is not None and res.app.tag == "v0.3.0"


def test_latest_failure_keeps_list():
    from pspurp.core import updates

    def fetch(url):
        if url == updates.LATEST_URL:
            raise OSError("offline")
        return b'[{"tag_name": "v9.0.0", "assets": []}]'
    res = updates.check_for_updates("0.2.0", fetch=fetch, engine_build_installed=0)
    assert res.error == "" and res.app.tag == "v9.0.0"
