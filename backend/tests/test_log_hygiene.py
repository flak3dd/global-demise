from __future__ import annotations

import logging

from macrosentiment.log_hygiene import MASK, install_token_redaction, redact

TOKEN = "s3cr3t-token-value-123"


def test_redact_masks_value_query_and_header():
    out = redact(f'GET /ws?token={TOKEN}&x=1 "X-API-Key: {TOKEN}"', {TOKEN})
    assert TOKEN not in out and out.count(MASK) >= 2 and "x=1" in out
    assert redact("GET /ws?token=abcdef123456 HTTP/1.1").endswith(f"token={MASK} HTTP/1.1")
    assert redact("nothing secret here") == "nothing secret here"


def test_log_records_never_contain_the_token(caplog):
    install_token_redaction(TOKEN)
    install_token_redaction(TOKEN)  # idempotent
    log = logging.getLogger("uvicorn.access")
    with caplog.at_level(logging.INFO):
        log.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "GET", f"/ws?token={TOKEN}", "1.1", 101)
        log.info(f"plain message with {TOKEN} inside")
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert TOKEN not in text and MASK in text
