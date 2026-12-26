"""Làm Ebook: PDF (có lớp chữ) hoặc EPUB -> EPUB đã dọn lỗi. Không dùng AI, không cần API key.

PDF được dựng bằng docs_io.pdf_to_epub; sau đó cả hai loại đi chung một bước:
chuẩn hoá chữ, bỏ font nhúng, sửa bố cục, bìa co theo màn hình, bổ sung mục lục/số trang, tự kiểm tra.
"""
import html.entities
import io
import posixpath
import re
import unicodedata
import zipfile
from urllib.parse import quote, unquote

from bs4 import BeautifulSoup, NavigableString
from lxml import etree

import docs_io

fitz = docs_io.fitz
FIX_CSS = """img,svg{max-width:100%;height:auto;}
table{max-width:100%;border-collapse:collapse;}
pre{white-space:pre-wrap;}
body{overflow-wrap:break-word;}
h1,h2,h3{page-break-after:avoid;break-after:avoid;}
h1{page-break-before:always;break-before:page;}
"""
XHTML_NS = 'xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"'
FONT_EXT = (".ttf", ".otf", ".woff", ".woff2")
FONT_OBFUSCATION = ("http://www.idpf.org/2008/embedding", "http://ns.adobe.com/pdf/enc#RC")
_XML_ENT = {"amp", "lt", "gt", "quot", "apos"}


def clean_text(s: str) -> str:
    """Sửa lỗi chữ kiểu máy móc: chữ dính (ﬁ), gạch nối ẩn, ký tự điều khiển, dấu tiếng Việt tổ hợp rời."""
    for a, b in docs_io.LIGATURES.items():
        s = s.replace(a, b)
    return unicodedata.normalize("NFC", docs_io.CTRL.sub("", s))


def _entities(text: str) -> str:
    # trình đọc XML không hiểu &nbsp; &mdash;... và sẽ âm thầm làm mất chữ
    def sub(m):
        name = m.group(1)
        if name in _XML_ENT or name + ";" not in html.entities.html5:
            return m.group(0)
        return html.entities.html5[name + ";"]
    return re.sub(r"&([A-Za-z][A-Za-z0-9]*);", sub, text)


def _soup(data: bytes):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", "replace")
    text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text)
    return BeautifulSoup('<?xml version="1.0" encoding="utf-8"?>\n' + _entities(text).lstrip(), "xml")


def _rel(path: str, from_file: str) -> str:
    return quote(posixpath.relpath(path, posixpath.dirname(from_file) or "."), safe="/#")


def _resolve(from_file: str, href: str):
    path, _, frag = href.partition("#")
    if not path:
        return from_file, frag
    return posixpath.normpath(posixpath.join(posixpath.dirname(from_file), unquote(path))), frag


class _Book:
    def __init__(self, data: bytes):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.files = {n: z.read(n) for n in z.namelist() if not n.endswith("/")}
        self._check_drm()
        cont = BeautifulSoup(self.files["META-INF/container.xml"], "xml")
        self.opf_path = cont.find("rootfile")["full-path"]
        self.opf = _soup(self.files[self.opf_path])
        self.man = self.opf.find("manifest")
        self.spine = self.opf.find("spine")
        self.version = self.opf.find("package").get("version", "2.0")

    def _check_drm(self):
        enc = self.files.get("META-INF/encryption.xml")
        if not enc:
            return
        for m in BeautifulSoup(enc, "xml").find_all("EncryptionMethod"):
            if m.get("Algorithm") not in FONT_OBFUSCATION:
                raise ValueError("EPUB này bị khoá DRM nên không xử lý được.")

    def path(self, item) -> str:
        return posixpath.normpath(posixpath.join(posixpath.dirname(self.opf_path), unquote(item["href"])))

    def items(self):
        return self.man.find_all("item")

    def by_id(self, i):
        return next((x for x in self.items() if x.get("id") == i), None)

    def spine_paths(self):
        out = []
        for ref in self.spine.find_all("itemref"):
            it = self.by_id(ref.get("idref"))
            if it is not None and self.path(it) in self.files:
                out.append(self.path(it))
        return out

    def add(self, name: str, data: bytes, mime: str, item_id: str, props: str = ""):
        """Thêm file cạnh OPF, tự tránh trùng tên và trùng id. Trả về (đường dẫn, item)."""
        base = posixpath.dirname(self.opf_path)
        stem, ext = posixpath.splitext(name)
        path, k = posixpath.join(base, name), 1
        while path in self.files:
            k += 1
            path = posixpath.join(base, f"{stem}{k}{ext}")
        iid, k = item_id, 1
        while self.by_id(iid) is not None:
            k += 1
            iid = f"{item_id}{k}"
        item = self.opf.new_tag("item")
        item["id"], item["href"], item["media-type"] = iid, _rel(path, self.opf_path), mime
        if props and self.version.startswith("3"):
            item["properties"] = props
        self.man.append(item)
        self.files[path] = data
        return path, item

    def remove(self, item):
        self.files.pop(self.path(item), None)
        for ref in self.spine.find_all("itemref"):
            if ref.get("idref") == item.get("id"):
                ref.decompose()
        item.decompose()

    def save(self) -> bytes:
        self.files[self.opf_path] = str(self.opf).encode("utf-8")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr(zipfile.ZipInfo("mimetype"), b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
            for name, data in self.files.items():
                if name != "mimetype":
                    z.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)
        return buf.getvalue()


