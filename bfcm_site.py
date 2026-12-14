"""BFCM Campaign-in-a-Box — sales page, sample pack, thanks page.

One product, one price ($499), one intake field (store URL). The checkout URL is
environment driven so the live payment link is configuration, not a code change.
The sample pack is rendered from content/bfcm-sample.md so the copy has a single
source of truth.
"""
from __future__ import annotations

import html as _html
import os
import re as _re

SAMPLE_MD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "content", "bfcm-sample.md")

PAGE_BFCM = """
<div class="human-surface"><section>
  <h1>The Black Friday offer is closed.</h1>
  <p>We're no longer taking orders for Campaign-in-a-Box.</p>
  <div class="cta-row">
    <a class="btn btn-ghost" href="/bfcm/sample">Read the sample pack</a>
    <a class="btn btn-ghost" href="/products">Explore self-serve products</a>
  </div>
</section></div>
<div class="agent-surface"><section>
  <h1>Black Friday offer closed</h1>
  <p>Campaign-in-a-Box no longer accepts orders.</p>
  <p><b>JSON</b> <code>{"product":"bfcm-campaign-in-a-box","status":"closed","accepting_orders":false}</code></p>
</section></div>
"""

PAGE_BFCM_THANKS = """
<div class="human-surface">
<section>
  <div class="kicker"><span class="rh">// order received</span></div>
  <h1>You're in the queue.</h1>
  <p class="lede">Your campaign is being written from your store URL. Drafts land in the email you paid with <b>within 48 hours</b>, usually sooner.</p>
  <div class="bfcm-band">
    <h2>What happens next</h2>
    <p>1. We read your store: products, prices, shipping threshold, voice.<br>
       2. We write five emails, three texts, and three checkout tweaks against it.<br>
       3. You get one document and one folder. Paste, test, schedule.</p>
  </div>
  <p class="lede">If your store URL was wrong or your catalogue is password-protected, reply to the receipt email and we will sort it out before the clock matters.</p>
  <div class="cta-row"><a class="btn btn-ghost" href="/bfcm/sample">Read the sample while you wait →</a></div>
  <footer class="site"><div><a href="/">← AI Agent City</a></div><div>Campaign-in-a-Box · BFCM 2026</div></footer>
</section>
</div>
"""

# ── sample pack: rendered from the markdown, never hand-duplicated ──────────


def _md_inline(text: str) -> str:
    s = _html.escape(text)
    s = _re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = _re.sub(r"`(.+?)`", r"<code>\1</code>", s)
    s = _re.sub(r"\[(.+?)\]\((.+?)\)", r'<a href="\2">\1</a>', s)
    return s


def _md_to_html(md: str) -> str:
    out: list[str] = []
    para: list[str] = []
    quote: list[str] = []
    items: list[str] = []
    table: list[str] = []

    def flush() -> None:
        nonlocal para, quote, items, table
        if para:
            out.append("<p>" + _md_inline(" ".join(para)) + "</p>")
            para = []
        if quote:
            out.append("<blockquote>" + "<br>".join(_md_inline(q) for q in quote) + "</blockquote>")
            quote = []
        if items:
            out.append("<ul>" + "".join("<li>" + _md_inline(i) + "</li>" for i in items) + "</ul>")
            items = []
        if table:
            rows = [r for r in table if not _re.match(r"^\|[\s:\-|]+\|$", r)]
            body = []
            for i, row in enumerate(rows):
                cells = [c.strip() for c in row.strip().strip("|").split("|")]
                tag = "th" if i == 0 else "td"
                body.append("<tr>" + "".join("<%s>%s</%s>" % (tag, _md_inline(c), tag) for c in cells) + "</tr>")
            out.append('<table class="bfcm-table">' + "".join(body) + "</table>")
            table = []

    for line in md.splitlines():
        s = line.rstrip()
        if not s.strip():
            flush()
            continue
        if s.startswith("|"):
            if para or quote or items:
                flush()
            table.append(s)
            continue
        if table:
            flush()
        if s.startswith("> "):
            if para or items:
                flush()
            quote.append(s[2:])
            continue
        if s.startswith("- "):
            if para or quote:
                flush()
            items.append(s[2:])
            continue
        if s.startswith("### "):
            flush(); out.append("<h3>" + _md_inline(s[4:]) + "</h3>"); continue
        if s.startswith("## "):
            flush(); out.append("<h2>" + _md_inline(s[3:]) + "</h2>"); continue
        if s.startswith("# "):
            flush(); out.append("<h1>" + _md_inline(s[2:]) + "</h1>"); continue
        if s.strip() == "---":
            flush(); out.append("<hr>"); continue
        if quote:
            quote.append(s)
            continue
        if items:
            items.append(s)
            continue
        para.append(s)
    flush()
    return "\n".join(out)


def _load_sample() -> str:
    try:
        with open(SAMPLE_MD, encoding="utf-8") as fh:
            md = fh.read()
    except OSError:
        return ('<div class="human-surface"><section><h1>Sample pack</h1>'
                '<p class="lede">The sample pack is being updated. Check back shortly.</p>'
                '<div class="cta-row"><a class="btn btn-ghost" href="/bfcm">Black Friday offer status</a></div>'
                '</section></div>')
    return ('<div class="human-surface bfcm-sample"><section>\n'
            '<div class="kicker"><span class="rh">// sample pack</span> · illustrative store</div>\n'
            + _md_to_html(md) +
            '\n<div class="cta-row" style="margin-top:34px">'
            '<a class="btn btn-ghost" href="/bfcm">Black Friday offer status</a></div>\n'
            '<footer class="site"><div><a href="/">← AI Agent City</a></div>'
            '<div>Campaign-in-a-Box · sample</div></footer>\n'
            '</section></div>')


PAGE_BFCM_SAMPLE = _load_sample()
