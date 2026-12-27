"""
ebay_listing_signin.py — one sign-in per eBay account for eBay's new Listing API (read and change listings).

    python ebay_listing_signin.py --account 1        (then --account 2)

It opens eBay's sign-in page. Sign in as the account named on screen and agree, then copy the whole address of the page
you land on and paste it here. The new sign-in is checked and saved to .env under its own name:
    EBAY_ACCOUNT_{N}_LISTING_REFRESH_TOKEN
It allows reading and changing listings; ebay_listings_new.py only ever asks for reading. The sign-in used by the sales pull and price pushes stays as it is. Nothing secret is shown.
"""
import argparse
import base64
import os
import re
import urllib.parse
import webbrowser
from pathlib import Path

import requests

from importer.ebay import fetch_active_listing_ids
from importer.ebay_finances import OAUTH_TOKEN_URL, get_finances_profile
from importer.ebay_listings_new import LISTING_READ_SCOPE, _tokens, fetch_active_listings_new, token_from_refresh

ENV = Path(__file__).parent / ".env"
LISTING_WRITE_SCOPE = "https://api.ebay.com/oauth/api_scope/sell.listing"


def save(key: str, value: str) -> None:
    raw = ENV.read_bytes().decode("utf-8")
    nl = "\r\n" if "\r\n" in raw else "\n"
    line = f"{key}={value}"
    if re.search(rf"^{key}=", raw, re.M):
        raw = re.sub(rf"^{key}=[^\r\n]*", lambda _: line, raw, flags=re.M)
    else:
        raw += ("" if not raw or raw.endswith("\n") else nl) + line + nl
    tmp = ENV.with_name(".env.tmp")
    tmp.write_bytes(raw.encode("utf-8"))
    os.replace(tmp, ENV)


def main(n: int) -> None:
    profile = get_finances_profile(n)
    if not profile.get("runame"):
        raise SystemExit(f"EBAY_ACCOUNT_{n}_RUNAME is missing in .env")
    url = "https://auth.ebay.com/oauth2/authorize?" + urllib.parse.urlencode({
        "client_id": profile["app_id"], "redirect_uri": profile["runame"], "response_type": "code",
        "scope": f"{LISTING_READ_SCOPE} {LISTING_WRITE_SCOPE}", "prompt": "login"})
    print(f"\nSign in as  {profile['name']}  and agree. If the page does not open, use this address:\n\n{url}\n")
    webbrowser.open(url)
    pasted = input("Paste the whole address of the page you land on (within 5 minutes), then Enter:\n> ").strip()
    code = (urllib.parse.parse_qs(urllib.parse.urlparse(pasted).query).get("code") or [None])[0]
    if not code:
        raise SystemExit("No code in that address. Nothing was changed; run it again.")

    basic = base64.b64encode(f"{profile['app_id']}:{profile['cert_id']}".encode()).decode()
    r = requests.post(OAUTH_TOKEN_URL, timeout=30, headers={"Authorization": f"Basic {basic}"},
                      data={"grant_type": "authorization_code", "code": code, "redirect_uri": profile["runame"]})
    if r.status_code != 200:
        raise SystemExit(f"eBay refused the code ({r.status_code} {r.json().get('error_description', '')}). Nothing was changed; run it again.")
    refresh = r.json()["refresh_token"]

    _tokens[n] = token_from_refresh(profile, refresh)
    new = {l["item_id"] for l in fetch_active_listings_new(n)}
    old = {l["item_id"] for l in fetch_active_listing_ids(n)}
    if old and not new & old:
        raise SystemExit(f"These are not {profile['name']}'s listings: you were signed in as the other account. Nothing was saved; run it again.")
    r = requests.post(OAUTH_TOKEN_URL, timeout=30, headers={"Authorization": f"Basic {basic}"},
                      data={"grant_type": "refresh_token", "refresh_token": refresh, "scope": LISTING_WRITE_SCOPE})
    save(f"EBAY_ACCOUNT_{n}_LISTING_REFRESH_TOKEN", refresh)
    print(f"\nSaved for {profile['name']}. The new API sees {len(new)} active listings, the old one {len(old)}.")
    print("Permission to change listings: " + ("yes" if r.status_code == 200 else f"NO ({r.status_code})"))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account", type=int, required=True, choices=(1, 2))
    main(ap.parse_args().account)
