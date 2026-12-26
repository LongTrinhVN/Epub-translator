"""Chuyển đổi định dạng: PDF -> EPUB3 chuẩn, EPUB -> PDF (khổ điện thoại/tablet).

pdf_to_epub: đọc PDF có lớp chữ (không phải bản scan), dựng EPUB3 có
  - mục lục (nav.xhtml + toc.ncx) từ outline của PDF, hoặc từ tiêu đề nhận diện được
  - page-list + pagebreak: số trang in lấy từ page labels của PDF, hoặc số in ở chân trang
  - bảng thành <table>, hình thành <img>, công thức/biểu đồ vector thành ảnh
  - bỏ đầu trang/chân trang lặp, nối đoạn bị ngắt giữa hai trang, bỏ gạch nối cuối dòng
epub_to_pdf: dựng PDF từ EPUB bằng WeasyPrint, có mục lục kèm số trang, bookmark, ảnh, bảng.
"""
import base64
import html as htmllib
import io
import posixpath
import re
import uuid
import zipfile
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import unquote

from bs4 import BeautifulSoup

try:
    import pymupdf as fitz
except ImportError:  # phiên bản cũ
    import fitz

LIGATURES = {"ﬁ": "fi", "ﬂ": "fl", "ﬀ": "ff", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st", "\xad": ""}
CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")
SENT_END = tuple(".!?:;…”\"’')]»")
MATH_FONT = re.compile(r"math|cmmi|cmsy|cmex|cmr\d|symbol|stix|mt\s?extra|euclid|msbm|eufm", re.I)
MATH_CHARS = set("∑∫√≈≤≥±×÷∂∇∞πσμΔλθαβγδεζηικνξρτφχψωΩ=<>^_{}≠∈∉⊂⊃∪∩→←↔∀∃¬∧∨")
PAGE_NUM = re.compile(r"^\s*(?:[-–—]\s*)?(\d{1,4}|[ivxlcdm]{1,7})(?:\s*[-–—])?\s*$", re.I)
CHAPTER = re.compile(r"^(?:chương|chapter|phần|part)\s+(?:\d{1,3}|[IVXL]{1,7})\b(?!\s*[,;)]).{0,70}$", re.I)
ROMAN = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}


def esc(s: str) -> str:
    s = CTRL.sub("", s)
    for a, b in LIGATURES.items():
        s = s.replace(a, b)
    return htmllib.escape(s, quote=False)