# ---------------------------------------------------------------------------- font, chữ, bố cục
def _strip_css_fonts(css: str) -> str:
    css = re.sub(r"@font-face\s*\{[^}]*\}", "", css)
    return re.sub(r"(?<![\w-])font-family\s*:\s*[^;}\"]*(\"[^\"]*\"[^;}\"]*)*;?", "", css)


def _fix_content(book: _Book, report: dict):
    for it in list(book.items()):
        p = book.path(it)
        if p.lower().endswith(FONT_EXT) or "font" in it.get("media-type", ""):
            book.remove(it)
            report["fonts_removed"] += 1
        elif it.get("media-type") == "text/css" and p in book.files:
            book.files[p] = _strip_css_fonts(book.files[p].decode("utf-8", "replace")).encode("utf-8")
    book.files.pop("META-INF/encryption.xml", None)   # chỉ còn mã hoá font, font đã bỏ
    css_path, _ = book.add("ebook-fix.css", FIX_CSS.encode("utf-8"), "text/css", "ebook-fix-css")

    bad = 0
    for it in book.items():
        p = book.path(it)
        if "html" not in it.get("media-type", "") or p not in book.files:
            continue
        soup = _soup(book.files[p])
        for s in soup.find_all(string=True):
            if type(s) is not NavigableString:    # chừa doctype, comment, khai báo XML
                continue
            new = clean_text(str(s))
            bad += sum(1 for c in new if c == "\ufffd" or "\ue000" <= c <= "\uf8ff")
            if new != str(s):
                report["text_fixed"] += 1
                s.replace_with(new)
        for st in soup.find_all("style"):
            if st.string:
                st.string.replace_with(_strip_css_fonts(str(st.string)))
        for el in soup.find_all(style=True):
            el["style"] = _strip_css_fonts(el["style"])
        head = soup.find("head")
        if head is not None:
            link = soup.new_tag("link")
            link["rel"], link["type"], link["href"] = "stylesheet", "text/css", _rel(css_path, p)
            head.append(link)
        book.files[p] = str(soup).encode("utf-8")
    if bad:
        report["warnings"].append(
            f"Có {bad} ký tự hỏng (font trong file gốc không khai báo đúng mã chữ). Không tự khôi phục được.")


# ---------------------------------------------------------------------------- bìa
def _image_info(data: bytes):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        ext, mime = "png", "image/png"
    elif data[:3] == b"\xff\xd8\xff":
        ext, mime = "jpg", "image/jpeg"
    else:
        raise ValueError("Ảnh bìa phải là PNG hoặc JPG.")
    pix = fitz.Pixmap(data)
    return ext, mime, pix.width, pix.height


def _existing_cover(book: _Book):
    for it in book.items():
        if "cover-image" in it.get("properties", "").split():
            return it
    meta = book.opf.find("meta", attrs={"name": "cover"})
    it = book.by_id(meta.get("content")) if meta else None
    if it is not None and it.get("media-type", "").startswith("image/"):
        return it
    return None


