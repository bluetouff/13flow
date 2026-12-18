"""Transport for the public cockpit's ranking responses."""

import gzip
from functools import lru_cache

from flask import Response, request


@lru_cache(maxsize=4)
def _compressed(body: bytes) -> bytes:
    return gzip.compress(body, compresslevel=3, mtime=0)


def ranking_response(body: bytes) -> Response:
    use_gzip = request.accept_encodings.quality("gzip") > 0
    response = Response(_compressed(body) if use_gzip else body, mimetype="application/json")
    response.vary.add("Accept-Encoding")
    if use_gzip:
        response.headers["Content-Encoding"] = "gzip"
    return response
