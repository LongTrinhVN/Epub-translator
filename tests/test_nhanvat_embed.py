import sys, io, json, zipfile, tempfile, types
sys.path.insert(0, __import__("os").path.join(__import__("os").path.dirname(__import__("os").path.abspath(__file__)), ".."))
# core import cần google-genai chỉ khi gọi Gemini; giả lập để test không cần mạng
import core

res = []
def check(n, c, x=""):
    res.append(bool(c)); print(("PASS " if c else "FAIL ") + n + ((" :: " + str(x)) if x and not c else ""))

# --- parse_nhanvat
t = ("P | Jack Kilby | kỹ sư TI, phát minh mạch tích hợp\n"
     "- **A | TSMC | Taiwan Semiconductor Manufacturing Company - hãng sản xuất chip**\n"
     "A | EUV | Extreme Ultraviolet - công nghệ in chip\nlinh tinh khong hop le\nA | X |\n-")
r = core.parse_nhanvat(t)
check("parse: 1 người + 2 viết tắt, bỏ dòng hỏng", len(r) == 3 and r[0] == ["Jack Kilby", "kỹ sư TI, phát minh mạch tích hợp"] and r[1][2] == "a" and r[1][0] == "TSMC", r)
check("parse: '-' và rỗng", core.parse_nhanvat("-") == [] and core.parse_nhanvat("") == [] and core.parse_nhanvat(None) == [])

# --- EPUB mẫu (OPF ở thư mục con OEBPS)
def make_epub(n_ch=6, opf_dir="OEBPS"):
    buf = io.BytesIO()
    z = zipfile.ZipFile(buf, "w")
    z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
    z.writestr("META-INF/container.xml", f'<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="{opf_dir}/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
    items = "".join(f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>' for i in range(n_ch))
    spine = "".join(f'<itemref idref="c{i}"/>' for i in range(n_ch))
    z.writestr(f"{opf_dir}/content.opf", f'<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:language>en</dc:language></metadata><manifest>{items}</manifest><spine>{spine}</spine></package>')
    for i in range(n_ch):
        paras = "".join(f"<p>Chapter {i} paragraph {j}. " + "Word " * 150 + "</p>" for j in range(40))
        z.writestr(f"{opf_dir}/c{i}.xhtml", f'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body>{paras}</body></html>')
    z.close()
    return buf.getvalue()

data = make_epub()
ep = core.Epub(data)
sl = ep.nv_slices(30000)
check("nv_slices: nhiều phần, pct tăng dần từ 0", len(sl) > 3 and sl[0][0] == 0 and all(a[0] < b[0] for a, b in zip(sl, sl[1:])) and sl[-1][0] < 1, [round(p, 3) for p, _ in sl])
check("nv_slices: mỗi phần <= giới hạn (+1 đoạn)", all(len(t) <= 30000 + 1200 for _, t in sl))
check("nv_slices: phủ hết văn bản", sum(len(t) for _, t in sl) >= sum(len(p) for p in ep.plain_paragraphs()))

# --- Pipeline.nhanvat_scan với Gemini giả
class FakeG:
    def __init__(self): self.calls = []; self.fail_at = None
    def text(self, system, prompt, temperature=0.2, retries=7):
        self.calls.append(prompt)
        if self.fail_at == len(self.calls): raise core.QuotaExhausted("hết")
        k = len(self.calls)
        return f"P | Nhân vật{k} | vai trò {k}\nA | AB{k} | Abbrev {k} - mô tả {k}"
wd = tempfile.mkdtemp()
pipe = core.Pipeline.__new__(core.Pipeline)
pipe.ep = ep; pipe.dir = core.Path(wd); pipe.nv_path = pipe.dir / "nhanvat_data.json"
pipe.log = lambda *_: None; pipe.progress = lambda *a: None
pipe.cache = {}; pipe.mode = "vi"; pipe.do_nhanvat = True
pipe._load = core.Pipeline._load; pipe._save = lambda p, o: core.Pipeline._save(pipe, p, o)
pipe.g = FakeG(); pipe.g.fail_at = 3
try:
    core.Pipeline.nhanvat_scan(pipe); ok = False
except core.QuotaExhausted:
    ok = True
saved = json.loads(pipe.nv_path.read_text(encoding="utf-8"))
check("hết hạn mức giữa chừng: đã lưu phần xong (2)", ok and len(saved["chunks"]) == 2, saved)
pipe.g = FakeG()
core.Pipeline.nhanvat_scan(pipe)
saved = json.loads(pipe.nv_path.read_text(encoding="utf-8"))
check("tiếp tục: chỉ gọi các phần còn lại", len(pipe.g.calls) == len(sl) - 2 and len(saved["chunks"]) == len(sl), (len(pipe.g.calls), len(sl)))
check("dữ liệu: pct khớp, viết tắt có cờ 'a'", saved["chunks"][0]["pct"] == 0 and saved["chunks"][0]["n"][1][2] == "a" and saved["total"] == len(sl))

# --- nhúng vào EPUB
nv = core.Pipeline.nhanvat_data(pipe)
out = core.Pipeline.build(pipe)
z = zipfile.ZipFile(io.BytesIO(out))
check("EPUB: có nhanvat.json ở gốc, đọc lại đúng", "nhanvat.json" in z.namelist() and json.loads(z.read("nhanvat.json"))["chunks"][1]["n"][0][0] == "Nhân vật2")
opf = z.read("OEBPS/content.opf").decode()
check("OPF: khai báo trong manifest với đường dẫn tương đối ../nhanvat.json", 'id="nhanvat-data" href="../nhanvat.json" media-type="application/json"' in opf, opf[-250:])
check("mimetype vẫn là file đầu tiên, không nén", z.namelist()[0] == "mimetype" and z.infolist()[0].compress_type == zipfile.ZIP_STORED)
check("EPUB vẫn mở lại được và có đủ chương", len(core.Epub(out).docs) == 6 and z.testzip() is None)
opf_before = zipfile.ZipFile(io.BytesIO(data)).read("OEBPS/content.opf").decode()
check("OPF: không mất item/spine cũ", all(f'id="c{i}"' in opf and f'idref="c{i}"' in opf for i in range(6)))

# build lại 2 lần: không nhân đôi item
out2 = core.Epub(out).build({}, "vi", nv)
opf2 = zipfile.ZipFile(io.BytesIO(out2)).read("OEBPS/content.opf").decode()
check("build chồng lên EPUB đã có: không nhân đôi file/manifest", opf2.count('id="nhanvat-data"') == 1 and zipfile.ZipFile(io.BytesIO(out2)).namelist().count("nhanvat.json") == 1)
# không bật tuỳ chọn: EPUB y như cũ
pipe.do_nhanvat = False
plain_out = core.Pipeline.build(pipe)
check("tuỳ chọn tắt: không có nhanvat.json", "nhanvat.json" not in zipfile.ZipFile(io.BytesIO(plain_out)).namelist())
# OPF ở gốc
d2 = make_epub(2, ".")
ep2 = core.Epub(d2)
o = zipfile.ZipFile(io.BytesIO(ep2.build({}, "vi", {"chunks": [{"pct": 0, "n": []}]})))
check("OPF ở gốc: href = nhanvat.json", 'href="nhanvat.json"' in o.read("./content.opf").decode() if "./content.opf" in o.namelist() else 'href="nhanvat.json"' in o.read("content.opf").decode())
print("\n%d/%d pass" % (sum(res), len(res))); sys.exit(0 if all(res) else 1)