def _set_cover(book: _Book, cover: bytes, report: dict):
    old = _existing_cover(book)
    if cover:
        ext, mime, w, h = _image_info(cover)
        if old is not None:
            old["properties"] = " ".join(x for x in old.get("properties", "").split() if x != "cover-image")
            if not old["properties"]:
                del old["properties"]
        img_path, item = book.add(f"cover-new.{ext}", cover, mime, "cover-img", "cover-image")
        report["cover"] = "ảnh bạn tải lên"
    elif old is not None and book.path(old) in book.files:
        item, img_path = old, book.path(old)
        try:
            pix = fitz.Pixmap(book.files[img_path])
            w, h = pix.width, pix.height
        except Exception:
            report["warnings"].append("Không đọc được ảnh bìa có sẵn, giữ nguyên bìa cũ.")
            return
        if book.version.startswith("3"):
            item["properties"] = "cover-image"
        report["cover"] = "bìa có sẵn"
    else:
        report["warnings"].append("File không có ảnh bìa. Hãy tải ảnh bìa lên nếu muốn có.")
        return

    metadata = book.opf.find("metadata")
    for m in metadata.find_all("meta", attrs={"name": "cover"}):
        m.decompose()
    meta = book.opf.new_tag("meta")
    meta["name"], meta["content"] = "cover", item["id"]
    metadata.append(meta)

    # trang đầu chỉ có một ảnh, không có chữ = trang bìa cũ: bỏ để không hiện hai bìa
    spine = book.spine_paths()
    if spine:
        body = _soup(book.files[spine[0]]).find("body")
        if body is not None and len(body.find_all(["img", "image"])) == 1 and not body.get_text(strip=True):
            first = next(i for i in book.items() if book.path(i) == spine[0])
            book.remove(first)

    base = posixpath.join(posixpath.dirname(book.opf_path), "cover-page.xhtml")
    doctype = "<!DOCTYPE html>\n" if book.version.startswith("3") else ""   # EPUB2 không nhận doctype HTML5
    page = ('<?xml version="1.0" encoding="utf-8"?>\n' + doctype +
            f'<html {XHTML_NS}><head><title>Cover</title>'
            '<style type="text/css">@page{margin:0;padding:0}html,body{margin:0;padding:0;height:100%;text-align:center}</style>'
            '</head><body><svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
            f'version="1.1" width="100%" height="100%" viewBox="0 0 {w} {h}" preserveAspectRatio="xMidYMid meet">'
            f'<image width="{w}" height="{h}" xlink:href="{_rel(img_path, base)}"/></svg></body></html>')
    page_path, page_item = book.add("cover-page.xhtml", page.encode("utf-8"), "application/xhtml+xml",
                                    "cover-page", "svg")
    ref = book.opf.new_tag("itemref")
    ref["idref"] = page_item["id"]
    book.spine.insert(0, ref)
    # link cũ trỏ tới trang bìa đã bỏ -> trỏ sang trang bìa mới
    gone = {s for s in spine if s not in book.files}
    for name, data in list(book.files.items()):
        if gone and name.lower().endswith((".xhtml", ".html", ".htm", ".ncx", ".opf")):
            text = data.decode("utf-8", "replace")
            new = text
            for g in gone:
                new = re.sub(r'((?:href|src)=")' + re.escape(_rel(g, name)) + r'(#[^"]*)?"',
                             lambda m: m.group(1) + _rel(page_path, name) + '"', new)
            if new != text:
                book.files[name] = new.encode("utf-8")
    guide = book.opf.find("guide")
    if guide is not None:
        for r in guide.find_all("reference"):
            if _resolve(book.opf_path, r.get("href", ""))[0] in gone:
                r["href"] = _rel(page_path, book.opf_path)


# ---------------------------------------------------------------------------- mục lục và số trang
def _toc_links(book: _Book):
    """Số mục trong mục lục hiện có (nav hoặc NCX)."""
    n = 0
    for it in book.items():
        p = book.path(it)
        if p not in book.files:
            continue
        if "nav" in it.get("properties", "").split():
            nav = _soup(book.files[p]).find("nav", attrs={"epub:type": "toc"})
            n = max(n, len(nav.find_all("a")) if nav else 0)
        elif it.get("media-type") == "application/x-dtbncx+xml":
            n = max(n, len(_soup(book.files[p]).find_all("navPoint")))
    return n


