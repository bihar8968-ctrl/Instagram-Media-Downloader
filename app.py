import os
import re
import mimetypes
from urllib.parse import urlparse
from flask import Flask, request, jsonify, send_file, Response
from flask_cors import CORS
import yt_dlp
import requests as http_requests

app = Flask(__name__, static_folder='.', static_url_path='')
CORS(app)

# ── Helpers ───────────────────────────────────────────────────────────────────

def ydl_opts():
    """yt-dlp options that work anonymously on cloud IPs."""
    return {
        'quiet':         True,
        'no_warnings':   True,
        'skip_download': True,
        'socket_timeout': 20,
        # Mimic a mobile browser to avoid cloud-IP blocks
        'http_headers': {
            'User-Agent': (
                'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) '
                'AppleWebKit/605.1.15 (KHTML, like Gecko) '
                'Version/17.0 Mobile/15E148 Safari/604.1'
            ),
            'Accept-Language': 'en-US,en;q=0.9',
            'Accept': (
                'text/html,application/xhtml+xml,'
                'application/xml;q=0.9,*/*;q=0.8'
            ),
        },
    }


def parse_entry(entry: dict, idx: int) -> dict:
    """Convert a yt-dlp info-dict entry into our media item schema."""
    formats = entry.get('formats') or []

    # Collect proper video formats (has video codec + a real URL)
    vid_fmts = [
        f for f in formats
        if f.get('vcodec') not in (None, 'none', '')
        and f.get('url')
    ]

    if vid_fmts:
        best = max(vid_fmts, key=lambda f: (f.get('height') or 0, f.get('tbr') or 0))
        return {
            'index':     idx,
            'type':      'video',
            'url':       best['url'],
            'thumbnail': entry.get('thumbnail', ''),
        }

    # Otherwise treat as image
    img_url = entry.get('url') or entry.get('thumbnail', '')
    return {
        'index':     idx,
        'type':      'image',
        'url':       img_url,
        'thumbnail': img_url,
    }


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

    # Block stories (need auth)
    if '/stories/' in raw_url:
        return jsonify({
            'error': (
                'Stories require authentication and cannot be fetched '
                'anonymously. Try a post or reel link instead.'
            )
        }), 403

    try:
        with yt_dlp.YoutubeDL(ydl_opts()) as ydl:
            info = ydl.extract_info(raw_url, download=False)

        media_items = []

        # Carousel / playlist
        if info.get('_type') == 'playlist':
            for i, entry in enumerate(info.get('entries') or []):
                if entry:
                    media_items.append(parse_entry(entry, i))
        else:
            media_items.append(parse_entry(info, 0))

        # Determine content type label from URL
        if '/reel/' in raw_url or '/reels/' in raw_url:
            ctype = 'reel'
        elif '/tv/' in raw_url:
            ctype = 'tv'
        else:
            ctype = 'p'

        return jsonify({
            'shortcode': info.get('id', ''),
            'type':      ctype,
            'owner':     info.get('uploader') or info.get('channel') or 'unknown',
            'caption':   (info.get('description') or '')[:300],
            'likes':     info.get('like_count'),
            'timestamp': info.get('timestamp'),
            'media':     media_items,
        })

    except yt_dlp.utils.ExtractorError as exc:
        msg = str(exc).lower()
        if 'login' in msg or 'private' in msg or '401' in msg or 'unauthorized' in msg:
            return jsonify({
                'error': 'This account is private or this content requires login to access.'
            }), 403
        if '404' in msg or 'not found' in msg:
            return jsonify({'error': 'Post not found. It may have been deleted.'}), 404
        return jsonify({'error': f'Could not extract media: {exc}'}), 502

    except yt_dlp.utils.DownloadError as exc:
        return jsonify({'error': f'Extraction failed: {exc}'}), 502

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
        headers = {
            'User-Agent': (
                'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) '
                'AppleWebKit/605.1.15 (KHTML, like Gecko) '
                'Version/17.0 Mobile/15E148 Safari/604.1'
            ),
            'Referer': 'https://www.instagram.com/',
        }
        r = http_requests.get(cdn_url, headers=headers, stream=True, timeout=30)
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

    except http_requests.HTTPError as exc:
        return jsonify({'error': f'CDN returned {exc.response.status_code}'}), 502
    except http_requests.ConnectionError:
        return jsonify({'error': 'Could not reach the Instagram CDN.'}), 503
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500


if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)
