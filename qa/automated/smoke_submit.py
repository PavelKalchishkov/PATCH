"""Exercise submission against a running local demo, creating one verified report."""
import io
import json
import re
import time
from http.cookiejar import CookieJar
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener

from PIL import Image

opener = build_opener(HTTPCookieProcessor(CookieJar()))
BASE = "http://127.0.0.1:8000"


def get(path):
    resp = opener.open(BASE + path)
    return resp.status, resp.read().decode("utf-8", "ignore")


def csrf_from(html):
    key = 'name="csrfmiddlewaretoken" value="'
    i = html.index(key) + len(key)
    return html[i : html.index('"', i)]


def login(email, password):
    _, html = get("/accounts/login/")
    token = csrf_from(html)
    body = (
        f"csrfmiddlewaretoken={token}&username={email}&password={password}".encode()
    )
    req = Request(
        BASE + "/accounts/login/",
        data=body,
        headers={
            "Referer": BASE + "/accounts/login/",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    return opener.open(req).geturl()


print("login", login("citizen@patch.local", "citizen123"))
status, html = get("/reports/submit/")
print("submit form", status)
token = csrf_from(html)

catalog = re.search(r'<select[^>]+name="catalog"[^>]*>.*?<option value="(\d+)"', html, re.S).group(1)
img = Image.effect_noise((480, 480), 60).convert("RGB")
buf = io.BytesIO()
img.save(buf, format="JPEG")
jpeg = buf.getvalue()

boundary = "----PatchBoundary"
parts = []


def add_field(name, value):
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()
    )


add_field("csrfmiddlewaretoken", token)
add_field("catalog", catalog)
add_field("latitude", "43.840000")
add_field("longitude", "25.950000")
add_field("location_accuracy", "4")
add_field("captured_at", str(int(time.time() * 1000)))
parts.append(
    (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"original_image\"; filename=\"hole.jpg\"\r\n"
        "Content-Type: image/jpeg\r\n\r\n"
    ).encode()
    + jpeg
    + b"\r\n"
)
parts.append(f"--{boundary}--\r\n".encode())
data = b"".join(parts)
req = Request(
    BASE + "/reports/submit/",
    data=data,
    headers={
        "Referer": BASE + "/reports/submit/",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    },
)
resp = opener.open(req)
detail = urlsplit(resp.geturl()).path
assert resp.status == 200 and detail.startswith("/reports/registry/"), detail
report_id = detail.strip("/").split("/")[-1]
assert detail in get("/reports/mine/")[1]
assert opener.open(BASE + detail + "original/").read() == jpeg

def public_ids():
    with build_opener().open(BASE + "/damages/map.geojson") as response:
        return {f["properties"]["id"]: f for f in json.load(response)["features"]}

assert report_id not in public_ids()
opener = build_opener(HTTPCookieProcessor(CookieJar()))
login("inspector@patch.local", "inspector123")
assert detail in get("/reports/moderation/")[1]
review = Request(BASE + detail, data=urlencode({"csrfmiddlewaretoken": csrf_from(get(detail)[1]),
                                                "status": "verified", "reason": "Demo photo reviewed"}).encode(),
                 headers={"Referer": BASE + detail})
opener.open(review).close()
feature = public_ids()[report_id]
assert feature["geometry"]["coordinates"] == [25.95, 43.84]
assert feature["properties"]["street_name"] == "Демонстрационна"
assert feature["properties"]["status"] == "verified"
print("Verified registry submission, private original, moderation and public map:", report_id)