def _headings(book: _Book):
    """[(tiêu đề, file, id)] từ h1/h2; không có thì từ đoạn ngắn kiểu 'Chương 1'."""
    found, fallback, soups = [], [], {}
    for p in book.spine_paths():
        soup = soups[p] = _soup(book.files[p])
        for el in soup.find_all(["h1", "h2"]):
            found.append((el, p))
        for el in soup.find_all(["p", "div"]):
            if not el.find(["p", "div"]) and docs_io.CHAPTER.match(el.get_text(" ", strip=True)):
                fallback.append((el, p))
    out, changed = [], set()
    for k, (el, p) in enumerate(found or fallback, 1):
        title = " ".join(el.get_text(" ", strip=True).split())
        if not title:
            continue
        if not el.get("id"):
            el["id"] = f"toc-h{k}"
            changed.add(p)
        out.append((title[:120], p, el["id"]))
    for p in changed:
        book.files[p] = str(soups[p]).encode("utf-8")
    return out


def _nav_item(book: _Book):
    return next((i for i in book.items() if "nav" in i.get("properties", "").split()
                 and book.path(i) in book.files), None)


def _make_toc(book: _Book, report: dict):
    n = _toc_links(book)
    if n >= 2:
        report["toc"] = n
        return
    heads = _headings(book)
    if len(heads) < 2:
        report["toc"] = n
        report["warnings"].append("Không nhận diện được chương nào nên mục lục không được tạo thêm.")
        return
    report["toc"] = len(heads)
    if book.version.startswith("3"):
        item = _nav_item(book)
        if item is None:
            path, item = book.add("ebook-nav.xhtml", b"", "application/xhtml+xml", "ebook-nav", "nav")
            soup = _soup(f'<html {XHTML_NS}><head><title>TOC</title></head><body/></html>'.encode())
        else:
            path = book.path(item)
            soup = _soup(book.files[path])
        for old in soup.find_all("nav", attrs={"epub:type": "toc"}):
            old.decompose()
        lis = "".join(f'<li><a href="{_rel(p, path)}#{i}">{docs_io.esc(t)}</a></li>' for t, p, i in heads)
        frag = _soup(f'<nav {XHTML_NS} epub:type="toc"><ol>{lis}</ol></nav>'.encode())
        soup.find("body").append(frag.find("nav"))
        book.files[path] = str(soup).encode("utf-8")

    ncx_item = next((i for i in book.items() if i.get("media-type") == "application/x-dtbncx+xml"), None)
    if ncx_item is None:
        path, ncx_item = book.add("ebook-toc.ncx", b"", "application/x-dtbncx+xml", "ebook-ncx")
    else:
        path = book.path(ncx_item)
    book.spine["toc"] = ncx_item["id"]
    uid = book.opf.find("identifier", id=book.opf.find("package").get("unique-identifier"))
    title = book.opf.find("title")
    pts = "".join(f'<navPoint id="np{k}" playOrder="{k}"><navLabel><text>{docs_io.esc(t)}</text></navLabel>'
                  f'<content src="{_rel(p, path)}#{i}"/></navPoint>' for k, (t, p, i) in enumerate(heads, 1))
    book.files[path] = (
        '<?xml version="1.0" encoding="utf-8"?><ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
        f'<head><meta name="dtb:uid" content="{docs_io.xml_attr(uid.get_text() if uid else "")}"/></head>'
        f'<docTitle><text>{docs_io.esc(title.get_text() if title else "")}</text></docTitle>'
        f'<navMap>{pts}</navMap></ncx>').encode("utf-8")


