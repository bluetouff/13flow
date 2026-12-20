"""Fail public smoke checks on operator-only output. Never log response bodies."""

import html
import json
import re
import sys
from pathlib import Path
from urllib.parse import unquote


_PRIVATE = re.compile(
    r"/(?:opt|etc|home|root|tmp|Users|private|srv|var/(?:lib|log|www|run)|usr/(?:local/)?bin)/"
    r"|/dev/null\b|(?:^|[\s\"'/])deploy/[\w./-]+\.(?:sh|py)\b"
    r"|\b(?:sudo|systemctl|journalctl|localhost|127\.0\.0\.1|SEC_UA|PRO_TOKEN|EXPECTED_SHA"
    r"|SMARTMONEY_\w+|MCP_(?:HOST|PORT|PATH|13FLOW_\w+)|13flow-[\w-]+\.(?:service|timer)"
    r"|external_checks|operator_policy|admin_transform|sec_rate_per_sec|apiBase|(?:history_)?path_configured"
    r"|13flow_live_[\w-]{12,})\b"
    r"|/api/pro/v1/admin/|totp_required=|Operator Checks|local_csv:|\.jsonl\b"
    r"|Traceback \(most recent call last\)",
    re.IGNORECASE,
)


def contains_private_details(body: str) -> bool:
    if body.lstrip().startswith(("{", "[")) and "\\u" in body:
        try:
            body = json.dumps(json.loads(body), ensure_ascii=False)
        except (ValueError, RecursionError):
            return True
    return bool(_PRIVATE.search(unquote(html.unescape(body)).replace("\\/", "/")))


def only_theme_local_storage(body: str) -> bool:
    # Allow exactly the shared head's read-only preference lookup. Still flag
    # other storage references, even if they appear on the same line.
    remainder = body.replace('localStorage.getItem("13flow-theme")', "")
    return "localstorage" not in remainder.casefold()


def check_downloads(directory: Path) -> bool:
    checked = 0
    for path in sorted(directory.iterdir()):
        if path.is_symlink() or not path.is_file():
            return False
        if contains_private_details(path.read_text(encoding="utf-8")):
            print(f"Private details in {path.name}", file=sys.stderr)
            return False
        checked += 1
    return checked > 0


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--check-local-storage":
            passed = only_theme_local_storage(Path(sys.argv[2]).read_text(encoding="utf-8"))
        elif len(sys.argv) == 2:
            passed = check_downloads(Path(sys.argv[1]))
        else:
            sys.exit("Expected a download directory or --check-local-storage <page>")
        sys.exit(0 if passed else 1)
    except (OSError, UnicodeError):
        sys.exit("Cannot inspect downloaded responses")