def roman(n: int) -> str:
    out = ""
    for v, r in ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
                 (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
        while n >= v:
            out += r
            n -= v
    return out


def xml_attr(s: str) -> str:
    return htmllib.escape(s, quote=True)


# ---------------------------------------------------------------------------- PDF -> EPUB
class _Line:
    __slots__ = ("x0", "y0", "x1", "y1", "size", "html", "text", "bold", "chars", "mathchars")

    def __init__(self):
        self.mathchars = 0


def _line_from(spans):
    ln = _Line()
    parts, chars, sz, bold_chars = [], 0, 0.0, 0
    x0 = y0 = 1e9
    x1 = y1 = -1e9
    groups = []
    for sp in spans:
        t = sp.get("text", "")
        if not t.strip() and not t:
            continue
        flags, font = sp.get("flags", 0), sp.get("font", "")
        it = bool(flags & 2) or bool(re.search(r"italic|oblique", font, re.I))
        bd = bool(flags & 16) or bool(re.search(r"bold|black|heavy", font, re.I))
        sup = bool(flags & 1)
        n = len(t.strip())
        chars += n
        sz += sp.get("size", 0) * n
        if bd:
            bold_chars += n
        if MATH_FONT.search(font):
            ln.mathchars += n
        ln.mathchars += sum(1 for c in t if c in MATH_CHARS and not MATH_FONT.search(font))
        bb = sp["bbox"]
        x0, y0, x1, y1 = min(x0, bb[0]), min(y0, bb[1]), max(x1, bb[2]), max(y1, bb[3])
        key = (it, bd, sup)
        if groups and groups[-1][0] == key:
            groups[-1][1].append(t)
        else:
            groups.append([key, [t]])
    for (it, bd, sup), ts in groups:
        s = esc("".join(ts))
        if not s.strip():
            parts.append(s)
            continue
        lead, core, trail = re.match(r"^(\s*)(.*?)(\s*)$", s, re.S).groups()
        if sup:
            core = f"<sup>{core}</sup>"
        if it:
            core = f"<em>{core}</em>"
        if bd:
            core = f"<strong>{core}</strong>"
        parts.append(lead + core + trail)
    ln.x0, ln.y0, ln.x1, ln.y1 = x0, y0, x1, y1
    ln.size = sz / chars if chars else 0
    ln.chars = chars
    ln.bold = chars > 0 and bold_chars / chars > 0.8
    ln.html = "".join(parts)
    ln.text = re.sub(r"<[^>]+>", "", ln.html)
    return ln


def _plain(html: str) -> str:
    return htmllib.unescape(re.sub(r"<[^>]+>", "", html or ""))


def _inside(bb, rect, tol=2):
    cx, cy = (bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2
    return rect[0] - tol <= cx <= rect[2] + tol and rect[1] - tol <= cy <= rect[3] + tol


def _read_order(blocks, width):
    """Sắp thứ tự đọc: chia dải theo khối rộng toàn trang, trong dải 2 cột thì cột trái trước."""
    bs = sorted(blocks, key=lambda b: (b["bbox"][1], b["bbox"][0]))
    bands, cur = [], []
    for b in bs:
        w = b["bbox"][2] - b["bbox"][0]
        if w > 0.62 * width:
            if cur:
                bands.append(("cols", cur))
                cur = []
            bands.append(("full", [b]))
        else:
            cur.append(b)
    if cur:
        bands.append(("cols", cur))
    out = []
    for kind, bl in bands:
        if kind == "full":
            out += bl
            continue
        left = [b for b in bl if b["bbox"][0] < width * 0.5 and b["bbox"][2] <= width * 0.56]
        right = [b for b in bl if b["bbox"][0] >= width * 0.46 and b["bbox"][0] >= width * 0.5]
        if len(left) >= 2 and len(right) >= 2 and len(left) + len(right) >= len(bl) - 1:
            rest = [b for b in bl if b not in left and b not in right]
            out += sorted(left, key=lambda b: b["bbox"][1]) + sorted(right, key=lambda b: b["bbox"][1]) + rest
        else:
            out += bl
    return out


def _paragraphs(lines, body):
    """Gộp các dòng của một khối thành đoạn: bỏ gạch nối cuối dòng, tách đoạn theo thụt đầu dòng/dòng cuối ngắn."""
    paras, cur = [], []
    bx0 = min(l.x0 for l in lines)
    bx1 = max(l.x1 for l in lines)
    for i, l in enumerate(lines):
        if cur:
            p = cur[-1]
            ends = p.text.rstrip().endswith(SENT_END)
            indent = l.x0 > bx0 + 0.8 * body
            short_prev = p.x1 < bx1 - 3.0 * body
            gap = l.y0 - p.y1 > 0.55 * max(p.size, 1)
            if (ends and (indent or short_prev)) or gap:
                paras.append(cur)
                cur = []
        cur.append(l)
    if cur:
        paras.append(cur)
    out = []
    for ps in paras:
        txt = ""
        for l in ps:
            h = l.html.strip()
            if not txt:
                txt = h
                continue
            plain_prev = _plain(txt).rstrip()
            if plain_prev.endswith("-") and re.match(r"[a-zà-ỹ]", _plain(h)[:1] or ""):
                txt = re.sub(r"-(</[a-z]+>)?\s*$", r"\1", txt) + h
            elif plain_prev.endswith("-"):
                txt += h
            else:
                txt += " " + h
        out.append(txt)
    return out


def pdf_to_epub(pdf_bytes: bytes, title: str = None, language: str = "en", log=print, fallback_title: str = None):
    """Trả về (epub_bytes, report). Ném ValueError nếu PDF mã hoá hoặc là bản scan."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    if doc.needs_pass:
        raise ValueError("PDF đang đặt mật khẩu. Hãy bỏ mật khẩu rồi tải lại.")
    n_pages = len(doc)
    if n_pages == 0:
        raise ValueError("PDF không có trang nào.")
    meta = doc.metadata or {}
    title = (title or meta.get("title") or fallback_title or "").strip() or "Untitled"
    author = (meta.get("author") or "").strip()
    report = dict(pages=n_pages, images=0, tables=0, formulas=0, figures=0, chapters=0, toc_entries=0,
                  page_labels="", warnings=[])

    # ---- 1) thống kê cỡ chữ + vùng đầu/chân trang
    size_count, page_dicts, margin_texts = Counter(), [], Counter()
    total_chars = 0
    for i in range(n_pages):
        pg = doc[i]
        d = pg.get_text("dict", flags=0)
        H = pg.rect.height
        for b in d["blocks"]:
            if b["type"] != 0:
                continue
            for ln in b["lines"]:
                for sp in ln["spans"]:
                    n = len(sp["text"].strip())
                    total_chars += n
                    if n:
                        size_count[round(sp["size"] * 2) / 2] += n
            y0, y1 = b["bbox"][1], b["bbox"][3]
            if y1 < H * 0.09 or y0 > H * 0.91:
                t = re.sub(r"\d+", "#", " ".join(sp["text"] for ln in b["lines"] for sp in ln["spans"]).strip())
                if t:
                    margin_texts[t.lower()] += 1
    if total_chars < max(200, 40 * n_pages):
        raise ValueError("PDF gần như không có lớp chữ (có thể là bản scan). Cần OCR trước khi dịch; "
                         "công cụ này chưa hỗ trợ OCR.")
    body = size_count.most_common(1)[0][0]
    repeated = {t for t, c in margin_texts.items() if c >= max(3, 0.3 * n_pages)}

    # ---- 2) trang: danh sách phần tử
    pages = []
    det_numbers = {}
    heading_sizes = Counter()
    img_no = 0
    assets = {}   # tên file -> (bytes, mime)

    def add_asset(data, ext):
        nonlocal img_no
        img_no += 1
        name = f"img_{img_no:04d}.{ext}"
        assets[name] = (data, {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                               "gif": "image/gif"}[ext])
        return name

    for i in range(n_pages):
        pg = doc[i]
        d = pg.get_text("dict")
        W, H = pg.rect.width, pg.rect.height
        items = []
        try:
            tabs = pg.find_tables().tables
        except Exception:
            tabs = []
        tab_rects = [tuple(t.bbox) for t in tabs]
        clusters = []
        try:
            for r in pg.cluster_drawings():
                r = tuple(r)
                if (r[2] - r[0]) >= 60 and (r[3] - r[1]) >= 60 and (r[2] - r[0]) * (r[3] - r[1]) >= 0.03 * W * H \
                        and not any(_inside(r, tr, 10) or _inside(tr, r, 10) for tr in tab_rects):
                    clusters.append(r)
        except Exception:
            pass
        words_all = None
        keep_clusters = []
        for r in clusters:
            if words_all is None:
                words_all = pg.get_text("words")
            nin = sum(1 for w in words_all if _inside(w[:4], r, 0))
            if nin <= 60:
                keep_clusters.append(r)
        text_blocks = []
        for b in d["blocks"]:
            bb = b["bbox"]
            if b["type"] == 1:
                if (bb[2] - bb[0]) >= 30 and (bb[3] - bb[1]) >= 20 and not any(_inside(bb, c) for c in keep_clusters):
                    items.append(dict(type="img", bbox=bb, data=b["image"], ext=b.get("ext", "png"),
                                      y=bb[1]))
                continue
            lines = [_line_from(ln["spans"]) for ln in b["lines"]]
            lines = [l for l in lines if l.chars]
            if not lines:
                continue
            raw = " ".join(l.text for l in lines).strip()
            norm = re.sub(r"\d+", "#", raw).lower()
            in_margin = bb[3] < H * 0.09 or bb[1] > H * 0.91
            if in_margin and (norm in repeated or PAGE_NUM.match(raw)):
                m = PAGE_NUM.match(raw)
                if m and bb[1] > H * 0.8 or (m and bb[3] < H * 0.12):
                    det_numbers[i] = m.group(1)
                continue
            if any(_inside(bb, tr) for tr in tab_rects) or any(_inside(bb, c) for c in keep_clusters):
                continue
            text_blocks.append(dict(bbox=bb, lines=lines))
        for blk in _read_order(text_blocks, W):
            lines = blk["lines"]
            chars = sum(l.chars for l in lines)
            size = sum(l.size * l.chars for l in lines) / chars
            mathfrac = sum(l.mathchars for l in lines) / max(chars, 1)
            bold = all(l.bold for l in lines)
            bb = blk["bbox"]
            raw = " ".join(l.text for l in lines).strip()
            if mathfrac >= 0.3 and chars < 200:
                items.append(dict(type="math", bbox=bb, alt=raw, y=bb[1]))
                continue
            if size < body * 0.88 and bb[1] > H * 0.55:
                for ptxt in _paragraphs(lines, body):
                    items.append(dict(type="note", html=ptxt, y=bb[1]))
                continue
            if chars <= 90 and not raw.endswith((".", ",", ";")) and CHAPTER.match(raw):
                top_size = max(max(size_count), body * 1.15)
                heading_sizes[top_size] += 1
                items.append(dict(type="h", html=esc(" ".join(l.text.strip() for l in lines)),
                                  hs=top_size, y=bb[1]))
                continue
            is_head = (size >= body * 1.15 and chars <= 250) or \
                      (bold and chars <= 90 and not raw.endswith(".") and size >= body * 0.95)
            if is_head:
                level_size = round(size * 2) / 2 if size >= body * 1.15 else 0
                if level_size:
                    heading_sizes[level_size] += 1
                items.append(dict(type="h", html=esc(" ".join(l.text.strip() for l in lines)),
                                  hs=level_size, y=bb[1]))
                continue
            for ptxt in _paragraphs(lines, body):
                items.append(dict(type="p", html=ptxt, y=bb[1]))
        for t, tr in zip(tabs, tab_rects):
            try:
                rows = t.extract()
            except Exception:
                continue
            rows = [[(c or "").replace("\n", " ").strip() for c in r] for r in rows if r]
            if rows and any(any(c for c in r) for r in rows):
                items.append(dict(type="table", rows=rows, y=tr[1]))
        for r in keep_clusters:
            items.append(dict(type="fig", bbox=r, page=i, y=r[1]))
        # công thức/hình vector: render ảnh
        for it in items:
            if it["type"] in ("math", "fig"):
                clip = fitz.Rect(*it["bbox"]) + (-3, -3, 3, 3)
                clip = clip & pg.rect
                pix = pg.get_pixmap(clip=clip, dpi=220 if it["type"] == "math" else 150)
                it["data"], it["ext"] = pix.tobytes("png"), "png"
                it["alt"] = it.get("alt", "") or "Figure"
        # thứ tự: phần tử văn bản giữ thứ tự đọc; bảng/hình/ảnh chèn theo toạ độ y
        flow = [it for it in items if it["type"] in ("p", "h", "note")]
        special = [it for it in items if it["type"] in ("table", "img", "math", "fig")]
        main = [it for it in flow if it["type"] != "note"]
        notes = [it for it in flow if it["type"] == "note"]
        merged = []
        sp_sorted = sorted(special, key=lambda x: x["y"])
        si = 0
        for it in main:
            while si < len(sp_sorted) and sp_sorted[si]["y"] <= it["y"]:
                merged.append(sp_sorted[si])
                si += 1
            merged.append(it)
        merged += sp_sorted[si:]
        joined = []
        for it in merged:
            if joined and it["type"] == "p" and joined[-1]["type"] == "p":
                ta, tb = _plain(joined[-1]["html"]).rstrip(), _plain(it["html"]).lstrip()
                if ta and tb and not ta.endswith(SENT_END) and tb[0].islower():
                    h = joined[-1]["html"].rstrip()
                    if ta.endswith("-"):
                        h = re.sub(r"-(</[a-z]+>)?\s*$", r"\1", h) + it["html"].lstrip()
                    else:
                        h = h + " " + it["html"].lstrip()
                    joined[-1]["html"] = h
                    continue
            joined.append(it)
        pages.append(dict(idx=i, items=joined + notes))

    # ---- 3) số trang in
    labels, src = {}, ""
    try:
        lab = [doc[i].get_label() for i in range(n_pages)]
        if any(lab) and len(set(lab)) > 1:
            labels = {i: (lab[i] or str(i + 1)) for i in range(n_pages)}
            src = "page labels của PDF"
    except Exception:
        pass
    if not labels and det_numbers:
        arabic = {i: int(v) for i, v in det_numbers.items() if v.isdigit()}
        offs = Counter(n - i for i, n in arabic.items())
        if offs:
            off, cnt = offs.most_common(1)[0]
            if cnt >= max(3, 0.25 * n_pages):
                for i in range(n_pages):
                    n = i + off
                    labels[i] = str(n) if n >= 1 else roman(i + 1)
                src = "số in ở chân trang"
    if not labels:
        labels = {i: str(i + 1) for i in range(n_pages)}
        src = "đánh số theo thứ tự trang PDF (PDF không có page labels và không thấy số in ổn định)"
        report["warnings"].append("Không xác định được số trang in thật; dùng số thứ tự trang của file PDF.")
    report["page_labels"] = src

    # ---- 4) cấp tiêu đề
    sizes = sorted(heading_sizes, reverse=True)
    def hlevel(it):
        if not it["hs"]:
            return 3
        return min(sizes.index(it["hs"]) + 1, 3) if it["hs"] in sizes else 3

    def marker(i):
        lb = labels[i]
        return (f'<span epub:type="pagebreak" role="doc-pagebreak" id="page_{i + 1}" '
                f'aria-label="{xml_attr(lb)}" title="{xml_attr(lb)}"/>')

    # ---- 6) chapters từ outline PDF hoặc tiêu đề
    toc = doc.get_toc(simple=True)
    toc = [(l, t.strip(), p - 1) for l, t, p in toc if t.strip() and 1 <= p <= n_pages]
    report["toc_entries"] = len(toc)
    starts = []
    if toc:
        lv = min(l for l, _, _ in toc)
        top = [(t, p) for l, t, p in toc if l == lv]
        if len(top) < 2:
            lv2 = sorted({l for l, _, _ in toc})
            for L in lv2[1:]:
                top = [(t, p) for l, t, p in toc if l == L]
                if len(top) >= 2:
                    break
        seen = set()
        for t, p in top:
            if p not in seen:
                seen.add(p)
                starts.append((p, t))
    if not starts:
        h1_pages = []
        for pgd in pages:
            for it in pgd["items"]:
                if it["type"] == "h" and hlevel(it) == 1:
                    h1_pages.append((pgd["idx"], _plain(it["html"])[:80]))
                    break
        starts = h1_pages
    if not starts or starts[0][0] != 0:
        starts = [(0, title)] + [s for s in starts if s[0] != 0]
    if len(starts) == 1 and n_pages > 30:
        starts = [(p, f"Phần {k + 1}") for k, p in enumerate(range(0, n_pages, 25))]
    starts.sort()
    chapters = []
    for k, (p, t) in enumerate(starts):
        end = starts[k + 1][0] if k + 1 < len(starts) else n_pages
        chapters.append(dict(file=f"ch{k + 1:03d}.xhtml", title=t, p0=p, p1=end))
    report["chapters"] = len(chapters)
    page_file = {}
    for c in chapters:
        for i in range(c["p0"], c["p1"]):
            page_file[i] = c["file"]

    # ---- 5) nối đoạn qua trang
    first_marker_inline = {}
    for a, b in zip(pages, pages[1:]):
        mains_a = [x for x in a["items"] if x["type"] in ("p", "h", "table", "img", "math", "fig")]
        mains_b = [x for x in b["items"] if x["type"] in ("p", "h", "table", "img", "math", "fig")]
        if not mains_a or not mains_b:
            continue
        if page_file[a["idx"]] != page_file[b["idx"]]:
            continue
        la, fb = mains_a[-1], mains_b[0]
        if la["type"] == "p" and fb["type"] == "p":
            ta, tb = _plain(la["html"]).rstrip(), _plain(fb["html"]).lstrip()
            if ta and tb and not ta.endswith(SENT_END) and not tb[0].isupper() or (ta.endswith("-") and tb[:1].islower()):
                mk = ("PAGE", b["idx"])
                if ta.endswith("-") and tb[:1].islower():
                    la["html"] = re.sub(r"-(</[a-z]+>)?\s*$", r"\1", la["html"]) + mk[0] + str(mk[1]) + "\x00" + fb["html"]
                else:
                    la["html"] = la["html"].rstrip() + mk[0] + str(mk[1]) + "\x00 " + fb["html"].lstrip()
                b["items"].remove(fb)
                first_marker_inline[b["idx"]] = True

    # ---- 7) sinh xhtml
    def render_item(it):
        t = it["type"]
        if t == "p":
            return f"<p>{it['html']}</p>"
        if t == "note":
            return f'<p class="note">{it["html"]}</p>'
        if t == "h":
            lv = hlevel(it)
            return f"<h{lv}>{it['html']}</h{lv}>"
        if t == "table":
            rows = it["rows"]
            out = ["<table>"]
            for r_i, r in enumerate(rows):
                tag = "th" if r_i == 0 and len(rows) > 1 else "td"
                out.append("<tr>" + "".join(f"<{tag}>{esc(c)}</{tag}>" for c in r) + "</tr>")
            out.append("</table>")
            return "".join(out)
        if t in ("img", "math", "fig"):
            ext = (it.get("ext") or "png").lower()
            data = it["data"]
            if ext not in ("png", "jpg", "jpeg", "gif"):
                try:
                    pix = fitz.Pixmap(data)
                    if pix.n - pix.alpha >= 4:
                        pix = fitz.Pixmap(fitz.csRGB, pix)
                    data, ext = pix.tobytes("png"), "png"
                except Exception:
                    return ""
            name = add_asset(data, ext)
            cls = {"img": "image", "math": "math", "fig": "figure"}[t]
            alt = esc(it.get("alt") or "") or "Image"
            if t == "math":
                return f'<p class="math"><img src="../images/{name}" alt="{xml_attr(it.get("alt") or "Formula")}"/></p>'
            return f'<figure class="{cls}"><img src="../images/{name}" alt="{alt}"/></figure>'
        return ""

    chap_html = {}
    for c in chapters:
        body_parts, head_ids = [], []
        for i in range(c["p0"], c["p1"]):
            pgd = pages[i]
            its = pgd["items"]
            mk = marker(i)
            inline_done = first_marker_inline.get(i, False)
            placed = inline_done
            parts = []
            for it in its:
                r = render_item(it)
                if it["type"] == "img":
                    report["images"] += 1
                elif it["type"] == "table":
                    report["tables"] += 1
                elif it["type"] == "math":
                    report["formulas"] += 1
                elif it["type"] == "fig":
                    report["figures"] += 1
                if not r:
                    continue
                if not placed and it["type"] in ("p", "h"):
                    r = re.sub(r"^(<(?:p|h\d)[^>]*>)", lambda m: m.group(1) + mk, r, 1)
                    placed = True
                parts.append(r)
            if not placed:
                parts.insert(0, f'<p class="pbwrap">{mk}</p>')
            body_parts.append("\n".join(parts))
        text = "\n".join(body_parts)
        # đánh dấu chỗ nối đoạn qua trang -> marker thật
        def sub_mark(m):
            return marker(int(m.group(1)))
        text = re.sub(r"PAGE(\d+)\x00", sub_mark, text)
        chap_html[c["file"]] = text

    # ---- 8) mục lục
    nav_entries = []
    if toc:
        for l, t, p in toc:
            nav_entries.append((l, t, f"text/{page_file.get(p, chapters[0]['file'])}#page_{p + 1}"))
    else:
        for c in chapters:
            nav_entries.append((1, c["title"], f"text/{c['file']}#page_{c['p0'] + 1}"))
    return _write_epub(title, author, language, chapters, chap_html, assets, nav_entries, labels,
                       page_file, n_pages, doc), report


def _write_epub(title, author, lang, chapters, chap_html, assets, nav_entries, labels, page_file, n_pages, doc):
    uid = "urn:uuid:" + str(uuid.uuid4())
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    NS = 'xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"'

    def page(body, ttl, extra_head=""):
        return ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
                f'<html {NS} lang="{lang}" xml:lang="{lang}"><head><meta charset="utf-8"/>'
                f'<title>{esc(ttl)}</title><link rel="stylesheet" type="text/css" href="../style.css"/>'
                f'{extra_head}</head><body>{body}</body></html>')

    css = ("body{font-family:serif;line-height:1.45;margin:0 .6em;}p{margin:0 0 .6em 0;text-align:left;}"
           "h1,h2,h3{font-family:sans-serif;line-height:1.25;margin:1.2em 0 .6em;page-break-after:avoid;}"
           "h1{font-size:1.5em}h2{font-size:1.25em}h3{font-size:1.1em}"
           "p.note{font-size:.85em;color:#444;}p.math,p.pbwrap{text-align:center;margin:0}"
           "img{max-width:100%;height:auto}figure{margin:1em 0;text-align:center}"
           "table{border-collapse:collapse;width:100%;font-size:.9em;margin:1em 0}"
           "td,th{border:1px solid #999;padding:.25em .4em;vertical-align:top}th{background:#eee}"
           "sup{font-size:.7em;vertical-align:super;line-height:0}")

    files = {}
    for c in chapters:
        files[f"OEBPS/text/{c['file']}"] = page(chap_html[c["file"]], c["title"]).encode("utf-8")
    files["OEBPS/style.css"] = css.encode("utf-8")

    # nav.xhtml
    def nested(entries):
        out, stack = [], []
        base = min((l for l, _, _ in entries), default=1)
        cur = base
        out.append("<ol>")
        first = True
        for l, t, h in entries:
            l = max(l, base)
            if l > cur:
                out.append("<ol>" * (l - cur))
            elif l < cur:
                out.append("</li>" + "</ol></li>" * (cur - l))
            elif not first:
                out.append("</li>")
            out.append(f'<li><a href="{xml_attr(h)}">{esc(t)}</a>')
            cur, first = l, False
        out.append("</li>" + "</ol></li>" * (cur - base) + "</ol>")
        return "".join(out)

    page_items = "".join(
        f'<li><a href="text/{page_file[i]}#page_{i + 1}">{esc(labels[i])}</a></li>' for i in range(n_pages))
    first_body = f"text/{chapters[0]['file']}"
    nav = ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
           f'<html {NS} lang="{lang}" xml:lang="{lang}"><head><meta charset="utf-8"/><title>{esc(title)}</title>'
           '<link rel="stylesheet" type="text/css" href="style.css"/></head><body>'
           f'<nav epub:type="toc" id="toc"><h1>{esc(title)}</h1>{nested(nav_entries)}</nav>'
           f'<nav epub:type="page-list" id="page-list" hidden="hidden"><ol>{page_items}</ol></nav>'
           f'<nav epub:type="landmarks" hidden="hidden"><ol>'
           f'<li><a epub:type="bodymatter" href="{first_body}">Start</a></li></ol></nav></body></html>')
    files["OEBPS/nav.xhtml"] = nav.encode("utf-8")

    # toc.ncx
    pts = []
    po = {}
    for k, (l, t, h) in enumerate(nav_entries, 1):
        pts.append(f'<navPoint id="np{k}" playOrder="{po.setdefault(h, len(po) + 1)}"><navLabel><text>{esc(t)}</text></navLabel>'
                   f'<content src="{xml_attr(h)}"/></navPoint>')
    # NCX phẳng (mọi mục cùng cấp) vẫn hợp lệ và mọi trình đọc đều hiểu
    ptl = "".join(f'<pageTarget id="pt{i + 1}" type="normal" value="{xml_attr(labels[i])}">'
                  f'<navLabel><text>{esc(labels[i])}</text></navLabel>'
                  f'<content src="text/{page_file[i]}#page_{i + 1}"/></pageTarget>' for i in range(n_pages))
    ncx = ('<?xml version="1.0" encoding="utf-8"?>\n<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
           f'<head><meta name="dtb:uid" content="{uid}"/><meta name="dtb:depth" content="1"/>'
           '<meta name="dtb:totalPageCount" content="%d"/><meta name="dtb:maxPageNumber" content="%d"/></head>'
           % (n_pages, n_pages) +
           f'<docTitle><text>{esc(title)}</text></docTitle><navMap>{"".join(pts)}</navMap>'
           f'<pageList><navLabel><text>Pages</text></navLabel>{ptl}</pageList></ncx>')
    files["OEBPS/toc.ncx"] = ncx.encode("utf-8")

    # ảnh bìa = trang đầu
    cover_png = None
    try:
        zoom = 1600 / max(doc[0].rect.height, 1)   # đủ nét cho màn hình máy đọc sách
        cover_png = doc[0].get_pixmap(matrix=fitz.Matrix(zoom, zoom)).tobytes("png")
        files["OEBPS/images/cover.png"] = cover_png
    except Exception:
        pass
    for name, (data, _) in assets.items():
        files[f"OEBPS/images/{name}"] = data

    man = ['<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
           '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
           '<item id="css" href="style.css" media-type="text/css"/>']
    if cover_png:
        man.append('<item id="cover-image" href="images/cover.png" media-type="image/png" properties="cover-image"/>')
    for k, (name, (_, mime)) in enumerate(assets.items(), 1):
        man.append(f'<item id="im{k}" href="images/{name}" media-type="{mime}"/>')
    spine = []
    for k, c in enumerate(chapters, 1):
        man.append(f'<item id="c{k}" href="text/{c["file"]}" media-type="application/xhtml+xml"/>')
        spine.append(f'<itemref idref="c{k}"/>')
    opf = ('<?xml version="1.0" encoding="utf-8"?>\n'
           '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" '
           f'xml:lang="{lang}"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
           f'<dc:identifier id="bookid">{uid}</dc:identifier><dc:title>{esc(title)}</dc:title>'
           + (f"<dc:creator>{esc(author)}</dc:creator>" if author else "") +
           f'<dc:language>{lang}</dc:language><meta property="dcterms:modified">{now}</meta>'
           + ('<meta name="cover" content="cover-image"/>' if cover_png else "") +
           f'</metadata><manifest>{"".join(man)}</manifest><spine toc="ncx">{"".join(spine)}</spine></package>')
    files["OEBPS/content.opf"] = opf.encode("utf-8")
    files["META-INF/container.xml"] = (
        '<?xml version="1.0" encoding="utf-8"?><container version="1.0" '
        'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile '
        'full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>'
    ).encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        for name, data in files.items():
            z.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)
    return buf.getvalue()


# ---------------------------------------------------------------------------- EPUB -> PDF
VOID = r"img|br|hr|meta|link|input|col|source|area|base|wbr|track|embed|param"
SELF_CLOSE = re.compile(r"<(?!(?:%s)\b)([A-Za-z][\w:-]*)([^<>]*?)\s*/>" % VOID)
MIME_BY_EXT = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
               "svg": "image/svg+xml", "webp": "image/webp"}

PDF_CSS = """
@page { size: %(w)smm %(h)smm; margin: 9mm 8mm 12mm 8mm;
        @bottom-center { content: counter(page); font: 8pt sans-serif; color: #777; } }
@page :first { @bottom-center { content: none; } }
html { font-family: "Noto Serif", "DejaVu Serif", "Liberation Serif", serif; font-size: 10.5pt; line-height: 1.45; }
body { margin: 0; }
p { margin: 0 0 .55em 0; text-align: left; orphans: 2; widows: 2; }
h1, h2, h3, h4 { font-family: "Noto Sans", "DejaVu Sans", sans-serif; line-height: 1.25;
                 break-after: avoid; margin: 1em 0 .5em; }
h1 { font-size: 1.45em; bookmark-level: 1; bookmark-label: content(); }
h2 { font-size: 1.2em; bookmark-level: 2; bookmark-label: content(); }
h3 { font-size: 1.05em; bookmark-level: 3; bookmark-label: content(); }
section.doc { break-before: page; }
section.doc:first-of-type { break-before: auto; }
img { max-width: 100%%; height: auto; }
figure, table, blockquote { break-inside: avoid; }
figure { margin: .8em 0; text-align: center; }
table { border-collapse: collapse; width: 100%%; font-size: .88em; margin: .8em 0; }
td, th { border: 1px solid #999; padding: .2em .35em; vertical-align: top; }
th { background: #eee; }
p.note { font-size: .85em; color: #444; }
.pb { %(pb)s }
.pb::before { content: "\\27E8" attr(title) "\\27E9"; font: 6.5pt sans-serif; color: #9a9a9a; }
.pbp { margin: 0; line-height: 0; }
#toc { break-after: page; }
#toc h1 { bookmark-level: 1; }
#toc ul { list-style: none; padding-left: 0; margin: 0; }
#toc ul ul { padding-left: 1.2em; }
#toc li { margin: .15em 0; }
#toc a { color: inherit; text-decoration: none; }
#toc a::after { content: leader(".") target-counter(attr(href), page); }
#titlepage { text-align: center; padding-top: 28%%; break-after: page; }
#titlepage h1 { font-size: 1.9em; bookmark-level: none; }
#titlepage .author { margin-top: 1.5em; font-size: 1.1em; }
"""


def _clean_css(css: str) -> str:
    css = re.sub(r"@page\s*[^{]*\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", "", css)
    css = re.sub(r"@font-face\s*\{[^}]*\}", "", css)
    css = re.sub(r"(?<![\w-])(font-family|font-size|line-height|margin-left|margin-right|width|height|"
                 r"max-width|min-width|text-indent)\s*:[^;}]*;?", "", css, flags=re.I)
    return css


def epub_to_pdf(epub_bytes: bytes, show_pages: bool = True, page_mm=(110, 176), log=print) -> bytes:
    """Dựng PDF từ EPUB: khổ nhỏ hợp điện thoại/tablet, mục lục có số trang, bookmark, số trang in tuỳ chọn."""
    from weasyprint import HTML, CSS

    z = zipfile.ZipFile(io.BytesIO(epub_bytes))
    names = set(z.namelist())
    cont = BeautifulSoup(z.read("META-INF/container.xml"), "xml")
    opf_path = cont.find("rootfile")["full-path"]
    opf_dir = posixpath.dirname(opf_path)
    opf = BeautifulSoup(z.read(opf_path), "xml")

    def res(base_dir, href):
        return posixpath.normpath(posixpath.join(base_dir, unquote(href.split("#")[0])))

    manifest = {}
    for it in opf.find_all("item"):
        manifest[it["id"]] = dict(path=res(opf_dir, it["href"]), type=it.get("media-type", ""),
                                  props=it.get("properties", ""))
    spine = []
    for r in opf.find_all("itemref"):
        m = manifest.get(r["idref"])
        if m and "html" in m["type"] and m["path"] in names:
            spine.append(m["path"])
    title = (opf.find("title").get_text(strip=True) if opf.find("title") else "") or "Book"
    creator = opf.find("creator").get_text(strip=True) if opf.find("creator") else ""

    # TOC từ nav.xhtml (hoặc NCX)
    toc_items, nav_path = [], None
    for m in manifest.values():
        if "nav" in m["props"].split() and m["path"] in names:
            nav_path = m["path"]
    if nav_path:
        ns = BeautifulSoup(z.read(nav_path), "xml")
        nv = next((n for n in ns.find_all("nav") if "toc" in (n.get("epub:type") or "")), None)
        if nv:
            def walk(ol, depth):
                for li in ol.find_all("li", recursive=False):
                    a = li.find("a", recursive=False) or li.find("a")
                    if a and a.get("href"):
                        toc_items.append((depth, a.get_text(" ", strip=True), res(posixpath.dirname(nav_path), a["href"]),
                                          a["href"].split("#")[1] if "#" in a["href"] else ""))
                    sub = li.find("ol", recursive=False)
                    if sub:
                        walk(sub, depth + 1)
            top = nv.find("ol")
            if top:
                walk(top, 1)
    if not toc_items:
        for m in manifest.values():
            if m["type"] == "application/x-dtbncx+xml" and m["path"] in names:
                nc = BeautifulSoup(z.read(m["path"]), "xml")
                nm = nc.find("navMap")
                for np_ in (nm.find_all("navPoint") if nm else []):
                    t = np_.find("text")
                    c = np_.find("content")
                    if t and c:
                        depth = len(np_.find_parents("navPoint")) + 1
                        toc_items.append((depth, t.get_text(strip=True), res(posixpath.dirname(m["path"]), c["src"]),
                                          c["src"].split("#")[1] if "#" in c["src"] else ""))
    skip = {nav_path} if nav_path else set()
    docs = [p for p in spine if p not in skip]
    index = {p: i for i, p in enumerate(docs)}

    css_parts = []
    for m in manifest.values():
        if m["type"] == "text/css" and m["path"] in names:
            css_parts.append(_clean_css(z.read(m["path"]).decode("utf-8", "ignore")))

    def data_uri(path):
        if path not in names:
            return None
        ext = path.rsplit(".", 1)[-1].lower()
        mime = MIME_BY_EXT.get(ext)
        if not mime:
            return None
        return f"data:{mime};base64," + base64.b64encode(z.read(path)).decode("ascii")

    sections = []
    for p in docs:
        soup = BeautifulSoup(z.read(p), "xml")
        body = soup.find("body")
        if body is None:
            continue
        i = index[p]
        d = posixpath.dirname(p)
        for t in body.find_all(True):
            if t.has_attr("id"):
                t["id"] = f"d{i}-{t['id']}"
            et = (t.get("epub:type") or "") + " " + (t.get("role") or "")
            if "pagebreak" in et:
                label = (t.get("title") or t.get("aria-label") or t.get_text(strip=True) or "").strip()
                if label:
                    t.clear()
                    t["title"] = label
                    t["class"] = "pb"
            if t.name == "img" and t.get("src"):
                u = data_uri(res(d, t["src"]))
                if u:
                    t["src"] = u
            elif t.name == "image":
                for k in ("xlink:href", "href"):
                    if t.get(k):
                        u = data_uri(res(d, t[k]))
                        if u:
                            t[k] = u
            if t.name == "a" and t.get("href") and not re.match(r"^(https?:|mailto:|data:)", t["href"]):
                f, _, frag = t["href"].partition("#")
                target = res(d, f) if f else p
                if target in index:
                    t["href"] = f"#d{index[target]}-{frag}" if frag else f"#d{index[target]}"
        for t in list(body.find_all("nav")):
            if "toc" in (t.get("epub:type") or "") or "page-list" in (t.get("epub:type") or "") \
                    or "landmarks" in (t.get("epub:type") or ""):
                t.decompose()
        inner = "".join(str(c) for c in body.contents)
        inner = SELF_CLOSE.sub(r"<\1\2></\1>", inner)
        sections.append(f'<section class="doc" id="d{i}">{inner}</section>')

    toc_html = ""
    if toc_items:
        li = []
        for depth, t, path, frag in toc_items:
            if path not in index or depth > 2:
                continue
            href = f"#d{index[path]}-{frag}" if frag else f"#d{index[path]}"
            li.append(f'<li class="l{depth}"><a href="{xml_attr(href)}">{esc(t)}</a></li>')
        if li:
            toc_html = f'<nav id="toc"><h1>{esc("Mục lục" if (opf.find("language") and opf.find("language").get_text(strip=True).startswith("vi")) else "Contents")}</h1><ul>{"".join(li)}</ul></nav>'
    titlepage = (f'<div id="titlepage"><h1>{esc(title)}</h1>'
                 + (f'<div class="author">{esc(creator)}</div>' if creator else "") + "</div>")
    lang = (opf.find("language").get_text(strip=True) if opf.find("language") else "en") or "en"
    html = (f'<!DOCTYPE html><html lang="{xml_attr(lang)}"><head><meta charset="utf-8"/>'
            f"<title>{esc(title)}</title></head><body>{titlepage}{toc_html}{''.join(sections)}</body></html>")
    pb_css = "" if show_pages else "display:none;"
    style = PDF_CSS % dict(w=page_mm[0], h=page_mm[1], pb=pb_css)
    bm = []
    for depth, t, path, frag in toc_items:      # bookmark của PDF lấy từ mục lục EPUB
        if path not in index or depth > 3:
            continue
        sel = f'[id="d{index[path]}-{frag}"]' if frag else f'[id="d{index[path]}"]'
        label = t.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
        bm.append(f'{sel}{{bookmark-level:{depth};bookmark-label:"{label}";}}')
    if bm:
        style += "\nh1,h2,h3{bookmark-level:none;}\n#toc h1{bookmark-level:1;}\n" + "\n".join(bm)
    # CSS của sách đã làm sạch đứng trước, CSS của mình đứng sau để quyết định bố cục
    return HTML(string=html).write_pdf(stylesheets=[CSS(string="\n".join(css_parts)), CSS(string=style)])
