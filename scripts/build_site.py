#!/usr/bin/env python3
"""Build static GitHub Pages site and RSS feed for sentient/briefings.

Zero external dependencies (Python 3.12+ stdlib only). Reads standard GitHub
Markdown briefings from `briefings/<slug>/README.md` and outputs a styled
observatory web publication into `_site/`.
"""

from __future__ import annotations

import datetime as dt
import html
import math
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

SITE_TITLE = "sentient / briefings"
SITE_TAGLINE = (
    "Primary-sourced research digests tracking AI progress and its impact on "
    "society — cutting through both blind hype and sensationalist panic."
)
SITE_BASE_URL = os.environ.get("SITE_BASE_URL", "https://sentient.github.io/briefings").rstrip("/")
GITHUB_REPO_URL = "https://github.com/sentient/briefings"
GITHUB_PROFILE_URL = "https://github.com/sentient"
X_PROFILE_URL = "https://x.com/sentient"

ROOT = Path(__file__).resolve().parent.parent
BRIEFINGS_DIR = ROOT / "briefings"
OUT_DIR = ROOT / "_site"


@dataclass
class Briefing:
    slug: str
    issue_num: int
    title: str
    short_title: str
    published_str: str
    published_date: dt.date
    scope: str
    excerpt: str
    hero_rel: Optional[str]
    reading_minutes: int
    body_html: str
    toc: List[Tuple[str, str]] = field(default_factory=list)
    source_path: str = ""


def slugify(text: str) -> str:
    plain = re.sub(r"<[^>]+>", "", text)
    plain = re.sub(r"[^a-zA-Z0-9\s-]", "", plain).strip().lower()
    return re.sub(r"[\s-]+", "-", plain) or "section"


def render_inline(text: str) -> str:
    """Render inline Markdown formatting while preserving safe inline HTML."""
    # Protect inline HTML tags like <br>, <em>, </em>, <a>, <code>, <sub>
    placeholders: List[str] = []

    def stash(raw_html: str) -> str:
        idx = len(placeholders)
        placeholders.append(raw_html)
        return f"\x00HTML{idx}\x00"

    # Inline code first so contents are not parsed as markdown
    def repl_code(m: re.Match[str]) -> str:
        return stash(f"<code>{html.escape(m.group(1))}</code>")

    text = re.sub(r"`([^`]+)`", repl_code, text)

    # Inline math like $r^*$ -> stylized HTML math span
    def repl_math(m: re.Match[str]) -> str:
        expr = m.group(1)
        expr_html = re.sub(r"\^\{([^}]+)\}", r"<sup>\1</sup>", expr)
        expr_html = re.sub(r"\^([A-Za-z0-9*+-])", r"<sup>\1</sup>", expr_html)
        expr_html = re.sub(r"_\{([^}]+)\}", r"<sub>\1</sub>", expr_html)
        expr_html = re.sub(r"_([A-Za-z0-9])", r"<sub>\1</sub>", expr_html)
        expr_html = re.sub(r"\b([a-zA-Z])\b", r"<i>\1</i>", expr_html)
        return stash(f'<span class="math">{expr_html}</span>')

    text = re.sub(r"(?<!\$)\$([^$\n]+)\$(?!\$)", repl_math, text)

    # Stash existing simple inline HTML tags
    text = re.sub(
        r"</?(?:br|em|strong|sub|sup|code|a|span)\b[^>]*>",
        lambda m: stash(m.group(0)),
        text,
    )

    # Escape remaining HTML entities
    text = html.escape(text, quote=False)

    # Images ![alt](src)
    def repl_img(m: re.Match[str]) -> str:
        alt, src = m.group(1), m.group(2)
        return stash(f'<img src="{html.escape(src, quote=True)}" alt="{html.escape(alt, quote=True)}" loading="lazy" />')

    text = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", repl_img, text)

    # Links [label](url) — allow nested bold/italic inside label
    def repl_link(m: re.Match[str]) -> str:
        label, url = m.group(1), m.group(2)
        label_rendered = _format_emphasis(label)
        is_external = url.startswith("http://") or url.startswith("https://")
        extra = ' target="_blank" rel="noopener noreferrer"' if is_external else ""
        return stash(f'<a href="{html.escape(url, quote=True)}"{extra}>{label_rendered}</a>')

    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", repl_link, text)

    # Emphasis outside links
    text = _format_emphasis(text)

    # Restore stashed HTML (iterate in reverse to handle nested stashes)
    for idx in range(len(placeholders) - 1, -1, -1):
        text = text.replace(f"\x00HTML{idx}\x00", placeholders[idx])

    return text


def _format_emphasis(text: str) -> str:
    text = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", text)
    return text