def _make_page_list(book: _Book, report: dict):
    """Có mốc trang in mà thiếu page-list thì dựng page-list. Không bao giờ bịa số trang."""
    nav = _nav_item(book)
    nav_soup = _soup(book.files[book.path(nav)]) if nav is not None else None
    old = nav_soup.find("nav", attrs={"epub:type": "page-list"}) if nav_soup else None
    if old is not None:
        report["pages_shown"] = len(old.find_all("a"))
        return
    for it in book.items():
        p = book.path(it)
        if it.get("media-type") == "application/x-dtbncx+xml" and p in book.files:
            n = len(_soup(book.files[p]).find_all("pageTarget"))
            if n:
                report["pages_shown"] = n
                return
    if nav is None:
        return
    nav_path, marks = book.path(nav), []
    for p in book.spine_paths():
        for t in _soup(book.files[p]).find_all(True):
            if "pagebreak" in (t.get("epub:type") or "") or t.get("role") == "doc-pagebreak":
                label = t.get("title") or t.get("aria-label") or t.get_text(strip=True)
                if label and t.get("id"):
                    marks.append(f'<li><a href="{_rel(p, nav_path)}#{t["id"]}">{docs_io.esc(label)}</a></li>')
    if marks:
        frag = _soup(f'<nav {XHTML_NS} epub:type="page-list" hidden="hidden"><ol>{"".join(marks)}</ol></nav>'.encode())
        nav_soup.find("body").append(frag.find("nav"))
        book.files[nav_path] = str(nav_soup).encode("utf-8")
        report["pages_shown"] = len(marks)


# ---------------------------------------------------------------------------- tự kiểm tra
def check(data: bytes) -> list:
    """Kiểm tra cơ bản (không thay cho EPUBCheck hay mở thử trên máy đọc). Trả về danh sách lỗi."""
    errors = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        if names[0] != "mimetype":
            errors.append("Thiếu mimetype ở đầu file.")
        docs, ids = {}, {}
        for n in names:
            if n.lower().endswith((".xhtml", ".html", ".htm", ".opf", ".ncx", ".xml", ".svg")):
                try:
                    root = etree.fromstring(z.read(n), etree.XMLParser(resolve_entities=False))
                except etree.XMLSyntaxError as e:
                    errors.append(f"XML hỏng: {n}: {e}")
                    continue
                docs[n] = root
                ids[n] = {el.get("id") for el in root.iter() if el.get("id")}
        for n, root in docs.items():
            if n.startswith("META-INF/"):
                continue
            for el in root.iter(tag=etree.Element):
                for attr in ("href", "src", "{http://www.w3.org/1999/xlink}href"):
                    v = el.get(attr)
                    if not v or re.match(r"[a-z][a-z0-9+.-]*:", v, re.I):
                        continue
                    target, frag = _resolve(n, v)
                    if target not in names:
                        errors.append(f"Link hỏng trong {n}: {v}")
                    elif frag and target in ids and frag not in ids[target]:
                        errors.append(f"Không thấy mục #{frag} (từ {n})")
    return errors


def make_ebook(data: bytes, filename: str, cover: bytes = None, title: str = None):
    """Trả về (epub_bytes, report). Ném ValueError nếu file không xử lý được."""
    report = dict(source="EPUB", warnings=[], fonts_removed=0, text_fixed=0, cover="", toc=0, pages_shown=0)
    if data[:5] == b"%PDF-":
        sample = ""
        with fitz.open(stream=data, filetype="pdf") as d:
            if not d.needs_pass:
                sample = "".join(d[i].get_text() for i in range(min(len(d), 20)))
        lang = "vi" if len(re.findall(r"[ăâđêôơư]", unicodedata.normalize("NFC", sample).lower())) > 20 else "en"
        stem = posixpath.splitext(filename)[0].replace("_", " ")
        data, rep = docs_io.pdf_to_epub(data, title=title, language=lang, fallback_title=stem)
        report["source"] = f"PDF ({rep['pages']} trang, {rep['chapters']} chương)"
        report["warnings"] += rep["warnings"]
        real_pages = not rep["warnings"]
    else:
        real_pages = True
    try:
        book = _Book(data)
    except (zipfile.BadZipFile, KeyError, TypeError) as e:
        raise ValueError(f"File EPUB hỏng hoặc sai định dạng ({type(e).__name__}).") from e
    if title:
        el = book.opf.find("title")
        if el is not None:
            el.string = title
    _fix_content(book, report)
    _set_cover(book, cover, report)
    _make_toc(book, report)
    _make_page_list(book, report)
    if not report["pages_shown"]:
        report["warnings"].append("File không có mốc trang in nên không hiển thị được số trang thật.")
    elif not real_pages:
        report["pages_are_pdf_order"] = True
    out = book.save()
    report["errors"] = check(out)
    return out, report
