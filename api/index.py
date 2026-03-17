"""
Vercel serverless entry point.
Vercel places this file in api/ — we resolve paths relative to the project root.
"""

import os, re, mimetypes
from urllib.parse import urlparse
from flask import Flask, request, jsonify, Response, send_file
from flask_cors import CORS
import instaloader
import requests as http_requests

# ── Paths ─────────────────────────────────────────────────────────────────────
ROOT   = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # project root
HTML   = os.path.join(ROOT, "index.html")

# ── App ───────────────────────────────────────────────────────────────────────
app = Flask(__name__)
CORS(app)

# ── Regex ────────────────────────────────────────────────────────────────────
INSTAGRAM_URL_RE = re.compile(
    r'https?://(www\.)?instagram\.com/'
    r'(p|reel|tv|stories|reels)/([A-Za-z0-9_\-]+)',
    re.IGNORECASE,
)


def extract_shortcode(url: str):
    m = INSTAGRAM_URL_RE.search(url)
    if not m:
        return None, None
    return m.group(2).lower(), m.group(3)


def get_loader():
    return instaloader.Instaloader(
        download_pictures=False,
        download_videos=False,
        download_video_thumbnails=False,
        download_geotags=False,
        download_comments=False,
        save_metadata=False,
        compress_json=False,
        quiet=True,
        request_timeout=20,
    )


def build_media_item(url, media_type, thumbnail=None, index=0):
    return {
        "index":     index,
        "type":      media_type,
        "url":       url,
        "thumbnail": thumbnail or url,
    }


# ── Routes ───────────────────────────────────────────────────────────────────

@app.route("/", methods=["GET"])
def index():
    """Serve the single-page frontend."""
    return send_file(HTML, mimetype="text/html")


@app.route("/api/fetch", methods=["POST"])
def fetch_media():
    data    = request.get_json(silent=True) or {}
    raw_url = (data.get("url") or "").strip()

    if not raw_url:
        return jsonify({"error": "No URL provided."}), 400

    content_type, shortcode = extract_shortcode(raw_url)

    if not shortcode:
        return jsonify({
            "error": (
                "Invalid or unsupported Instagram URL. "
                "Please paste a link to a post, reel, or story."
            )
        }), 400

    if content_type == "stories":
        return jsonify({
            "error": (
                "Stories require authentication and cannot be accessed "
                "anonymously. Please use a logged-in session."
            )
        }), 403

    try:
        L    = get_loader()
        post = instaloader.Post.from_shortcode(L.context, shortcode)

        media_items = []
        if post.typename == "GraphSidecar":
            for i, node in enumerate(post.get_sidecar_nodes()):
                if node.is_video:
                    media_items.append(build_media_item(
                        node.video_url, "video", node.display_url, i))
                else:
                    media_items.append(build_media_item(
                        node.display_url, "image", index=i))
        elif post.is_video:
            media_items.append(build_media_item(
                post.video_url, "video", post.url, 0))
        else:
            media_items.append(build_media_item(post.url, "image", index=0))

        return jsonify({
            "shortcode": shortcode,
            "type":      content_type,
            "owner":     post.owner_username,
            "caption":   (post.caption or "")[:300],
            "likes":     post.likes,
            "timestamp": post.date_utc.isoformat() if post.date_utc else None,
            "media":     media_items,
        })

    except instaloader.exceptions.LoginRequiredException:
        return jsonify({
            "error": "This content is from a private account or requires login to access."
        }), 403

    except instaloader.exceptions.BadResponseException as exc:
        msg = str(exc).lower()
        if "404" in msg or "not found" in msg:
            return jsonify({"error": "Post not found. It may have been deleted."}), 404
        return jsonify({"error": f"Instagram returned an unexpected response: {exc}"}), 502

    except instaloader.exceptions.ConnectionException as exc:
        return jsonify({
            "error": f"Could not connect to Instagram. Check your network: {exc}"
        }), 503

    except Exception as exc:
        return jsonify({"error": f"An unexpected error occurred: {exc}"}), 500


@app.route("/api/proxy", methods=["GET"])
def proxy_media():
    cdn_url  = request.args.get("url", "").strip()
    filename = request.args.get("filename", "instagram_media")

    if not cdn_url:
        return jsonify({"error": "Missing url parameter"}), 400

    allowed = ("instagram.com", "cdninstagram.com", "fbcdn.net", "scontent")
    host    = urlparse(cdn_url).netloc.lower()
    if not any(h in host for h in allowed):
        return jsonify({"error": "URL not from an allowed Instagram CDN domain."}), 403

    try:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            ),
            "Referer": "https://www.instagram.com/",
        }
        # NOTE: Vercel serverless does not support streaming responses,
        # so we buffer the content (suitable for images; videos may be large).
        r = http_requests.get(cdn_url, headers=headers, timeout=25)
        r.raise_for_status()

        content_type = r.headers.get("Content-Type", "application/octet-stream")
        ext = mimetypes.guess_extension(content_type.split(";")[0].strip()) or ""
        if ext in (".jpe", ".jpeg"):
            ext = ".jpg"
        safe_name = filename.rstrip(".") + ext

        return Response(
            r.content,
            status=200,
            mimetype=content_type,
            headers={
                "Content-Disposition": f'attachment; filename="{safe_name}"',
                "Content-Length":      str(len(r.content)),
                "Cache-Control":       "public, max-age=3600",
            },
        )

    except http_requests.HTTPError as exc:
        return jsonify({"error": f"CDN returned {exc.response.status_code}"}), 502
    except http_requests.ConnectionError:
        return jsonify({"error": "Could not reach the Instagram CDN."}), 503
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# ── Local dev fallback ────────────────────────────────────────────────────────
if __name__ == "__main__":
    app.run(debug=True, port=5000)
