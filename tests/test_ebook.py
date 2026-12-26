"""python tests/test_ebook.py  — tạo PDF và EPUB mẫu (có lỗi sẵn) rồi làm ebook."""
import io, sys, zipfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ebook
fitz = ebook.fitz

def png(w=600, h=900):
    p = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, w, h), False); p.clear_with(120)
    return p.tobytes("png")

def make_pdf(cover_only_page=False):
    d = fitz.open()
    if cover_only_page:
        d.new_page().insert_image(fitz.Rect(0, 0, 595, 842), stream=png())
    body = "Đây là một đoạn văn tiếng Việt đủ dài để nhận diện được lớp chữ của tài liệu."
    for c in (1, 2, 3):
        pg = d.new_page()
        css = "* {font-family: sans-serif; font-size: 12px}"
        pg.insert_htmlbox(fitz.Rect(72, 100, 520, 140), f"<p><b>Chương {c}</b></p>", css=css)
        pg.insert_htmlbox(fitz.Rect(72, 160, 520, 500), "".join(f"<p>{body}</p>" for _ in range(6)), css=css)
    return d.tobytes()

def make_epub():
    files = {
        "META-INF/container.xml": '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OPS/b.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        "OPS/b.opf": '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="u"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="u">x</dc:identifier><dc:title>T</dc:title><dc:language>vi</dc:language><meta property="dcterms:modified">2026-01-01T00:00:00Z</meta></metadata><manifest><item id="n" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/><item id="a" href="a.xhtml" media-type="application/xhtml+xml"/><item id="s" href="s.css" media-type="text/css"/><item id="f" href="f.ttf" media-type="font/ttf"/></manifest><spine><itemref idref="a"/></spine></package>',
        "OPS/nav.xhtml": '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><head><title>n</title></head><body><nav epub:type="toc"><ol><li><a href="a.xhtml">A</a></li></ol></nav></body></html>',
        "OPS/a.xhtml": '<?xml version="1.0"?><!DOCTYPE html><html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><head><title>a</title></head><body><h1>Chương 1</h1><p style="font-family: \'X Y\'; color:red">ﬁn&nbsp;Tie\u0302\u0301ng</p><h1>Chương 2</h1><p><span epub:type="pagebreak" id="p5" title="5"></span>b</p></body></html>',
        "OPS/s.css": '@font-face{font-family:X;src:url(f.ttf)}p{font-family:X;margin:0}',
        "OPS/f.ttf": "fake",
    }
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        for n, t in files.items():
            z.writestr(n, t)
    return b.getvalue()

if __name__ == "__main__":
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    cases = {"pdf": (make_pdf(), "a.pdf", None), "pdfcover": (make_pdf(True), "b.pdf", None),
             "epub": (make_epub(), "c.epub", png())}
    for name, (data, fn, cov) in cases.items():
        out, r = ebook.make_ebook(data, fn, cov)
        print(name, r)
        assert not r["errors"], r["errors"]
        assert r["cover"] and r["toc"] >= 2 and r["pages_shown"], r
        if out_dir:
            (out_dir / f"{name}.epub").write_bytes(out)
        if name == "epub":
            z = zipfile.ZipFile(io.BytesIO(out))
            a = z.read("OPS/a.xhtml").decode()
            assert "fin\xa0Tiếng" in a and "font-family" not in a and "color:red" in a
            assert "OPS/f.ttf" not in z.namelist() and "font" not in z.read("OPS/s.css").decode()
    print("OK")
