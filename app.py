import os
import re
import json
import mimetypes
from urllib.parse import urlparse
from flask import Flask, request, jsonify, send_file, Response
from flask_cors import CORS
import yt_dlp
import requests as http

app = Flask(__name__, static_folder='.', static_url_path='')
CORS(app)

# ── Constants ─────────────────────────────────────────────────────────────────

SHORTCODE_RE = re.compile(
    r'instagram\.com/(?:p|reel|tv|reels)/([A-Za-z0-9_\-]+)', re.I
)

BROWSER_UA  = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/122.0.0.0 Safari/537.36'
)
MOBILE_UA = (
    'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) '
    'AppleWebKit/605.1.15 (KHTML, like Gecko) '
    'Version/17.0 Mobile/15E148 Safari/604.1'
)

# ── Helpers ───────────────────────────────────────────────────────────────────

def get_shortcode(url: str):
    m = SHORTCODE_RE.search(url)
    return m.group(1) if m else None


def ydl_opts():
    return {
        'quiet':          True,
        'no_warnings':    True,
        'skip_download':  True,
        'socket_timeout': 20,
        'http_headers': {
            'User-Agent':      MOBILE_UA,
            'Accept-Language': 'en-US,en;q=0.9',
            'Accept':          'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        },
    }


def parse_entry(entry: dict, idx: int) -> dict:
    """Extract the best media URL from a yt-dlp info-dict entry."""
    formats  = entry.get('formats') or []
    vid_fmts = [
        f for f in formats
        if f.get('vcodec') not in (None, 'none', '') and f.get('url')
    ]
    if vid_fmts:
        best = max(vid_fmts, key=lambda f: (f.get('height') or 0, f.get('tbr') or 0))
        return {
            'index':     idx,
            'type':      'video',
            'url':       best['url'],
            'thumbnail': entry.get('thumbnail', ''),
        }
    # Image (or audio-only with no video codec)
    img_url = entry.get('url') or entry.get('thumbnail', '')
    return {'index': idx, 'type': 'image', 'url': img_url, 'thumbnail': img_url}


# ── Image fallback: scrape the public embed page ──────────────────────────────

def _scrape_embed(shortcode: str):
    """
    Fetch Instagram's iframe embed page (no auth required) and pull
    CDN image URLs out of the HTML / embedded JSON.
    Returns a list of image URLs (one per carousel slide, or just one).
    """
    for path in [f'/p/{shortcode}/embed/captioned/', f'/p/{shortcode}/embed/']:
        try:
            r = http.get(
                f'https://www.instagram.com{path}',
                headers={
                    'User-Agent':         BROWSER_UA,
                    'Accept':             'text/html,application/xhtml+xml,*/*;q=0.8',
                    'Accept-Language':    'en-US,en;q=0.9',
                    'Referer':            'https://www.instagram.com/',
                    'Sec-Fetch-Dest':     'iframe',
                    'Sec-Fetch-Mode':     'navigate',
                    'Sec-Fetch-Site':     'same-origin',
                },
                timeout=15,
            )
            if not r.ok:
                continue
            html = r.text

            # ── JSON blob approach ──────────────────────────────────────────
            # Newer embeds ship the media data as a JS object
            blob_match = re.search(
                r'window\.__additionalDataLoaded\s*\(\s*[^,]+\s*,\s*(\{.+?\})\s*\)\s*;',
                html, re.S
            )
            if blob_match:
                try:
                    data = json.loads(blob_match.group(1))
                    media = (
                        data.get('graphql', {}).get('shortcode_media')
                        or data.get('shortcode_media')
                    )
                    if media:
                        return _extract_urls_from_graphql(media)
                except (json.JSONDecodeError, KeyError):
                    pass

            # ── PushState JSON approach ─────────────────────────────────────
            ps_match = re.search(
                r'window\.__pushState\s*=\s*(\{.+?\})\s*;', html, re.S
            )
            if ps_match:
                try:
                    data     = json.loads(ps_match.group(1))
                    media    = data.get('media') or {}
                    disp_url = media.get('display_url', '')
                    if disp_url:
                        return [disp_url]
                except (json.JSONDecodeError, KeyError):
                    pass

            # ── Regex fallback: hunt for CDN URLs directly ──────────────────
            cdn_re = [
                r'"display_url"\s*:\s*"(https://[^"\\]+(?:\\.[^"\\]*)*)"',
                r'src="(https://[^"]*(?:cdninstagram\.com|fbcdn\.net)[^"]*\.(?:jpg|png|webp)[^"]*)"',
                r'<img[^>]+class="[^"]*EmbeddedMedia[^"]*"[^>]+src="([^"]+)"',
            ]
            found = []
            for pat in cdn_re:
                for m in re.finditer(pat, html):
                    url = m.group(1).replace('\\/', '/').replace('\\u0026', '&')
                    if url.startswith('https://') and any(
                        h in url for h in ('cdninstagram', 'fbcdn')
                    ):
                        found.append(url)
            if found:
                return list(dict.fromkeys(found))   # deduplicate, preserve order

        except Exception:
            continue

    return []


def _extract_urls_from_graphql(media: dict):
    """Walk an Instagram GraphQL shortcode_media node and collect image URLs."""
    urls = []
    edges = (
        media.get('edge_sidecar_to_children', {}).get('edges') or []
    )
    if edges:
        for edge in edges:
            node = edge.get('node', {})
            url  = node.get('display_url', '')
            if url:
                urls.append(url)
    else:
        url = media.get('display_url', '')
        if url:
            urls.append(url)
    return urls


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    return send_file('index.html', mimetype='text/html')


@app.route('/api/fetch', methods=['POST'])
def fetch_media():
    data    = request.get_json(silent=True) or {}
    raw_url = (data.get('url') or '').strip()

    if not raw_url:
        return jsonify({'error': 'No URL provided.'}), 400

    if 'instagram.com' not in raw_url.lower():
        return jsonify({'error': 'Please paste a valid Instagram URL.'}), 400

    if '/stories/' in raw_url:
        return jsonify({
            'error': (
                'Stories require authentication and cannot be fetched '
                'anonymously. Try a post or reel link instead.'
            )
        }), 403

    shortcode = get_shortcode(raw_url)

    # ── Primary: yt-dlp ──────────────────────────────────────────────────────
    try:
        with yt_dlp.YoutubeDL(ydl_opts()) as ydl:
            info = ydl.extract_info(raw_url, download=False)

        media_items = []
        if info.get('_type') == 'playlist':
            for i, entry in enumerate(info.get('entries') or []):
                if entry:
                    media_items.append(parse_entry(entry, i))
        else:
            media_items.append(parse_entry(info, 0))

        ctype = (
            'reel' if ('/reel/' in raw_url or '/reels/' in raw_url) else
            'tv'   if '/tv/' in raw_url else 'p'
        )

        return jsonify({
            'shortcode': info.get('id', shortcode or ''),
            'type':      ctype,
            'owner':     info.get('uploader') or info.get('channel') or 'unknown',
            'caption':   (info.get('description') or '')[:300],
            'likes':     info.get('like_count'),
            'timestamp': info.get('timestamp'),
            'media':     media_items,
        })

    except (yt_dlp.utils.ExtractorError, yt_dlp.utils.DownloadError) as exc:
        err_msg = str(exc).lower()

        # ── Fallback for image-only posts ────────────────────────────────────
        if 'no video' in err_msg or 'image' in err_msg:
            if not shortcode:
                return jsonify({'error': 'Could not parse shortcode from URL.'}), 400

            img_urls = _scrape_embed(shortcode)

            if img_urls:
                media_items = [
                    {'index': i, 'type': 'image', 'url': u, 'thumbnail': u}
                    for i, u in enumerate(img_urls)
                ]
                return jsonify({
                    'shortcode': shortcode,
                    'type':      'p',
                    'owner':     'unknown',
                    'caption':   '',
                    'likes':     None,
                    'timestamp': None,
                    'media':     media_items,
                })
            return jsonify({
                'error': (
                    'Could not extract this image post. Instagram may be '
                    'blocking server requests. Try again in a moment.'
                )
            }), 502

        # ── Auth / private errors ────────────────────────────────────────────
        if any(k in err_msg for k in ('login', 'private', '401', 'unauthorized')):
            return jsonify({
                'error': 'This account is private or the post requires login to access.'
            }), 403

        # ── Not found ────────────────────────────────────────────────────────
        if any(k in err_msg for k in ('404', 'not found', 'not available', 'unavailable')):
            return jsonify({
                'error': (
                    'This post is not available. It may have been deleted, '
                    'made private, or is geo-restricted.'
                )
            }), 404

        # ── Rate-limit / temp block ──────────────────────────────────────────
        if any(k in err_msg for k in ('wait', 'rate', 'too many', 'please wait')):
            return jsonify({
                'error': (
                    'Instagram is temporarily rate-limiting this server. '
                    'Please wait a minute and try again.'
                )
            }), 429

        return jsonify({'error': f'Could not extract media: {exc}'}), 502

    except Exception as exc:
        return jsonify({'error': f'Unexpected error: {exc}'}), 500


@app.route('/api/proxy')
def proxy_media():
    cdn_url  = request.args.get('url', '').strip()
    filename = request.args.get('filename', 'instagram_media')

    if not cdn_url:
        return jsonify({'error': 'Missing url parameter'}), 400

    allowed = ('instagram.com', 'cdninstagram.com', 'fbcdn.net', 'scontent')
    host    = urlparse(cdn_url).netloc.lower()
    if not any(h in host for h in allowed):
        return jsonify({'error': 'URL not from an allowed Instagram CDN domain.'}), 403

    try:
        r = http.get(
            cdn_url,
            headers={
                'User-Agent': MOBILE_UA,
                'Referer':    'https://www.instagram.com/',
            },
            stream=True,
            timeout=30,
        )
        r.raise_for_status()

        content_type = r.headers.get('Content-Type', 'application/octet-stream')
        ext = mimetypes.guess_extension(content_type.split(';')[0].strip()) or ''
        if ext in ('.jpe', '.jpeg'):
            ext = '.jpg'
        safe_name = filename.rstrip('.') + ext

        def generate():
            for chunk in r.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk

        return Response(
            generate(),
            status=200,
            mimetype=content_type,
            headers={
                'Content-Disposition': f'attachment; filename="{safe_name}"',
                'Content-Length':      r.headers.get('Content-Length', ''),
            },
        )

    except http.HTTPError as exc:
        return jsonify({'error': f'CDN returned {exc.response.status_code}'}), 502
    except http.ConnectionError:
        return jsonify({'error': 'Could not reach the Instagram CDN.'}), 503
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500


if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)