def split_table_row(line: str) -> List[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def is_table_divider(line: str) -> bool:
    cells = split_table_row(line)
    if not cells:
        return False
    return all(bool(re.fullmatch(r":?-{3,}:?", c)) for c in cells)


def parse_table_alignments(line: str) -> List[str]:
    aligns: List[str] = []
    for cell in split_table_row(line):
        if cell.startswith(":") and cell.endswith(":"):
            aligns.append("center")
        elif cell.endswith(":"):
            aligns.append("right")
        else:
            aligns.append("left")
    return aligns


def render_markdown(md_text: str) -> Tuple[str, List[Tuple[str, str]]]:
    """Convert GitHub-Flavored Markdown to semantic HTML and extract H2 TOC."""
    lines = md_text.splitlines()
    out: List[str] = []
    toc: List[Tuple[str, str]] = []
    used_ids: set[str] = set()

    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        # Blank line
        if not stripped:
            i += 1
            continue

        # Raw HTML block (<p align="center"> ... </p>, <sub> ... </sub>)
        html_open = re.match(r"^<(p|sub|div|figure)\b[^>]*>", stripped)
        if html_open:
            tag = html_open.group(1)
            block_lines = [line]
            if f"</{tag}>" not in stripped:
                i += 1
                while i < n:
                    block_lines.append(lines[i])
                    if f"</{tag}>" in lines[i]:
                        break
                    i += 1
            raw_block = "\n".join(block_lines)
            # Add semantic classes for centered editorial figures and footnotes
            if "<img " in raw_block:
                raw_block = raw_block.replace('<p align="center">', '<figure class="editorial-figure">')
                raw_block = raw_block.replace("</p>", "</figure>")
            elif stripped.startswith("<sub>"):
                raw_block = raw_block.replace("<sub>", '<aside class="editorial-footnote">')
                raw_block = raw_block.replace("</sub>", "</aside>")
            out.append(raw_block)
            i += 1
            continue

        # Horizontal rule
        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", stripped):
            out.append("<hr />")
            i += 1
            continue

        # Fenced code block
        if stripped.startswith("```"):
            lang = stripped[3:].strip()
            code_lines: List[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            cls = f' class="language-{html.escape(lang, quote=True)}"' if lang else ""
            out.append(f"<pre><code{cls}>{html.escape(chr(10).join(code_lines))}</code></pre>")
            i += 1
            continue

        # Headings (# through ####)
        heading_match = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if heading_match:
            level = len(heading_match.group(1))
            raw_heading = heading_match.group(2).strip()
            hid = slugify(raw_heading)
            base_hid = hid
            suffix = 2
            while hid in used_ids:
                hid = f"{base_hid}-{suffix}"
                suffix += 1
            used_ids.add(hid)
            rendered = render_inline(raw_heading)
            if level == 2:
                plain_label = re.sub(r"<[^>]+>", "", rendered)
                toc.append((hid, plain_label))
            out.append(f'<h{level} id="{hid}">{rendered}</h{level}>')
            i += 1
            continue

        # Pipe Table
        if "|" in stripped and i + 1 < n and is_table_divider(lines[i + 1]):
            headers = split_table_row(line)
            aligns = parse_table_alignments(lines[i + 1])
            i += 2
            rows: List[List[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(split_table_row(lines[i]))
                i += 1

            def cell_style(idx: int) -> str:
                align = aligns[idx] if idx < len(aligns) else "left"
                return f' style="text-align:{align}"' if align != "left" else ""

            ths = "".join(f"<th{cell_style(idx)}>{render_inline(c)}</th>" for idx, c in enumerate(headers))
            body_rows = []
            for r in rows:
                tds = "".join(f"<td{cell_style(idx)}>{render_inline(c)}</td>" for idx, c in enumerate(r))
                body_rows.append(f"<tr>{tds}</tr>")
            out.append(
                '<div class="table-wrap"><table>'
                f"<thead><tr>{ths}</tr></thead>"
                f"<tbody>{''.join(body_rows)}</tbody>"
                "</table></div>"
            )
            continue

        # Blockquote
        if stripped.startswith(">"):
            bq_lines: List[str] = []
            while i < n and lines[i].strip().startswith(">"):
                bq_lines.append(re.sub(r"^>\s?", "", lines[i].strip()))
                i += 1
            inner_html, _ = render_markdown("\n".join(bq_lines))
            out.append(f"<blockquote>{inner_html}</blockquote>")
            continue

        # Unordered list
        if re.match(r"^[-*]\s+", stripped):
            items: List[str] = []
            while i < n and re.match(r"^\s*[-*]\s+", lines[i]):
                item_text = re.sub(r"^\s*[-*]\s+", "", lines[i])
                i += 1
                # Collect continuation lines indented without a new marker
                while i < n and lines[i].strip() and not re.match(r"^\s*([-*]|\d+\.)\s+", lines[i]) and not lines[i].startswith("#"):
                    item_text += " " + lines[i].strip()
                    i += 1
                items.append(f"<li>{render_inline(item_text)}</li>")
            out.append(f"<ul>{''.join(items)}</ul>")
            continue

        # Ordered list
        if re.match(r"^\d+\.\s+", stripped):
            items = []
            while i < n and re.match(r"^\s*\d+\.\s+", lines[i]):
                item_text = re.sub(r"^\s*\d+\.\s+", "", lines[i])
                i += 1
                while i < n and lines[i].strip() and not re.match(r"^\s*([-*]|\d+\.)\s+", lines[i]) and not lines[i].startswith("#"):
                    item_text += " " + lines[i].strip()
                    i += 1
                items.append(f"<li>{render_inline(item_text)}</li>")
            out.append(f"<ol>{''.join(items)}</ol>")
            continue

        # Standard paragraph
        para_lines = [line.rstrip()]
        i += 1
        while i < n:
            nxt = lines[i]
            nxt_s = nxt.strip()
            if (
                not nxt_s
                or nxt_s.startswith("#")
                or nxt_s.startswith(">")
                or nxt_s.startswith("```")
                or re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", nxt_s)
                or re.match(r"^[-*]\s+", nxt_s)
                or re.match(r"^\d+\.\s+", nxt_s)
                or re.match(r"^<(p|sub|div|figure)\b[^>]*>", nxt_s)
                or ("|" in nxt_s and i + 1 < n and is_table_divider(lines[i + 1]))
            ):
                break
            para_lines.append(nxt.rstrip())
            i += 1

        # Respect Markdown trailing double-space hard breaks
        joined_parts: List[str] = []
        for idx, pl in enumerate(para_lines):
            if idx < len(para_lines) - 1 and pl.endswith("  "):
                joined_parts.append(render_inline(pl.strip()) + "<br />")
            else:
                joined_parts.append(render_inline(pl.strip()) + (" " if idx < len(para_lines) - 1 else ""))
        out.append(f"<p>{''.join(joined_parts).strip()}</p>")

    return "\n".join(out), toc


def parse_date(date_str: str) -> dt.date:
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(date_str.strip(), fmt).date()
        except ValueError:
            continue
    return dt.date.today()


def load_briefings() -> List[Briefing]:
    briefings: List[Briefing] = []
    if not BRIEFINGS_DIR.exists():
        return briefings

    for folder in sorted(BRIEFINGS_DIR.iterdir()):
        readme = folder / "README.md"
        if not folder.is_dir() or not readme.exists():
            continue

        raw = readme.read_text(encoding="utf-8")
        slug = folder.name

        num_match = re.match(r"^(\d+)-", slug)
        issue_num = int(num_match.group(1)) if num_match else 0

        title_match = re.search(r"^#\s+(.+)$", raw, flags=re.MULTILINE)
        full_title = title_match.group(1).strip() if title_match else slug
        short_title = re.sub(r"^Briefing\s+#\d+\s*[—–-]\s*", "", full_title).strip()

        pub_match = re.search(r"\*\*Published:\*\*\s*([^\n]+)", raw)
        published_str = pub_match.group(1).strip() if pub_match else "2026"
        published_date = parse_date(published_str)

        scope_match = re.search(r"\*\*Scope:\*\*\s*([^\n]+)", raw)
        scope_raw = scope_match.group(1).strip() if scope_match else ""
        scope_plain = re.sub(r"\*\*([^*]+)\*\*", r"\1", scope_raw)

        # Extract hero image from first <img src="...">
        hero_match = re.search(r'<img\s+[^>]*src="([^"]+)"', raw)
        hero_rel = hero_match.group(1).lstrip("./") if hero_match else None

        # Extract executive summary first paragraph as card excerpt
        exec_match = re.search(r"###\s+Executive Summary\s*\n+([^\n]+)", raw)
        excerpt = exec_match.group(1).strip() if exec_match else scope_plain
        excerpt = re.sub(r"\*\*([^*]+)\*\*", r"\1", excerpt)

        # Remove the leading hero image block, H1, and Published/Scope header
        # because our article template renders a refined hero header block.
        body_md = raw
        if hero_match:
            body_md = re.sub(r'<p align="center">\s*<img[^>]+>\s*</p>\s*', "", body_md, count=1)
        body_md = re.sub(r"^#\s+.+\n+", "", body_md, count=1, flags=re.MULTILINE)
        body_md = re.sub(r"^\*\*Published:\*\*.*\n(?:\*\*Scope:\*\*.*\n)?\s*---\s*\n+", "", body_md, count=1, flags=re.MULTILINE)

        word_count = len(re.findall(r"\b\w+\b", body_md))
        reading_minutes = max(2, math.ceil(word_count / 230))

        body_html, toc = render_markdown(body_md)

        briefings.append(
            Briefing(
                slug=slug,
                issue_num=issue_num,
                title=full_title,
                short_title=short_title,
                published_str=published_str,
                published_date=published_date,
                scope=scope_plain,
                excerpt=excerpt,
                hero_rel=hero_rel,
                reading_minutes=reading_minutes,
                body_html=body_html,
                toc=toc,
                source_path=f"briefings/{slug}/README.md",
            )
        )

    briefings.sort(key=lambda b: (b.published_date, b.issue_num), reverse=True)
    return briefings


FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#090D16"/>'
    '<path d="M10 42 A26 26 0 0 1 54 42" fill="none" stroke="#F5C67E" stroke-width="3" stroke-linecap="round"/>'
    '<path d="M16 32 A22 22 0 0 1 48 32" fill="none" stroke="#64748B" stroke-width="1.5" stroke-dasharray="2 4"/>'
    '<circle cx="32" cy="48" r="14" fill="#0F172A"/>'
    "</svg>"
)

CSS = r"""
:root {
  --bg: #090D16;
  --surface: #0E1525;
  --surface-elevated: rgba(15, 23, 42, 0.78);
  --border: rgba(148, 163, 184, 0.16);
  --border-accent: rgba(245, 198, 126, 0.38);
  --text: #E6ECF5;
  --text-muted: #94A3B8;
  --text-soft: #CBD5E1;
  --accent: #F5C67E;
  --accent-dim: rgba(245, 198, 126, 0.12);
  --sky: #7DD3FC;
  --max-page: 1020px;
  --max-prose: 760px;
  --radius: 14px;
}

*, *::before, *::after { box-sizing: border-box; }

html {
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  line-height: 1.72;
  -webkit-font-smoothing: antialiased;
  scroll-behavior: smooth;
}

body {
  margin: 0;
  min-height: 100vh;
  background:
    radial-gradient(900px 420px at 50% -120px, rgba(245, 198, 126, 0.09), transparent 70%),
    radial-gradient(700px 360px at 85% 10%, rgba(125, 211, 252, 0.05), transparent 65%),
    var(--bg);
  display: flex;
  flex-direction: column;
}

a {
  color: var(--accent);
  text-decoration: none;
  text-underline-offset: 3px;
  transition: color 0.15s ease, opacity 0.15s ease;
}

a:hover {
  color: #FCE0B0;
  text-decoration: underline;
}

/* Header */
.site-header {
  position: sticky;
  top: 0;
  z-index: 40;
  backdrop-filter: blur(14px);
  -webkit-backdrop-filter: blur(14px);
  background: rgba(9, 13, 22, 0.82);
  border-bottom: 1px solid var(--border);
}

.header-inner {
  max-width: var(--max-page);
  margin: 0 auto;
  padding: 0.9rem 1.5rem;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 1rem;
}

.brand {
  display: inline-flex;
  align-items: center;
  gap: 0.65rem;
  color: var(--text);
  font-weight: 600;
  letter-spacing: 0.01em;
  font-size: 1rem;
}

.brand:hover {
  color: var(--text);
  text-decoration: none;
}

.brand-mark {
  width: 24px;
  height: 24px;
  border-radius: 6px;
}

.brand-slash {
  color: var(--text-muted);
  font-weight: 400;
}

.brand-sub {
  color: var(--accent);
  font-weight: 500;
}

.nav {
  display: flex;
  align-items: center;
  gap: 1.25rem;
  font-size: 0.9rem;
}

.nav a {
  color: var(--text-muted);
}

.nav a:hover {
  color: var(--text);
  text-decoration: none;
}

/* Main containers */
main {
  flex: 1;
  width: 100%;
}

.container {
  max-width: var(--max-page);
  margin: 0 auto;
  padding: 2.75rem 1.5rem 4.5rem;
}

.prose-container {
  max-width: var(--max-prose);
  margin: 0 auto;
  padding: 2.25rem 1.5rem 4.5rem;
}

/* Home Hero */
.home-hero {
  border: 1px solid var(--border);
  border-radius: 18px;
  overflow: hidden;
  background: var(--surface);
  margin-bottom: 3rem;
}

.home-hero-media {
  position: relative;
  aspect-ratio: 21 / 8;
  overflow: hidden;
  background: #060910;
  border-bottom: 1px solid var(--border);
}

.home-hero-media img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}

.home-hero-body {
  padding: 2rem 2.25rem 2.25rem;
}

.eyebrow {
  display: inline-flex;
  align-items: center;
  gap: 0.45rem;
  font-size: 0.76rem;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.12em;
  color: var(--accent);
  margin-bottom: 0.75rem;
}

.home-hero h1 {
  margin: 0 0 0.75rem;
  font-size: clamp(1.85rem, 3.6vw, 2.5rem);
  line-height: 1.2;
  letter-spacing: -0.02em;
  color: #F8FAFC;
}

.home-hero p {
  margin: 0 0 1.4rem;
  font-size: 1.06rem;
  color: var(--text-soft);
  max-width: 66ch;
}

.pillars {
  display: flex;
  flex-wrap: wrap;
  gap: 0.6rem;
}

.pillar {
  font-size: 0.82rem;
  color: var(--text-soft);
  background: rgba(148, 163, 184, 0.08);
  border: 1px solid var(--border);
  padding: 0.35rem 0.75rem;
  border-radius: 999px;
}

/* Section Heading */
.section-label {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 1.25rem;
  padding-bottom: 0.65rem;
  border-bottom: 1px solid var(--border);
}

.section-label h2 {
  margin: 0;
  font-size: 0.85rem;
  text-transform: uppercase;
  letter-spacing: 0.12em;
  color: var(--text-muted);
  font-weight: 600;
}

/* Briefing Cards */
.card-grid {
  display: grid;
  gap: 1.5rem;
}

.briefing-card {
  display: grid;
  grid-template-columns: minmax(0, 320px) minmax(0, 1fr);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  overflow: hidden;
  background: var(--surface);
  transition: border-color 0.2s ease, transform 0.2s ease;
  color: inherit;
}

.briefing-card:hover {
  border-color: var(--border-accent);
  transform: translateY(-2px);
  text-decoration: none;
}

.card-media {
  background: #060910;
  min-height: 210px;
  overflow: hidden;
}

.card-media img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}

.card-body {
  padding: 1.5rem 1.75rem;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 0.85rem;
}

.card-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.65rem;
  font-size: 0.8rem;
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
}

.issue-badge {
  background: var(--accent-dim);
  color: var(--accent);
  border: 1px solid rgba(245, 198, 126, 0.25);
  padding: 0.14rem 0.55rem;
  border-radius: 999px;
  font-weight: 600;
  letter-spacing: 0.06em;
  font-size: 0.72rem;
}

.card-title {
  margin: 0;
  font-size: 1.32rem;
  line-height: 1.32;
  color: #F8FAFC;
  letter-spacing: -0.01em;
}

.card-excerpt {
  margin: 0;
  font-size: 0.96rem;
  color: var(--text-soft);
  line-height: 1.62;
}

.card-cta {
  font-size: 0.88rem;
  font-weight: 600;
  color: var(--accent);
  margin-top: 0.25rem;
}

/* Article Page */
.back-link {
  display: inline-flex;
  align-items: center;
  gap: 0.4rem;
  font-size: 0.88rem;
  color: var(--text-muted);
  margin-bottom: 1.5rem;
}

.back-link:hover {
  color: var(--accent);
  text-decoration: none;
}

.article-header {
  margin-bottom: 2rem;
}

.article-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.65rem 1rem;
  font-size: 0.86rem;
  color: var(--text-muted);
  margin-bottom: 0.9rem;
  font-variant-numeric: tabular-nums;
}

.article-header h1 {
  margin: 0 0 0.9rem;
  font-size: clamp(1.85rem, 4vw, 2.55rem);
  line-height: 1.2;
  letter-spacing: -0.02em;
  color: #F8FAFC;
}

.article-scope {
  margin: 0;
  font-size: 1.04rem;
  color: var(--text-soft);
  line-height: 1.65;
}

.article-hero {
  margin: 1.75rem 0 2rem;
  border-radius: var(--radius);
  overflow: hidden;
  border: 1px solid var(--border);
  background: #060910;
}

.article-hero img {
  width: 100%;
  display: block;
}

/* Table of Contents */
.toc-box {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 1.15rem 1.35rem;
  margin-bottom: 2.25rem;
}

.toc-title {
  font-size: 0.76rem;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.12em;
  color: var(--text-muted);
  margin: 0 0 0.65rem;
}

.toc-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 0.35rem;
}

.toc-list a {
  color: var(--text-soft);
  font-size: 0.92rem;
}

.toc-list a:hover {
  color: var(--accent);
}

/* Article Prose */
.prose h2 {
  margin: 2.75rem 0 0.85rem;
  padding-top: 1.25rem;
  border-top: 1px solid var(--border);
  font-size: 1.55rem;
  line-height: 1.3;
  letter-spacing: -0.015em;
  color: #F8FAFC;
  scroll-margin-top: 5rem;
}

.prose h3 {
  margin: 1.75rem 0 0.6rem;
  font-size: 1.14rem;
  color: var(--accent);
  font-weight: 600;
  letter-spacing: 0.005em;
  scroll-margin-top: 5rem;
}

.prose p {
  margin: 0 0 1.15rem;
  color: var(--text-soft);
  font-size: 1.02rem;
}

.prose strong {
  color: #F1F5F9;
  font-weight: 600;
}

.prose em {
  color: #CBD5E1;
}

.prose ul, .prose ol {
  margin: 0 0 1.35rem;
  padding-left: 1.35rem;
  color: var(--text-soft);
}

.prose li {
  margin-bottom: 0.65rem;
  font-size: 1.01rem;
}

.prose li::marker {
  color: var(--accent);
}

.prose hr {
  border: 0;
  border-top: 1px solid var(--border);
  margin: 2.25rem 0;
}

.prose code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.88em;
  background: rgba(148, 163, 184, 0.12);
  padding: 0.12rem 0.38rem;
  border-radius: 5px;
  color: #F8FAFC;
}

.prose .math {
  font-family: "Times New Roman", Georgia, serif;
  font-size: 1.06em;
  color: #F8FAFC;
}

.editorial-figure {
  margin: 2rem 0;
  border-radius: var(--radius);
  overflow: hidden;
  border: 1px solid var(--border);
  background: #060910;
}

.editorial-figure img {
  width: 100%;
  display: block;
}

.table-wrap {
  width: 100%;
  overflow-x: auto;
  margin: 1.5rem 0 2rem;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--surface);
}

.prose table {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.92rem;
  line-height: 1.55;
}

.prose th {
  background: rgba(148, 163, 184, 0.08);
  color: #F8FAFC;
  font-weight: 600;
  text-align: left;
  padding: 0.8rem 1rem;
  border-bottom: 1px solid var(--border);
  white-space: nowrap;
}

.prose td {
  padding: 0.8rem 1rem;
  border-bottom: 1px solid rgba(148, 163, 184, 0.09);
  color: var(--text-soft);
  vertical-align: top;
}

.prose tbody tr:last-child td {
  border-bottom: 0;
}

.editorial-footnote {
  margin-top: 2.25rem;
  padding: 1rem 1.25rem;
  border-radius: 10px;
  background: rgba(148, 163, 184, 0.06);
  border: 1px solid var(--border);
  font-size: 0.88rem;
  color: var(--text-muted);
}

/* Footer */
.site-footer {
  border-top: 1px solid var(--border);
  background: rgba(6, 9, 16, 0.7);
}

.footer-inner {
  max-width: var(--max-page);
  margin: 0 auto;
  padding: 2rem 1.5rem;
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 1rem;
  font-size: 0.85rem;
  color: var(--text-muted);
}

.footer-links {
  display: flex;
  flex-wrap: wrap;
  gap: 1.15rem;
}

.footer-links a {
  color: var(--text-muted);
}

.footer-links a:hover {
  color: var(--accent);
}

@media (max-width: 780px) {
  .briefing-card {
    grid-template-columns: 1fr;
  }
  .home-hero-media {
    aspect-ratio: 16 / 9;
  }
  .home-hero-body {
    padding: 1.5rem;
  }
  .nav {
    gap: 0.85rem;
    font-size: 0.84rem;
  }
}
"""


def render_shell(
    *,
    page_title: str,
    description: str,
    canonical_url: str,
    og_image_url: Optional[str],
    og_type: str,
    asset_prefix: str,
    content_html: str,
) -> str:
    og_img_tags = ""
    if og_image_url:
        escaped_img = html.escape(og_image_url, quote=True)
        og_img_tags = (
            f'  <meta property="og:image" content="{escaped_img}" />\n'
            f'  <meta name="twitter:card" content="summary_large_image" />\n'
            f'  <meta name="twitter:image" content="{escaped_img}" />\n'
        )
    else:
        og_img_tags = '  <meta name="twitter:card" content="summary" />\n'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html.escape(page_title)}</title>
  <meta name="description" content="{html.escape(description, quote=True)}" />
  <link rel="canonical" href="{html.escape(canonical_url, quote=True)}" />
  <link rel="icon" type="image/svg+xml" href="{asset_prefix}favicon.svg" />
  <link rel="alternate" type="application/rss+xml" title="{html.escape(SITE_TITLE, quote=True)}" href="{SITE_BASE_URL}/feed.xml" />
  <link rel="stylesheet" href="{asset_prefix}style.css" />

  <meta property="og:site_name" content="{html.escape(SITE_TITLE, quote=True)}" />
  <meta property="og:type" content="{og_type}" />
  <meta property="og:title" content="{html.escape(page_title, quote=True)}" />
  <meta property="og:description" content="{html.escape(description, quote=True)}" />
  <meta property="og:url" content="{html.escape(canonical_url, quote=True)}" />
  <meta name="twitter:site" content="@sentient" />
  <meta name="twitter:title" content="{html.escape(page_title, quote=True)}" />
  <meta name="twitter:description" content="{html.escape(description, quote=True)}" />
{og_img_tags}</head>
<body>
  <header class="site-header">
    <div class="header-inner">
      <a class="brand" href="{asset_prefix}">
        <img class="brand-mark" src="{asset_prefix}favicon.svg" alt="" width="24" height="24" />
        <span>sentient <span class="brand-slash">/</span> <span class="brand-sub">briefings</span></span>
      </a>
      <nav class="nav" aria-label="Primary">
        <a href="{asset_prefix}">Briefings</a>
        <a href="{asset_prefix}feed.xml">RSS</a>
        <a href="{GITHUB_REPO_URL}" target="_blank" rel="noopener noreferrer">GitHub</a>
        <a href="{X_PROFILE_URL}" target="_blank" rel="noopener noreferrer">@sentient</a>
      </nav>
    </div>
  </header>

  <main>
{content_html}
  </main>

  <footer class="site-footer">
    <div class="footer-inner">
      <span><strong>sentient</strong> is an independent public-interest initiative focused on AGI awareness and society. Not affiliated with any crypto token or commercial AI lab.</span>
      <div class="footer-links">
        <a href="{asset_prefix}feed.xml">RSS Feed</a>
        <a href="{GITHUB_PROFILE_URL}" target="_blank" rel="noopener noreferrer">Observatory</a>
        <a href="{GITHUB_REPO_URL}" target="_blank" rel="noopener noreferrer">Source Repo</a>
        <a href="{X_PROFILE_URL}" target="_blank" rel="noopener noreferrer">@sentient</a>
      </div>
    </div>
  </footer>
</body>
</html>
"""


def render_home(briefings: List[Briefing]) -> str:
    featured_hero = (
        f"./{briefings[0].slug}/{briefings[0].hero_rel}"
        if briefings and briefings[0].hero_rel
        else ""
    )
    og_hero = (
        f"{SITE_BASE_URL}/{briefings[0].slug}/{briefings[0].hero_rel}"
        if briefings and briefings[0].hero_rel
        else None
    )

    cards_html = []
    for b in briefings:
        img_html = (
            f'<div class="card-media"><img src="./{b.slug}/{b.hero_rel}" alt="{html.escape(b.short_title, quote=True)}" /></div>'
            if b.hero_rel
            else ""
        )
        cards_html.append(
            f"""      <a class="briefing-card" href="./{b.slug}/">
        {img_html}
        <div class="card-body">
          <div>
            <div class="card-meta">
              <span class="issue-badge">BRIEFING #{b.issue_num:03d}</span>
              <span>{html.escape(b.published_str)}</span>
              <span>&middot;</span>
              <span>{b.reading_minutes} min read</span>
            </div>
            <h3 class="card-title">{html.escape(b.short_title)}</h3>
          </div>
          <p class="card-excerpt">{html.escape(b.excerpt)}</p>
          <span class="card-cta">Read briefing &rarr;</span>
        </div>
      </a>"""
        )

    hero_media_html = (
        f'      <div class="home-hero-media"><img src="{featured_hero}" alt="sentient briefings — AGI, society, and foresight" /></div>'
        if featured_hero
        else ""
    )

    body = f"""    <div class="container">
      <section class="home-hero">
{hero_media_html}
        <div class="home-hero-body">
          <div class="eyebrow">Independent AI &amp; Society Observatory</div>
          <h1>sentient / briefings</h1>
          <p>{html.escape(SITE_TAGLINE)}</p>
          <div class="pillars">
            <span class="pillar">Primary Sources First</span>
            <span class="pillar">Balanced Framing</span>
            <span class="pillar">Human-Reviewed PRs</span>
            <span class="pillar">Open &amp; Forkable</span>
          </div>
        </div>
      </section>

      <div class="section-label">
        <h2>Published Editions</h2>
        <a href="./feed.xml" style="font-size:0.84rem;">Subscribe via RSS</a>
      </div>

      <section class="card-grid" aria-label="Published Briefings">
{chr(10).join(cards_html)}
      </section>
    </div>"""

    return render_shell(
        page_title=SITE_TITLE,
        description=SITE_TAGLINE,
        canonical_url=f"{SITE_BASE_URL}/",
        og_image_url=og_hero,
        og_type="website",
        asset_prefix="./",
        content_html=body,
    )


def render_briefing_page(b: Briefing) -> str:
    canonical = f"{SITE_BASE_URL}/{b.slug}/"
    og_img = f"{SITE_BASE_URL}/{b.slug}/{b.hero_rel}" if b.hero_rel else None

    hero_block = (
        f'      <figure class="article-hero"><img src="./{b.hero_rel}" alt="{html.escape(b.short_title, quote=True)}" /></figure>'
        if b.hero_rel
        else ""
    )

    toc_block = ""
    if b.toc:
        toc_items = "\n".join(
            f'          <li><a href="#{hid}">{html.escape(label)}</a></li>'
            for hid, label in b.toc
        )
        toc_block = f"""      <nav class="toc-box" aria-label="Table of contents">
        <p class="toc-title">In This Briefing</p>
        <ul class="toc-list">
{toc_items}
        </ul>
      </nav>"""

    source_url = f"{GITHUB_REPO_URL}/blob/main/{b.source_path}"
    body = f"""    <article class="prose-container">
      <a class="back-link" href="../">&larr; All Briefings</a>

      <header class="article-header">
        <div class="article-meta">
          <span class="issue-badge">BRIEFING #{b.issue_num:03d}</span>
          <span>{html.escape(b.published_str)}</span>
          <span>&middot;</span>
          <span>{b.reading_minutes} min read</span>
          <span>&middot;</span>
          <a href="{source_url}" target="_blank" rel="noopener noreferrer">View Markdown on GitHub</a>
        </div>
        <h1>{html.escape(b.short_title)}</h1>
        <p class="article-scope">{html.escape(b.scope)}</p>
      </header>

{hero_block}
{toc_block}

      <div class="prose">
{b.body_html}
      </div>
    </article>"""

    return render_shell(
        page_title=f"{b.short_title} — {SITE_TITLE}",
        description=b.excerpt,
        canonical_url=canonical,
        og_image_url=og_img,
        og_type="article",
        asset_prefix="../",
        content_html=body,
    )


def render_rss(briefings: List[Briefing]) -> str:
    now_rfc = dt.datetime.now(dt.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    items = []
    for b in briefings:
        link = f"{SITE_BASE_URL}/{b.slug}/"
        pub_dt = dt.datetime(b.published_date.year, b.published_date.month, b.published_date.day, 12, 0, tzinfo=dt.timezone.utc)
        pub_rfc = pub_dt.strftime("%a, %d %b %Y %H:%M:%S +0000")
        items.append(
            f"""    <item>
      <title>{html.escape(b.title)}</title>
      <link>{html.escape(link)}</link>
      <guid isPermaLink="true">{html.escape(link)}</guid>
      <pubDate>{pub_rfc}</pubDate>
      <description>{html.escape(b.excerpt)}</description>
    </item>"""
        )

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>{html.escape(SITE_TITLE)}</title>
    <link>{SITE_BASE_URL}/</link>
    <description>{html.escape(SITE_TAGLINE)}</description>
    <language>en-us</language>
    <lastBuildDate>{now_rfc}</lastBuildDate>
    <atom:link href="{SITE_BASE_URL}/feed.xml" rel="self" type="application/rss+xml" />
{chr(10).join(items)}
  </channel>
</rss>
"""


def build() -> None:
    if OUT_DIR.exists():
        shutil.rmtree(OUT_DIR)
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    briefings = load_briefings()

    # Core site assets
    (OUT_DIR / ".nojekyll").write_text("", encoding="utf-8")
    (OUT_DIR / "style.css").write_text(CSS.strip() + "\n", encoding="utf-8")
    (OUT_DIR / "favicon.svg").write_text(FAVICON_SVG, encoding="utf-8")

    # Home page & RSS feed
    (OUT_DIR / "index.html").write_text(render_home(briefings), encoding="utf-8")
    (OUT_DIR / "feed.xml").write_text(render_rss(briefings), encoding="utf-8")

    # Individual briefing pages & local assets
    for b in briefings:
        dest = OUT_DIR / b.slug
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "index.html").write_text(render_briefing_page(b), encoding="utf-8")

        src_assets = BRIEFINGS_DIR / b.slug / "assets"
        if src_assets.exists():
            shutil.copytree(src_assets, dest / "assets", dirs_exist_ok=True)

    print(f"Built {len(briefings)} briefing(s) into {OUT_DIR}")


if __name__ == "__main__":
    build()
