import os
import re
import json
import time
import tempfile
import threading
import mimetypes
from urllib.parse import urlparse, urljoin
from flask import Flask, request, jsonify, send_file, Response, send_from_directory
from flask_cors import CORS
import instaloader
import requests

app = Flask(__name__, static_folder='.', static_url_path='')
CORS(app)

# ── helpers ──────────────────────────────────────────────────────────────────

INSTAGRAM_URL_RE = re.compile(
    r'https?://(www\.)?instagram\.com/'
    r'(p|reel|tv|stories|reels)/([A-Za-z0-9_\-]+)',
    re.IGNORECASE
)

def extract_shortcode(url: str):
    """Extract shortcode / identifier from a normalised Instagram URL."""
    m = INSTAGRAM_URL_RE.search(url)
    if not m:
        return None, None
    content_type = m.group(2).lower()   # p | reel | tv | stories | reels
    shortcode    = m.group(3)
    return content_type, shortcode


def get_loader():
    """Return a fresh, anonymous Instaloader instance."""
    L = instaloader.Instaloader(
        download_pictures=False,
        download_videos=False,
        download_video_thumbnails=False,
        download_geotags=False,
        download_comments=False,
        save_metadata=False,
        compress_json=False,
        quiet=True,
        request_timeout=15,
    )
    return L


def build_media_item(url: str, media_type: str, thumbnail: str = None, index: int = 0):
    """Build a unified media item dict."""
    return {
        "index":      index,
        "type":       media_type,        # "image" | "video"
        "url":        url,
        "thumbnail":  thumbnail or url,
    }


# ── routes ───────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    return send_from_directory('.', 'index.html')


@app.route('/api/fetch', methods=['POST'])
def fetch_media():
    """
    Body: { "url": "<instagram_url>" }
    Returns a JSON payload describing all downloadable media items.
    """
    data = request.get_json(silent=True) or {}
    raw_url = (data.get('url') or '').strip()

    if not raw_url:
        return jsonify({"error": "No URL provided."}), 400

    content_type, shortcode = extract_shortcode(raw_url)

    if not shortcode:
        return jsonify({
            "error": "Invalid or unsupported Instagram URL. "
                     "Please paste a link to a post, reel, or story."
        }), 400

    try:
        L = get_loader()

        # ── stories ──────────────────────────────────────────────────────
        if content_type == 'stories':
            return jsonify({
                "error": "Stories require authentication and cannot be accessed "
                         "anonymously. Please use a logged-in session."
            }), 403

        # ── regular post / reel / igtv ────────────────────────────────
        post = instaloader.Post.from_shortcode(L.context, shortcode)

        media_items = []

        if post.typename == 'GraphSidecar':
            # carousel – multiple nodes
            for i, node in enumerate(post.get_sidecar_nodes()):
                if node.is_video:
                    media_items.append(build_media_item(
                        url=node.video_url,
                        media_type="video",
                        thumbnail=node.display_url,
                        index=i
                    ))
                else:
                    media_items.append(build_media_item(
                        url=node.display_url,
                        media_type="image",
                        index=i
                    ))
        elif post.is_video:
            media_items.append(build_media_item(
                url=post.video_url,
                media_type="video",
                thumbnail=post.url,
                index=0
            ))
        else:
            media_items.append(build_media_item(
                url=post.url,
                media_type="image",
                index=0
            ))

        # meta
        result = {
            "shortcode":  shortcode,
            "type":       content_type,
            "owner":      post.owner_username,
            "caption":    (post.caption or '')[:300],
            "likes":      post.likes,
            "timestamp":  post.date_utc.isoformat() if post.date_utc else None,
            "media":      media_items,
        }
        return jsonify(result)

    except instaloader.exceptions.LoginRequiredException:
        return jsonify({
            "error": "This content is from a private account or requires login to access."
        }), 403

    except instaloader.exceptions.BadResponseException as exc:
        msg = str(exc).lower()
        if '404' in msg or 'not found' in msg:
            return jsonify({"error": "Post not found. It may have been deleted."}), 404
        return jsonify({"error": f"Instagram returned an unexpected response: {exc}"}), 502

    except instaloader.exceptions.ConnectionException as exc:
        return jsonify({
            "error": f"Could not connect to Instagram. Check your network: {exc}"
        }), 503

    except Exception as exc:
        return jsonify({"error": f"An unexpected error occurred: {exc}"}), 500


@app.route('/api/proxy')
def proxy_media():
    """
    Proxy an Instagram CDN URL through our server so the browser can
    download it without CORS / referrer issues.
    Query params: url=<encoded_cdn_url>&filename=<suggested_name>
    """
    cdn_url  = request.args.get('url', '').strip()
    filename = request.args.get('filename', 'instagram_media')

    if not cdn_url:
        return jsonify({"error": "Missing url parameter"}), 400

    # Only allow instagram CDN domains
    allowed_hosts = (
        'instagram.com', 'cdninstagram.com', 'fbcdn.net',
        'scontent', 'scontent-'
    )
    parsed = urlparse(cdn_url)
    host   = parsed.netloc.lower()
    if not any(h in host for h in allowed_hosts):
        return jsonify({"error": "URL not from an allowed Instagram CDN domain."}), 403

    try:
        headers = {
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                'AppleWebKit/537.36 (KHTML, like Gecko) '
                'Chrome/122.0.0.0 Safari/537.36'
            ),
            'Referer': 'https://www.instagram.com/',
        }
        r = requests.get(cdn_url, headers=headers, stream=True, timeout=30)
        r.raise_for_status()

        content_type = r.headers.get('Content-Type', 'application/octet-stream')
        ext = mimetypes.guess_extension(content_type.split(';')[0].strip()) or ''
        if ext in ('.jpe', '.jpeg'):
            ext = '.jpg'
        safe_filename = filename.rstrip('.') + ext

        def generate():
            for chunk in r.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk

        resp = Response(
            generate(),
            status=200,
            mimetype=content_type,
            headers={
                'Content-Disposition': f'attachment; filename="{safe_filename}"',
                'Content-Length':      r.headers.get('Content-Length', ''),
            }
        )
        return resp

    except requests.HTTPError as exc:
        return jsonify({"error": f"CDN returned {exc.response.status_code}"}), 502
    except requests.ConnectionError:
        return jsonify({"error": "Could not reach the Instagram CDN."}), 503
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# ── entry point ───────────────────────────────────────────────────────────────

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)
