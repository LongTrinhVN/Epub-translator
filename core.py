"""
Lõi dịch EPUB Anh -> Việt bằng Gemini (phiên bản 2).

Quy trình:
  1) scan      : đọc toàn sách -> hồ sơ văn phong, nhân vật (giới tính, đại từ), địa danh, tổ chức,
                 thuật ngữ -> hợp nhất thành glossary.json. Tên riêng giữ nguyên tiếng Anh.
  2) translate : dịch từng lô đoạn văn; mỗi lô chỉ nhận nhân vật/thuật ngữ xuất hiện trong lô đó;
                 có ngữ cảnh là phần cuối của lô trước. Lưu cache sau mỗi lô.
  3) qa        : 1 vòng: ghép lại mốc trang bằng code; kiểm định xưng hô I/you; quét lỗi (tiếng Anh,
                 số, tên riêng, thuật ngữ, đại từ); dịch lại đoạn lỗi. Ghi qa_report.json.
  4) build     : ghép lại EPUB (giữ ảnh, CSS, mục lục, mốc trang in).
"""
import copy
import hashlib
import io
import json
import posixpath
import re
import threading
import time
import zipfile
from collections import Counter
from pathlib import Path
from urllib.parse import unquote

from bs4 import BeautifulSoup, NavigableString

BLOCK_TAGS = ["p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote",
              "figcaption", "dt", "dd", "td", "th", "caption", "div"]
XHTML_WRAP = ('<root xmlns="http://www.w3.org/1999/xhtml" '
              'xmlns:epub="http://www.idpf.org/2007/ops">{}</root>')
ROMAN_OR_NUM = re.compile(r"^[\sivxlcdmIVXLCDM\d\W]{0,8}$")
STOP_EN = re.compile(r"\b(the|and|of|to|is|was|that|with|for|which|from|they|their|were|are|this)\b",
                     re.I)
MIN_SAME_LEN = 40   # đoạn giống hệt bản gốc dài hơn mức này mới bị coi là chưa dịch
MAX_NAME_LEN_SKIP = 3
GLOSSARY_VERSION = 4
NV_PATH = "nhanvat.json"        # file dữ liệu nhân vật/viết tắt nhúng trong EPUB (plugin KOReader đọc)
NV_SLICE_CHARS = 30000          # mỗi lần gọi API xử lý tối đa chừng này ký tự gốc


class QuotaExhausted(Exception):
    """Hết hạn mức (thường là hạn mức theo ngày của gói free)."""


class BadOutput(ValueError):
    """Model trả về JSON hỏng/trống/bị chặn."""


class Stopped(Exception):
    """Người dùng bấm dừng."""


# --------------------------------------------------------------------------- helpers
def plain(html: str) -> str:
    return re.sub(r"<[^>]+>", "", html or "").replace("&amp;", "&").strip()


def parse_json(txt):
    t = txt.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    starts = [i for i in (t.find("["), t.find("{")) if i != -1]
    if starts:
        s = min(starts)
        e = max(t.rfind("]"), t.rfind("}"))
        try:
            return json.loads(t[s:e + 1])
        except json.JSONDecodeError:
            pass
    raise BadOutput("Không đọc được JSON từ model")


def list_gemini_models(api_key):
    from google import genai
    client = genai.Client(api_key=api_key)
    bad = ("image", "tts", "embedding", "live", "audio", "robotics", "computer",
           "imagen", "veo", "aqa", "learnlm", "gemma")
    out = []
    for m in client.models.list():
        acts = getattr(m, "supported_actions", None) or []
        name = (m.name or "").replace("models/", "")
        if "generateContent" in acts and name.startswith("gemini") \
                and not any(b in name for b in bad):
            out.append(name)
    return sorted(set(out))


def merge_entities(a: dict, b: dict) -> dict:
    out = {}
    for d in (a, b):
        if not isinstance(d, dict):
            continue
        for k, v in d.items():
            if isinstance(v, list):
                out.setdefault(k, []).extend(v)
            elif k not in out:
                out[k] = v
    return out


QUOTED = re.compile(r"[“\"]([^”\"]{4,})[”\"]")
YEAR = re.compile(r"\b(?:1[0-9]{3}|20[0-9]{2})\b")
SPEECH_PRON = re.compile(r"\b(you|your|yours|I|I'm|I've|I'll|my|me|we|our|us)\b")
MARKER = re.compile(r'<(?P<tag>[A-Za-z][\w:]*)(?P<attrs>(?:\s+[\w:\-]+="[^"]*")*)\s*(?:/>|></(?P=tag)>)')
PLACEHOLDER = re.compile(r"⟦(\d+)⟧")
DEROG = ["hắn", "gã", "ông ta", "anh ta", "cô ta", "bà ta", "chị ta", "cậu ta"]
GROUPS = {"male": ["ông", "anh", "cậu"], "female": ["bà", "cô", "chị"]}
AUDIT_MAX = 150


# ---- ký hiệu / viết tắt phải giữ nguyên (R&D, AT&T, S&P, C++, ™, ®...): bảo vệ bằng code, kiểm tra ở QA
def load_keep():
    try:
        with open(Path(__file__).with_name("keep_terms.json"), encoding="utf-8") as f:
            return [k for k in json.load(f).get("keep", []) if isinstance(k, str) and k.strip()]
    except Exception:
        return []


KEEP_LIST = load_keep()
SYM_HTML = r"[A-Za-z0-9]+(?:(?:&amp;|\+)[A-Za-z0-9]+)+|(?<![\w])[A-Za-z]\+\+|[A-Za-z0-9]+[™®©]"
SYM_PLAIN = re.compile(r"[A-Za-z0-9]+(?:[&+][A-Za-z0-9]+)+|(?<![\w])[A-Za-z]\+\+|[A-Za-z0-9]+[™®©]")
KEEP_PAT = None


def _keep_pattern():
    global KEEP_PAT
    if KEEP_PAT is None:
        terms = sorted({k.replace("&", "&amp;") for k in KEEP_LIST}, key=len, reverse=True)
        alt = "|".join(re.escape(t) for t in terms)
        KEEP_PAT = re.compile((f"(?<![\\w])(?:{alt})(?![\\w])|" if alt else "") + SYM_HTML)
    return KEEP_PAT


def protect_keep(html: str):
    """Thay ký hiệu/viết tắt cần giữ bằng ⟦Kn⟧ (ngoài thẻ HTML) trước khi gửi model."""
    keeps, pat = [], _keep_pattern()
    parts = re.split(r"(<[^>]+>)", html)
    for i, part in enumerate(parts):
        if part.startswith("<"):
            continue
        def sub(m):
            keeps.append(m.group(0))
            return f"⟦K{len(keeps) - 1}⟧"
        parts[i] = pat.sub(sub, part)
    return "".join(parts), keeps


def protect_keep_like(html: str, keeps: list) -> str:
    """Bản dịch cũ gửi kèm: ký hiệu nào trùng với danh sách của bản gốc cũng được thay bằng đúng mã ⟦Kn⟧ đó."""
    used, pat = set(), _keep_pattern()
    parts = re.split(r"(<[^>]+>)", html)
    for i, part in enumerate(parts):
        if part.startswith("<"):
            continue
        def sub(m):
            for k, t in enumerate(keeps):
                if k not in used and t == m.group(0):
                    used.add(k)
                    return f"⟦K{k}⟧"
            return m.group(0)
        parts[i] = pat.sub(sub, part)
    return "".join(parts)


def restore_keep(vi: str, keeps: list) -> str:
    for k, t in enumerate(keeps):
        vi = vi.replace(f"⟦K{k}⟧", t, 1)
    return re.sub(r"⟦K\d+⟧", "", vi)


def keep_tokens(text: str) -> Counter:
    """Các ký hiệu/viết tắt giữ nguyên có trong một đoạn văn bản thuần."""
    c = Counter(m.group(0).lower() for m in SYM_PLAIN.finditer(text))
    for k in KEEP_LIST:
        n = len(re.findall(r"(?<![\w])" + re.escape(k) + r"(?![\w])", text))
        if n:
            c[k.lower()] = max(c[k.lower()], n)
    return c


def wb(term: str) -> re.Pattern:
    return re.compile(r"(?<!\w)" + re.escape(term.strip()) + r"(?!\w)", re.I)


# ---- mốc trang / neo id: phần tử rỗng có thuộc tính id, giữ bằng code
def find_markers(html: str):
    """[(chuỗi_marker, tỉ_lệ_vị_trí_trong_văn_bản, start, end, id)]"""
    out = []
    total = max(1, len(re.sub(r"<[^>]+>", "", html)))
    for m in MARKER.finditer(html):
        if m.group("tag").lower() in ("img", "br", "hr"):
            continue
        idm = re.search(r'\sid="([^"]*)"', m.group("attrs"))
        if not idm:
            continue
        off = len(re.sub(r"<[^>]+>", "", html[:m.start()]))
        out.append((m.group(0), off / total, m.start(), m.end(), idm.group(1)))
    return out


def protect_markers(html: str):
    """Thay marker bằng ⟦k⟧ trước khi gửi model. Trả về (html_đã_thay, [marker...])."""
    ms = find_markers(html)
    for k in range(len(ms) - 1, -1, -1):
        _, _, st, en, _ = ms[k]
        html = html[:st] + f"⟦{k}⟧" + html[en:]
    return html, [m[0] for m in ms]


def insert_at_ratio(vi: str, marker: str, ratio: float) -> str:
    toks = re.split(r"(<[^>]+>)", vi)
    total = sum(len(t) for t in toks if not t.startswith("<"))
    target = int(ratio * total)
    cum = 0
    for i, t in enumerate(toks):
        if t.startswith("<") or not t:
            continue
        if cum + len(t) >= target:
            pos = max(0, target - cum)
            sp = t.find(" ", pos)
            pos = len(t) if sp == -1 else sp
            amp = t.rfind("&", 0, pos)
            if amp != -1 and ";" not in t[amp:pos]:
                semi = t.find(";", pos)
                if semi != -1:
                    pos = semi + 1
            toks[i] = t[:pos] + marker + t[pos:]
            return "".join(toks)
        cum += len(t)
    return vi + marker


def repair_markers(src: str, vi: str) -> str:
    """Bảo đảm mọi marker của bản gốc có đúng 1 bản trong bản dịch (chèn lại theo vị trí tỉ lệ)."""
    ms = find_markers(src)
    if not ms:
        return vi
    src_ids = {m[4]: m[0] for m in ms}
    # bỏ marker bị model sửa thuộc tính (cùng id nhưng khác chuỗi)
    for mv in reversed(find_markers(vi)):
        if mv[4] in src_ids and mv[0] != src_ids[mv[4]]:
            vi = vi[:mv[2]] + vi[mv[3]:]
    for s_, _, _, _, _ in ms:
        while vi.count(s_) > 1:
            i = vi.rfind(s_)
            vi = vi[:i] + vi[i + len(s_):]
    for s_, ratio, _, _, _ in ms:
        if s_ not in vi:
            vi = insert_at_ratio(vi, s_, ratio)
    return vi


def restore_markers(src_html: str, vi: str, markers: list) -> str:
    for k, m in enumerate(markers):
        vi = vi.replace(f"⟦{k}⟧", m, 1)
    vi = PLACEHOLDER.sub("", vi)
    return repair_markers(src_html, vi)


def strip_markers(html: str) -> str:
    for m in reversed(find_markers(html)):
        html = html[:m[2]] + html[m[3]:]
    return html


# ---- tên / thuật ngữ / đại từ
def name_hit(name: str, text: str) -> bool:
    n = (name or "").strip()
    if not n:
        return False
    if n.lower() in text.lower():
        return True
    last = n.split()[-1]
    return len(last) > 3 and re.search(r"\b" + re.escape(last) + r"\b", text) is not None


def looks_like_reference(e: str) -> bool:
    """Dòng chú thích/tài liệu tham khảo: nhiều tên riêng + có năm + nhiều dấu phẩy."""
    words = e.split()
    if len(words) < 6:
        return False
    caps = sum(1 for w in words if w[:1].isupper())
    return bool(YEAR.search(e)) and e.count(",") >= 2 and caps / len(words) >= 0.3


def name_missing(name: str, e: str, v: str) -> bool:
    """Tên có trong bản gốc nhưng không còn trong bản dịch (chấp nhận khi chỉ dùng họ)."""
    n = name.strip()
    if len(n) <= MAX_NAME_LEN_SKIP:
        return False
    if n in e:
        if n in v:
            return False
        last = n.split()[-1]
        return not (len(last) > 3 and re.search(r"\b" + re.escape(last) + r"\b", v))
    parts = n.split()
    if len(parts) > 1:
        last = parts[-1]
        if len(last) > 3 and re.search(r"\b" + re.escape(last) + r"\b", e):
            return re.search(r"\b" + re.escape(last) + r"\b", v) is None
    return False


def check_terms(e: str, v: str, terms: list) -> list:
    """Thuật ngữ trong bảng phải được dịch ĐÚNG cách đã chọn, không dùng cách khác."""
    bad = []
    vl = v.lower()
    for t in terms or []:
        en, vi = (t.get("en") or "").strip(), (t.get("vi") or "").strip()
        if len(en) < 4 or not vi or not wb(en).search(e):
            continue
        avoid = [a for a in (t.get("avoid") or []) if isinstance(a, str) and a.strip()
                 and a.strip().lower() != vi.lower()]
        used_avoid = [a for a in avoid if wb(a).search(v)]
        if used_avoid:
            bad.append(f"'{en}' phải dịch là '{vi}', không dùng '{used_avoid[0]}'")
        elif vi.lower() not in vl:
            bad.append(f"'{en}' phải dịch là '{vi}'")
    return bad[:8]


def pronoun_group(pronoun: str):
    w = (pronoun or "").strip().lower().split(" ")[0]
    for g, lst in GROUPS.items():
        if w in lst:
            return g, w
    return None, w


def check_pronouns(e: str, v: str, people: list) -> list:
    """Đại từ ngôi thứ ba của từng nhân vật phải đúng quy ước, không dùng hắn/gã/... hoặc đổi cấp xưng hô."""
    present = [p for p in people or [] if name_hit(p.get("en"), e)]
    if not present:
        return []
    allowed, banned = set(), set()
    for p in present:
        pron = (p.get("pronoun") or "").strip().lower()
        if pron:
            allowed.add(pron)
        gender = (p.get("gender") or "").lower()
        g, head = pronoun_group(pron)
        if g:
            allowed.add(head)
            allowed.add(f"{head} ấy")
            for other in GROUPS[g]:
                if other != head:
                    banned.add(f"{other} ấy")
    banned |= set(DEROG)
    banned -= allowed
    vl = v.lower()
    found = [b for b in sorted(banned) if re.search(r"(?<!\w)" + re.escape(b) + r"(?!\w)", vl)]
    if not found:
        return []
    who = ", ".join(f"{p.get('en')} → '{p.get('pronoun')}'" for p in present[:4])
    return [f"đại từ sai quy ước ({who}); không dùng: {', '.join(found[:5])}"]


def load_geo():
    """Bảng địa danh Việt hoá (geo_vi.json cạnh core.py). Khoá tra cứu không phân biệt hoa thường."""
    try:
        with open(Path(__file__).with_name("geo_vi.json"), encoding="utf-8") as f:
            d = json.load(f).get("places", {})
        return dict(d)
    except Exception:
        return {}


GEO = load_geo()                                   # giữ nguyên hoa thường của khoá
GEO_L = {k.lower(): v for k, v in GEO.items()}

IMPERIAL = re.compile(
    r"\b(miles?|feet|foot|inch(?:es)?|yards?|pounds?|lbs?|ounces?|gallons?|acres?|mph|fahrenheit)\b"
    r"|°\s?F\b|\bdặm\b|\bđộ F\b", re.I)
IMPERIAL_EN = re.compile(
    r"\b(miles?|feet|foot|inch(?:es)?|yards?|pounds?|lbs?|ounces?|gallons?|acres?|mph|fahrenheit)\b|°\s?F\b",
    re.I)


def place_standalone(e: str, place: str) -> bool:
    """Địa danh đứng một mình (không nằm trong tên tổ chức/tác phẩm như 'Bank of America', 'America Online')."""
    for m in re.finditer(r"(?<![\w])" + re.escape(place) + r"(?![\w])", e):
        before = e[:m.start()].rstrip()
        after = e[m.end():].lstrip()
        if re.search(r"(?:\b[A-Z][\w&.'-]*|\bof|\bthe)$", before) and before and not before.endswith((".", ",", ";", ":", "“", '"')):
            if re.search(r"\b[A-Z][\w&.'-]*$", before) or before.endswith(" of"):
                continue
        if re.match(r"[A-Z][\w&.'-]*", after) and not re.match(r"(?:And|But|The|In|On|At|As|For|With|It|He|She|They|We)\b", after):
            continue
        return True
    return False


def find_issues(en_html: str, vi_html: str, names: list, terms: list = None,
                people: list = None, places: list = None) -> list:
    """Trả về danh sách 'loại: mô tả'. Rỗng nghĩa là đạt."""
    e, v = plain(en_html), plain(vi_html)
    if not v:
        return ["rong: bản dịch rỗng"]
    issues = []
    ref = looks_like_reference(e)
    if not ref:
        if e == v and len(e) >= MIN_SAME_LEN and len(STOP_EN.findall(e)) >= 3:
            issues.append("chua_dich: còn nguyên tiếng Anh, chưa dịch")
        else:
            v2 = v
            for q in QUOTED.findall(v):
                if q in e:
                    v2 = v2.replace(q, " ")
            n_vi = len(STOP_EN.findall(v2))
            if n_vi >= 4 and n_vi / max(1, len(v2.split())) > 0.06:
                issues.append("tieng_anh: còn nhiều từ tiếng Anh xen lẫn")
    ne = Counter(re.findall(r"\d+", e))
    nv = Counter(re.findall(r"\d+", v))
    has_imperial = bool(IMPERIAL_EN.search(e))
    if has_imperial:          # đổi đơn vị làm số thay đổi: chỉ giữ kiểm tra cho năm (>= 4 chữ số)
        ne = Counter({k: c for k, c in ne.items() if len(k) >= 4})
    lost = [k for k in ne if nv[k] < ne[k]]
    invented = [k for k in nv if len(k) >= 3 and nv[k] > ne[k]] if not has_imperial else []
    bad_unit = sorted({m.group(0) for m in IMPERIAL.finditer(v)})
    if bad_unit:
        issues.append("don_vi: phải đổi sang hệ mét (km, m, cm, kg, g, l, ha, °C), còn thấy: "
                      + ", ".join(bad_unit[:5]))
    if lost or invented:
        issues.append("so_lieu: số/năm không khớp bản gốc (không được đổi, bỏ hay thêm số, năm, đơn vị): "
                      + ", ".join((lost + invented)[:6]))
    kt_e = keep_tokens(e)
    if kt_e:
        kt_v = keep_tokens(v)
        lost_kt = [t for t, c in kt_e.items() if kt_v[t] < c]
        if lost_kt:
            issues.append("ky_hieu: thiếu ký hiệu/viết tắt phải giữ nguyên: " + ", ".join(lost_kt[:6]))
    if "⟦" in vi_html:
        issues.append("lo_ma: còn mã giữ chỗ ⟦...⟧ trong bản dịch")
    if not ref and len(e) >= 100 and len(v) < 0.45 * len(e):
        issues.append("thieu_noi_dung: bản dịch ngắn bất thường so với bản gốc, có thể bị bỏ sót ý")
    missing = [n for n in names if n and n.strip() and name_missing(n, e, v)]
    if missing:
        issues.append("ten_rieng: tên riêng bị dịch hoặc phiên âm, phải giữ nguyên: "
                      + ", ".join(missing[:6]))
    wrong_geo = []
    for pl in (places or []):
        en_n, vi_n = (pl.get("en") or "").strip(), (pl.get("vi") or "").strip()
        if en_n and vi_n and en_n.lower() != vi_n.lower() and place_standalone(e, en_n):
            if vi_n.lower() not in v.lower() and re.search(r"(?<![\w])" + re.escape(en_n) + r"(?![\w])", v):
                wrong_geo.append(f"{en_n} -> {vi_n}")
    if wrong_geo:
        issues.append("dia_danh: địa danh phải dùng tên tiếng Việt: " + ", ".join(wrong_geo[:6]))
    if not ref:
        tb = check_terms(e, v, terms)
        if tb:
            issues.append("thuat_ngu: thuật ngữ không nhất quán: " + "; ".join(tb))
        pb = check_pronouns(e, v, people)
        if pb:
            issues.append("dai_tu: " + pb[0])
    src_ids = [m[4] for m in find_markers(en_html)]
    if src_ids and any(vi_html.count(m[0]) != 1 for m in find_markers(en_html)):
        issues.append("mat_trang: thiếu hoặc lặp mốc trang/neo (sẽ được ghép lại bằng code)")
    return issues


# --------------------------------------------------------------------------- Gemini
class Gemini:
    def __init__(self, api_key, model, rpm=5, log=print, stop_event=None):
        from google import genai
        self.client = genai.Client(api_key=api_key)
        self.model = model
        self.min_gap = 60.0 / max(rpm, 1)
        self.last = 0.0
        self.log = log
        self.stop = stop_event or threading.Event()

    def json(self, system, prompt, temperature=0.2, retries=7):
        return parse_json(self._call(system, prompt, temperature, retries, "application/json"))

    def text(self, system, prompt, temperature=0.2, retries=7):
        return self._call(system, prompt, temperature, retries, None)

    def _call(self, system, prompt, temperature, retries, mime):
        from google.genai import types
        kw = dict(system_instruction=system, temperature=temperature)
        if mime:
            kw["response_mime_type"] = mime
        cfg = types.GenerateContentConfig(**kw)
        for attempt in range(retries):
            if self.stop.is_set():
                raise Stopped()
            wait = self.min_gap - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            try:
                r = self.client.models.generate_content(
                    model=self.model, contents=prompt, config=cfg)
                txt = r.text
            except Exception as e:  # lỗi API
                s = str(e)
                low = s.lower()
                if "perday" in low.replace(" ", "").replace("_", "") or "per day" in low:
                    raise QuotaExhausted(s[:300])
                if any(k in s for k in ("429", "RESOURCE_EXHAUSTED", "500", "503",
                                        "UNAVAILABLE", "INTERNAL", "DEADLINE")) \
                        or "timeout" in low or "timed out" in low:
                    d = min(15 * 2 ** attempt, 120)
                    self.log(f"API báo bận/giới hạn, chờ {d}s rồi thử lại ({attempt + 1}/{retries})")
                    for _ in range(d):
                        if self.stop.is_set():
                            raise Stopped()
                        time.sleep(1)
                    continue
                raise
            if not txt:
                raise BadOutput("Phản hồi trống (có thể bị bộ lọc an toàn chặn)")
            return txt
        raise QuotaExhausted("Thử lại nhiều lần vẫn bị giới hạn")


# --------------------------------------------------------------------------- EPUB
class Epub:
    def __init__(self, data: bytes):
        self.data = data
        self.zin = zipfile.ZipFile(io.BytesIO(data))
        self.names = self.zin.namelist()
        cont = BeautifulSoup(self.zin.read("META-INF/container.xml"), "xml")
        self.opf_path = cont.find("rootfile")["full-path"]
        self.opf_dir = posixpath.dirname(self.opf_path)
        self.opf_text = self.zin.read(self.opf_path).decode("utf-8")
        opf = BeautifulSoup(self.opf_text, "xml")
        self.manifest = {}
        for it in opf.find_all("item"):
            href = posixpath.normpath(posixpath.join(self.opf_dir, unquote(it["href"])))
            self.manifest[it["id"]] = dict(href=href, type=it.get("media-type", ""),
                                           props=it.get("properties", ""))
        spine_ids = [i["idref"] for i in opf.find_all("itemref")]
        spine = [self.manifest[i]["href"] for i in spine_ids if i in self.manifest]
        xhtml = [m["href"] for m in self.manifest.values()
                 if "html" in m["type"] and m["href"] in self.names]
        self.doc_paths = [p for p in spine if p in xhtml] + [p for p in xhtml if p not in spine]
        self.ncx_paths = [m["href"] for m in self.manifest.values()
                          if m["type"] == "application/x-dtbncx+xml" and m["href"] in self.names]
        self.docs = []      # (path, soup, [(element, html, key)])
        self.ncx = []       # (path, soup, [(element, text, key)])
        self.page_list = False
        self.pagebreaks = 0
        self._parse()

    @staticmethod
    def _key(s):
        return hashlib.sha1(s.encode("utf-8")).hexdigest()[:16]

    def _parse(self):
        for p in self.doc_paths:
            soup = BeautifulSoup(self.zin.read(p), "xml")
            blocks = []
            for el in soup.find_all(BLOCK_TAGS):
                if el.find(BLOCK_TAGS):
                    continue
                if el.find_parent("nav", attrs={"epub:type": "page-list"}):
                    continue
                txt = el.get_text(strip=True)
                if not re.search(r"[A-Za-z]", txt) or ROMAN_OR_NUM.match(txt):
                    continue
                html = "".join(c.output_ready() if isinstance(c, NavigableString) else str(c)
                               for c in el.contents)
                blocks.append((el, html, self._key(html)))
            self.docs.append((p, soup, blocks))
            if soup.find("nav", attrs={"epub:type": "page-list"}):
                self.page_list = True
            for t in soup.find_all(True):
                et = t.attrs.get("epub:type", "") or ""
                if "pagebreak" in et or t.attrs.get("role") == "doc-pagebreak":
                    self.pagebreaks += 1
        for p in self.ncx_paths:
            soup = BeautifulSoup(self.zin.read(p), "xml")
            if soup.find("pageList"):
                self.page_list = True
            items = []
            for lab in soup.find_all(["navLabel", "docTitle"]):
                if lab.find_parent(["pageList", "navList"]):
                    continue
                t = lab.find("text")
                if t and t.string and re.search(r"[A-Za-z]", t.string):
                    items.append((t, t.string, self._key(t.string)))
            self.ncx.append((p, soup, items))

    def plain_paragraphs(self):
        out = []
        for _, _, blocks in self.docs:
            for el, _, _ in blocks:
                out.append(el.get_text(" ", strip=True))
        return out

    def nv_slices(self, limit=NV_SLICE_CHARS):
        """[(pct, text)]: cắt văn bản gốc thành các phần <= limit ký tự (theo đoạn);
        pct = vị trí bắt đầu phần đó trong sách (0..1), dùng để plugin Kindle chống spoil."""
        paras = self.plain_paragraphs()
        total = sum(len(p) + 1 for p in paras) or 1
        out, cur, n, start, pos = [], [], 0, 0, 0
        for p in paras:
            if cur and n + len(p) + 1 > limit:
                out.append((start / total, "\n".join(cur)))
                cur, n, start = [], 0, pos
            cur.append(p)
            n += len(p) + 1
            pos += len(p) + 1
        if cur:
            out.append((start / total, "\n".join(cur)))
        return out

    def all_items(self):
        """[(key, html, kind)] theo thứ tự, bỏ trùng."""
        seen, out = set(), []
        for _, _, blocks in self.docs:
            for _, html, key in blocks:
                if key not in seen:
                    seen.add(key)
                    out.append((key, html, "html"))
        for _, _, items in self.ncx:
            for _, text, key in items:
                if key not in seen:
                    seen.add(key)
                    out.append((key, text, "plain"))
        return out

    def build(self, cache: dict, mode="vi", nhanvat=None) -> bytes:
        """Mỗi lần build đọc lại EPUB gốc nên gọi nhiều lần không làm hỏng dữ liệu.
        nhanvat: dict dữ liệu nhân vật/viết tắt (xem Pipeline.nhanvat_scan), nhúng vào EPUB."""
        return Epub(self.data)._build(cache, mode, nhanvat)

    def _build(self, cache: dict, mode="vi", nhanvat=None) -> bytes:
        replaced = {}
        for p, soup, blocks in self.docs:
            changed = False
            for el, html, key in blocks:
                vi = cache.get(key)
                if not vi:
                    continue
                changed = True
                if mode == "bi":
                    orig = copy.copy(el)
                    for t in [orig] + list(orig.find_all(True)):
                        t.attrs.pop("id", None)
                    orig["style"] = (orig.get("style", "") + ";color:#666;").lstrip(";")
                    el.insert_before(orig)
                try:
                    frag = BeautifulSoup(XHTML_WRAP.format(vi), "xml").find("root")
                    new_nodes = list(frag.contents)
                except Exception:
                    new_nodes = None
                if not new_nodes:
                    plain_txt = re.sub(r"<[^>]+>", "", vi)
                    new_nodes = [BeautifulSoup("<x/>", "xml").new_string(plain_txt)]
                el.clear()
                for n in new_nodes:
                    el.append(n)
            if changed:
                root = soup.find("html")
                if root is not None:
                    if root.has_attr("lang") or root.has_attr("xml:lang"):
                        root["lang"] = "vi"
                        root["xml:lang"] = "vi"
                replaced[p] = str(soup).encode("utf-8")
        for p, soup, items in self.ncx:
            changed = False
            for t, text, key in items:
                vi = cache.get(key)
                if vi:
                    t.string = re.sub(r"<[^>]+>", "", vi)
                    changed = True
            if changed:
                replaced[p] = str(soup).encode("utf-8")
        opf = re.sub(r"(<dc:language[^>]*>)[^<]*(</dc:language>)", r"\1vi\2", self.opf_text)
        extra = {}
        if nhanvat and nhanvat.get("chunks"):
            extra[NV_PATH] = json.dumps(nhanvat, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            rel = posixpath.relpath(NV_PATH, self.opf_dir or ".")
            if 'id="nhanvat-data"' not in opf:
                opf = opf.replace("</manifest>",
                                  f'<item id="nhanvat-data" href="{rel}" media-type="application/json"/></manifest>', 1)
        replaced[self.opf_path] = opf.encode("utf-8")

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zout:
            for info in self.zin.infolist():
                if info.filename in extra:
                    continue
                data = replaced.get(info.filename, None)
                if data is None:
                    data = self.zin.read(info.filename)
                zout.writestr(copy.copy(info), data)
            for name, data in extra.items():
                zout.writestr(zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0)), data,
                              compress_type=zipfile.ZIP_DEFLATED)
        return buf.getvalue()


# --------------------------------------------------------------------------- Prompts
PROFILE_SYS = ("You are a senior literary translator and editor analysing a book before "
               "translating it from English into Vietnamese. Reply with JSON only.")
EXTRACT_SYS = ("You are a careful research assistant preparing a translation glossary. "
               "Use ONLY what is in the provided text. Do not invent facts. Reply with JSON only.")
CONSOLIDATE_SYS = ("You are a senior English->Vietnamese translator building the definitive "
                   "style guide and glossary for a whole book. Reply with JSON only.")


def profile_prompt(sample):
    return ("TASK: PROFILE\nBelow are excerpts from different parts of a book.\n"
            "Return JSON: {\"genre\": str, \"field\": str (subject area), "
            "\"author_voice\": str (describe tone, register, sentence rhythm, use of anecdote, "
            "irony, technical density; 4-8 sentences, written in Vietnamese), "
            "\"audience\": str}\n\nEXCERPTS:\n" + sample)


def extract_prompt(text):
    return ("TASK: EXTRACT\nFrom the text below list entities that need consistent Vietnamese "
            "rendering. Return JSON: {\"people\": [{\"name\": str, \"gender\": "
            "\"male|female|unknown\" (only if the text shows it, e.g. he/she/Mr/Mrs), "
            "\"role\": str (short; include family or work relation to another person when the text "
            "states it, e.g. 'son of X', 'boss of Y'), \"aliases\": [str]}], "
            "\"relations\": [{\"a\": str, \"b\": str, \"relation\": str (e.g. father-son, "
            "mother-daughter, husband-wife, boss-employee, mentor-student, friends)}] "
            "(only relations stated or clearly implied in the text), "
            "\"places\": [str (countries, cities, regions, sites)], "
            "\"orgs\": [str (companies, agencies, universities, products, publications)], "
            "\"terms\": [{\"en\": str, \"note\": str (domain meaning in this book)}]}. "
            "Terms = specialised/technical vocabulary and recurring concepts. Skip common words.\n\n"
            "TEXT:\n" + text)


def consolidate_prompt(profile, extracted):
    return ("TASK: CONSOLIDATE\nBook profile:\n" + json.dumps(profile, ensure_ascii=False) +
            "\n\nRaw entity lists extracted from consecutive parts of the book:\n" +
            json.dumps(extracted, ensure_ascii=False) +
            "\n\nMerge duplicates and aliases. Rules:\n"
            "- PEOPLE, ORGANISATIONS, COMPANIES, PRODUCTS, PUBLICATIONS, TITLES OF WORKS: the Vietnamese "
            "value must be IDENTICAL to the English spelling. Never transliterate or translate them.\n"
            "- PLACES: continents, regions, countries and cities that have an established Vietnamese "
            "name MUST use it (Asia -> Châu Á, United States/America -> Hoa Kỳ, Japan -> Nhật Bản, "
            "Australia -> Úc, Middle East -> Trung Đông). Names with no established Vietnamese form "
            "keep the original spelling (e.g. Hungary, Texas). Never invent a phonetic spelling "
            "like 'Hung-ga-ri'.\n"
            "- TERMS: choose ONE standard Vietnamese rendering per concept (the established term in "
            "the field if one exists, otherwise keep the English term). Keep acronyms unchanged "
            "(TSMC, EUV). Never give two renderings for one concept. For each term add 'avoid': the "
            "other renderings (Vietnamese or English) that must NOT be used.\n"
            "- PEOPLE: decide one fixed Vietnamese third-person pronoun for narration (e.g. 'ông ấy', "
            "'bà ấy', 'anh ấy', 'cô ấy', 'ông', 'bà') consistent with gender, age and the author's "
            "register. Never mix pronouns for one person. If gender is unknown, use the name instead "
            "of a pronoun. Do not use derogatory 'hắn' or 'gã' unless the author clearly intends contempt.\n"
            "- RELATIONS: for every relation decide the Vietnamese address terms used when the two "
            "people speak to each other or about themselves: a_calls_b, b_calls_a, a_self, b_self "
            "(e.g. father-son: father calls the son 'con' and himself 'bố'; the son calls the father "
            "'bố' and himself 'con'). Respect gender and age. Same pair -> same terms for the whole book.\n"
            "- Include at most ~400 people, ~200 places, ~200 organisations, ~400 terms, ~150 relations; "
            "prioritise recurring ones.\n"
            "Return JSON: {\"style_guide\": str (Vietnamese, concrete instructions for tone, register, "
            "sentence length, numbers, units, quotes, titles), "
            "\"people\": [{\"en\": str, \"gender\": str, \"pronoun\": str, \"self_address\": str, "
            "\"note\": str}], "
            "\"relations\": [{\"a\": str, \"b\": str, \"relation\": str, \"a_calls_b\": str, "
            "\"b_calls_a\": str, \"a_self\": str, \"b_self\": str}], "
            "\"places\": [{\"en\": str, \"vi\": str (established Vietnamese name, else same as en)}], "
            "\"orgs\": [{\"en\": str, \"vi\": str (same as en)}], "
            "\"terms\": [{\"en\": str, \"vi\": str, \"avoid\": [str]}], "
            "\"addressing\": str (Vietnamese: rules for translating 'I', 'you', 'we' in dialogue and "
            "quotes from speaker and listener (gender, age, relationship), and for generic 'you' "
            "addressed to the reader)}")


ADDRESSING_RULES = (
    "ADDRESSING ('I' / 'you' / 'we' in speech and quotes)\n"
    "- For every quoted utterance first decide WHO speaks to WHOM, using the context and the "
    "RELATIONS table. Then use the Vietnamese pair (how the speaker calls the listener, and himself/"
    "herself) from the RELATIONS table. Example: a father speaking to his son says 'con' for 'you' and "
    "'bố' for 'I'; the son says 'bố' for 'you' and 'con' for 'I'.\n"
    "- The speaker's and listener's GENDER and relative AGE decide ông/bà/anh/chị/cô/chú/bác/em/cháu. "
    "Never let the same person call the same listener by different terms. If the relation is not in "
    "the table, infer it from context and keep the same choice whenever that pair speaks again.\n"
    "- KINSHIP / POSSESSIVES: 'my brother/sister/uncle/aunt/father...' and 'his/her ...' must use the exact "
    "Vietnamese kinship word the RELATIONS table gives for that pair and the narrator's own age/gender: "
    "'my elder brother' -> 'anh tôi', 'my younger brother' -> 'em trai tôi', 'my father's younger "
    "brother' -> 'chú tôi', 'my mother's brother' -> 'cậu tôi'. Pick it once and never vary it for the "
    "same person.\n"
    "- In narration, the same person is always referred to by the same pronoun or the same kinship word.\n"
    "- Generic 'you' addressed to the reader: follow the addressing rules below.\n")


def polish_system(g):
    return (
        "You are a senior Vietnamese literary editor. Each item has the English source ('html') and a "
        "draft Vietnamese translation ('previous_translation'). Rewrite the draft so it reads as if "
        "written by a gifted Vietnamese author: natural, smooth, rhythmic, with the same tempo, tone, "
        "humour, irony and energy as the English author. Fix stiff calques and awkward word order. "
        "Check meaning against the source and fix any mistranslation.\n"
        "DO NOT change: HTML tags/attributes, ⟦k⟧ and ⟦Kn⟧ markers (copy each once), numbers, units, proper nouns, "
        "the Vietnamese rendering of every TERM, any pronoun or address term in the tables below, or the "
        "facts. Do not add or remove information. If the draft is already good, return it unchanged.\n"
        "Return ONLY JSON: [{\"id\": <same id>, \"vi\": <final HTML fragment>}].\n\n"
        "AUTHOR'S VOICE / STYLE GUIDE\n" + str(g.get("style_guide", "")) + "\n\n"
        "ADDRESSING RULES\n" + str(g.get("addressing", "")) + "\n\n"
        "PEOPLE TABLE\n" + json.dumps(g.get("people", []), ensure_ascii=False) + "\n\n"
        "RELATIONS TABLE\n" + json.dumps(g.get("relations", []), ensure_ascii=False) + "\n\n"
        "NAMES TABLE (en -> vi)\n" +
        json.dumps(g.get("places", []) + g.get("orgs", []), ensure_ascii=False) + "\n\n"
        "TERMS TABLE\n" + json.dumps(g.get("terms", []), ensure_ascii=False) +
        style_block(g.get("style_samples")))


def style_block(samples):
    if not samples:
        return ""
    pairs = "\n".join(f"EN: {x['en']}\nVI: {x['vi']}\n" for x in samples)
    return ("\n\nREFERENCE TRANSLATIONS (already approved earlier in this book). Match their register, "
            "sentence rhythm, vocabulary choices, pronouns and addressing exactly; stay consistent "
            "with them:\n" + pairs)


def translate_system(g):
    return (
        "You are an expert literary translator from English into Vietnamese. Translate faithfully and "
        "precisely: keep meaning, context, nuance, numbers and every factual detail. Do not summarise, "
        "omit, add or explain. Write natural, fluent Vietnamese that reproduces the author's voice.\n\n"
        "INPUT FORMAT\n"
        "- 'items': each has 'id', 'html' (the source fragment), and optionally 'previous_translation' "
        "and 'problems' (a previous attempt that failed quality checks; fix exactly those problems).\n"
        "- 'context_previous_translation': recent paragraphs as {en, vi} pairs, only for continuity of tone, "
        "pronouns and terms. Do NOT translate or return them.\n"
        "- 'context_next_source': the English that follows this batch, so sentences and quotes that continue "
        "into it are read correctly. Do NOT translate or return it.\n\n"
        "STRICT RULES\n"
        "1. Keep ALL HTML tags and attributes exactly as they are (same tags, same order, same "
        "attributes). Translate only the visible text between tags. Keep entities such as &amp; as they are.\n"
        "2. Tokens like ⟦0⟧, ⟦1⟧ are page markers. Copy each one EXACTLY ONCE into the translation, at the "
        "same place in the sentence flow as in the source. Never drop, repeat, move across sentences "
        "or alter them.\n"
        "2b. Tokens like ⟦K0⟧, ⟦K1⟧ stand for symbols or abbreviations that must stay untouched (for example "
        "R&D, AT&T, C++). Treat each as an ordinary word, copy it EXACTLY ONCE, never expand, translate, "
        "shorten or drop it.\n"
        "3. PROPER NOUNS keep their ORIGINAL English spelling exactly: people, companies, "
        "organisations, products, publications and titles of works. Never transliterate them into "
        "Vietnamese sounds. GEOGRAPHY (continents, regions, countries, well-known cities) uses the "
        "established Vietnamese name from the NAMES table (en -> vi): America and the US are 'Hoa Kỳ', "
        "Asia is 'Châu Á'. A place with vi equal to en (e.g. Hungary) keeps its English spelling, "
        "never a phonetic respelling. Use the NAMES table every time.\n"
        "4. TERMS: use the exact Vietnamese rendering from the TERMS table every time. Never use the "
        "'avoid' variants and never invent another rendering for a listed term.\n"
        "5. Third-person pronouns: use exactly the pronoun fixed for each person in the PEOPLE table. "
        "Never switch between anh/ông/hắn/ngài/gã/y for the same person. If a pronoun would be "
        "ambiguous, repeat the name.\n"
        "6. " + ADDRESSING_RULES.replace("\n- ", "\n   - ") + "\n"
        "7. Numbers: keep every year, date, count and money amount exactly. Use the Vietnamese decimal "
        "comma (11.8 becomes 11,8). Never convert a year into a century or another form.\n"
        "7b. UNITS: convert EVERY imperial/US unit to the metric system and write only the metric value: "
        "1 mile = 1,609 km; 1 foot = 0,3048 m; 1 inch = 2,54 cm; 1 yard = 0,9144 m; 1 pound = 0,4536 kg; "
        "1 ounce = 28,35 g; 1 US gallon = 3,785 l; 1 acre = 0,4047 ha; 1 square mile = 2,59 km²; "
        "mph -> km/h; °F -> °C = (F - 32) x 5/9. Round naturally (keep 'khoảng' or 'hơn' when the source "
        "is approximate; do not give false precision). Units already metric (nanometre, mm, km, kg) stay. "
        "Do not leave 'mile', 'foot', 'inch', 'pound', 'ounce', 'gallon', 'acre' or '°F' in the output.\n"
        "8. Do not leave English words in the Vietnamese text except proper nouns and acronyms.\n"
        "8b. NATURAL VIETNAMESE: translate the meaning and the effect, not the English word order. Read each "
        "sentence, then say it the way a gifted Vietnamese writer would. Re-cut long English sentences into "
        "Vietnamese rhythm; avoid calques (overusing 'được/bị', 'của', 'những', 'một', stacked relative "
        "clauses, 'điều mà', 'việc mà'). Prefer active, concrete verbs; drop pronouns Vietnamese does not need.\n"
        "8c. AUTHOR'S ENERGY: reproduce the author's tempo and attitude. Keep short punchy sentences short, "
        "keep rhetorical questions, irony, understatement, humour, suspense and dry asides alive; do not "
        "flatten them into neutral report language, and do not make them more flowery than the source. Match "
        "the register of every quote (casual speech stays casual, official language stays formal).\n"
        "9. Return ONLY JSON: an array [{\"id\": <same id>, \"vi\": <translated HTML fragment>}] covering "
        "every item.\n\n"
        "AUTHOR'S VOICE / STYLE GUIDE\n" + str(g.get("style_guide", "")) + "\n"
        "Book profile: " + json.dumps(g.get("profile", {}), ensure_ascii=False) + "\n\n"
        "ADDRESSING RULES (book-specific)\n" + str(g.get("addressing", "")) + "\n\n"
        "PEOPLE TABLE (en, gender, pronoun, self_address, note)\n" +
        json.dumps(g.get("people", []), ensure_ascii=False) + "\n\n"
        "RELATIONS TABLE (a, b, relation, a_calls_b, b_calls_a, a_self, b_self)\n" +
        json.dumps(g.get("relations", []), ensure_ascii=False) + "\n\n"
        "NAMES TABLE (en -> vi: use the vi spelling exactly; organisations and people keep English)\n" +
        json.dumps(g.get("places", []) + g.get("orgs", []), ensure_ascii=False) + "\n\n"
        "TERMS TABLE (en -> vi, avoid)\n" + json.dumps(g.get("terms", []), ensure_ascii=False) +
        style_block(g.get("style_samples")))


def audit_system(g):
    return (
        "You are a meticulous Vietnamese editor auditing a translation of a book from English. Check ONLY "
        "how people address each other in quoted speech and interviews: the translation of I/you/we/my/your/our "
        "must follow the speaker->listener relation, gender and age, be consistent for the same pair, and "
        "use the right third-person pronouns.\n\n" + ADDRESSING_RULES +
        "\nINPUT: JSON {\"items\": [{\"id\", \"en\", \"vi\"}]}. For each item return "
        "{\"id\", \"ok\": true|false, \"problem\": str (Vietnamese, short), \"vi\": str}. If ok is false, "
        "'vi' is the corrected translation: change ONLY the wrong address terms/pronouns, keep every HTML tag, "
        "attribute, number and name exactly as in the input 'vi'. If ok is true, leave 'vi' empty. "
        "Return ONLY a JSON array.\n\n"
        "ADDRESSING RULES (book-specific)\n" + str(g.get("addressing", "")) + "\n\n"
        "PEOPLE TABLE\n" + json.dumps(g.get("people", []), ensure_ascii=False) + "\n\n"
        "RELATIONS TABLE\n" + json.dumps(g.get("relations", []), ensure_ascii=False))


# --------------------------------------------------------------------------- Pipeline
def merge_places(places, text):
    """Bảng địa danh gửi cho model: địa danh của sách + mọi mục trong geo_vi.json xuất hiện trong lô."""
    have = {(p.get("en") or "").lower() for p in places}
    out = list(places)
    for en, vi in GEO.items():
        if en.lower() not in have and re.search(r"(?<![\w])" + re.escape(en) + r"(?![\w])", text):
            out.append({"en": en, "vi": vi})
    return out


NHANVAT_SYS = ("Từ đoạn sau, liệt kê 2 loại, mỗi mục một dòng, không giải thích thêm.\n"
               "1) Nhân vật có tên riêng (người), dạng: P | Tên | công việc/vai trò/bộ phận và việc chính họ "
               "làm trong đoạn này (1-2 câu ngắn, tối đa 30 từ, tiếng Việt). Giữ nguyên tên tiếng Anh. "
               "Bỏ người chỉ nhắc thoáng qua, tối đa 20 người.\n"
               "2) Từ viết tắt (chữ in hoa từ 2 ký tự, ví dụ TSMC, EUV), dạng: A | VIẾT TẮT | nghĩa đầy đủ "
               "như sách ghi (tiếng Anh nguyên văn) - nó là gì, làm gì (tối đa 30 từ, tiếng Việt). Chỉ lấy "
               "nghĩa theo văn bản đoạn này; nếu đoạn không giải thích nghĩa đầy đủ thì bỏ qua. Tối đa 15 mục.\n"
               "Không có gì thì trả '-'.")


def parse_nhanvat(text: str):
    """Dòng 'P | Tên | mô tả' / 'A | VIẾT TẮT | mô tả' -> [[tên, mô tả], [tên, mô tả, "a"], ...]."""
    out = []
    for raw in (text or "").splitlines():
        line = re.sub(r"^[\s\-\*]+", "", raw).replace("*", "")
        m = re.match(r"^([PpAa])\s*\|\s*(.+)$", line)
        if not m or "|" not in m.group(2):
            continue
        name, note = [x.strip() for x in m.group(2).split("|", 1)]
        if not name or len(name) > 60 or not note:
            continue
        out.append([name, note, "a"] if m.group(1) in "Aa" else [name, note])
    return out


class Pipeline:
    def __init__(self, epub_bytes, api_key, model, workdir, mode="vi", rpm=5,
                 batch_chars=20000, progress=None, log=print, stop_event=None, polish=False,
                 nhanvat=False):
        self.ep = Epub(epub_bytes)
        self.dir = Path(workdir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.mode = mode
        self.do_polish = polish
        self.do_nhanvat = nhanvat
        self.nv_path = self.dir / "nhanvat_data.json"
        self.batch_chars = batch_chars
        self.progress = progress or (lambda stage, frac, msg: None)
        self.log = log
        self.stop = stop_event or threading.Event()
        self.g = Gemini(api_key, model, rpm, log, self.stop)
        self.cache_path = self.dir / "cache.json"
        self.gloss_path = self.dir / "glossary.json"
        self.scan_path = self.dir / "scan_progress.json"
        self.qa_path = self.dir / "qa_report.json"
        self.cache = self._load(self.cache_path, {})
        self.glossary = self._load(self.gloss_path, None)
        self.style_path = self.dir / "style_samples.json"
        self.style_samples = self._load(self.style_path, [])
        self.failed = 0

    def _learn_style(self, src):
        """Sau khi dịch được vài chục đoạn: chọn vài cặp EN/VI đạt kiểm tra làm mẫu văn phong,
        đưa vào mọi lô sau để giọng văn, đại từ, xưng hô thống nhất xuyên suốt sách."""
        if self.style_samples or len(self.cache) < 40:
            return
        g = self.glossary or {}
        names = self._names()
        cands = []
        for k, h in src.items():
            if k not in self.cache:
                continue
            e, v = plain(h), plain(self.cache[k])
            if not 140 <= len(e) <= 420 or find_issues(h, self.cache[k], names, g.get("terms", []),
                                                      g.get("people", []), g.get("places", [])):
                continue
            cands.append((k, e, v, bool(QUOTED.search(e))))
        if len(cands) < 4:
            return
        talk = [c for c in cands if c[3]][:2]
        rest = [c for c in cands if not c[3]]
        step = max(1, len(rest) // 3)
        pick = talk + rest[::step][:3]
        self.style_samples = [{"en": e, "vi": v} for _, e, v, _ in pick]
        self._save(self.style_path, self.style_samples)
        self.log(f"Đã chọn {len(self.style_samples)} đoạn mẫu để giữ thống nhất văn phong.")

    @staticmethod
    def _load(path, default):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default

    def _save(self, path, obj):
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)

    # ---- 1) scan
    def _extract(self, text, depth=0):
        try:
            return self.g.json(EXTRACT_SYS, extract_prompt(text), temperature=0.1)
        except BadOutput:
            if depth >= 2 or len(text) < 3000:
                self.log("Một khối quét không đọc được JSON sau khi đã chia nhỏ, bỏ qua khối đó.")
                return {}
            cut = text.rfind("\n", 0, len(text) // 2)
            if cut <= 0:
                cut = len(text) // 2
            self.log("Khối quét lỗi JSON, chia đôi để quét lại.")
            return merge_entities(self._extract(text[:cut], depth + 1),
                                  self._extract(text[cut:], depth + 1))

    def _consolidate(self, st):
        g = None
        for attempt in range(3):
            try:
                g = self.g.json(CONSOLIDATE_SYS, consolidate_prompt(st["profile"], st["extracted"]),
                                temperature=0.2)
                break
            except BadOutput:
                if attempt == 2:
                    raise
        if not isinstance(g, dict):
            raise RuntimeError("Glossary không hợp lệ")
        for item in g.get("orgs", []):       # tổ chức, công ty, sản phẩm: giữ nguyên tiếng Anh
            if isinstance(item, dict) and item.get("en"):
                item["vi"] = item["en"]
        for item in g.get("places", []):     # địa danh: bảng geo_vi.json ưu tiên hơn model
            if isinstance(item, dict) and item.get("en"):
                item["vi"] = GEO_L.get(item["en"].strip().lower()) or item.get("vi") or item["en"]
        g["profile"] = st["profile"]
        g["version"] = GLOSSARY_VERSION
        self.glossary = g
        self._save(self.gloss_path, g)

    def scan(self):
        st = self._load(self.scan_path, {})
        if self.glossary and self.glossary.get("version", 0) >= GLOSSARY_VERSION:
            self.log("Đã có glossary từ lần chạy trước, bỏ qua bước quét.")
            return
        if self.glossary:
            if st.get("extracted") and st.get("profile"):
                self.log("Glossary cũ thiếu bảng quan hệ/thuật ngữ cần tránh: hợp nhất lại từ dữ liệu quét "
                         "đã lưu (1 yêu cầu).")
                self.progress("scan", 0.5, "Nâng cấp glossary (quan hệ xưng hô, thuật ngữ)...")
                self._consolidate(st)
                self.progress("scan", 1.0, "Xong bước quét.")
            else:
                self.log("Glossary cũ không có dữ liệu quét để nâng cấp; vẫn dùng, nhưng chưa có bảng "
                         "quan hệ xưng hô. Muốn đầy đủ, hãy xoá dữ liệu và quét lại.")
            return
        paras = self.ep.plain_paragraphs()
        full = "\n".join(paras)
        if not full.strip():
            raise RuntimeError("Không tìm thấy văn bản trong EPUB.")

        chunks, cur, n = [], [], 0
        for p in paras:
            cur.append(p)
            n += len(p) + 1
            if n >= 120000:
                chunks.append("\n".join(cur))
                cur, n = [], 0
        if cur:
            chunks.append("\n".join(cur))
        total = len(chunks) + 2

        if "profile" not in st:
            self.progress("scan", 0.0, "Phân tích văn phong tác giả...")
            L = len(full)
            pts = [int(L * f) for f in (0.02, 0.12, 0.25, 0.37, 0.5, 0.62, 0.75, 0.87, 0.95)]
            sample = "\n\n---\n\n".join(full[s:s + 3000] for s in pts)
            st["profile"] = self.g.json(PROFILE_SYS, profile_prompt(sample))
            self._save(self.scan_path, st)
        st.setdefault("extracted", [])
        for i, ch in enumerate(chunks):
            if i < len(st["extracted"]):
                continue
            self.progress("scan", (i + 1) / total, f"Quét nhân vật và thuật ngữ ({i + 1}/{len(chunks)})...")
            st["extracted"].append(self._extract(ch))
            self._save(self.scan_path, st)
        self.progress("scan", (total - 1) / total, "Hợp nhất glossary, bảng xưng hô và quan hệ...")
        self._consolidate(st)
        self.progress("scan", 1.0, "Xong bước quét.")

    # ---- glossary cho từng lô (chỉ đưa vào mục liên quan)
    def _glossary_for(self, text):
        g = self.glossary
        low = text.lower()
        people = [p for p in g.get("people", []) if name_hit(p.get("en"), text)]
        return {
            "style_guide": g.get("style_guide", ""),
            "addressing": g.get("addressing", ""),
            "profile": g.get("profile", {}),
            "style_samples": getattr(self, "style_samples", []),
            "people": people,
            "relations": [r for r in g.get("relations", [])
                          if name_hit(r.get("a"), text) and name_hit(r.get("b"), text)],
            "places": merge_places([p for p in g.get("places", []) if name_hit(p.get("en"), text)],
                                   text),
            "orgs": [p for p in g.get("orgs", []) if name_hit(p.get("en"), text)],
            "terms": [t for t in g.get("terms", []) if (t.get("en") or "").lower() in low],
        }

    # ---- 2) translate
    def _batches(self, items):
        batch, n = [], 0
        for it in items:
            batch.append(it)
            n += len(it[1])
            if n >= self.batch_chars:
                yield batch
                batch, n = [], 0
        if batch:
            yield batch

    def _translate_items(self, items, ctx, notes=None, prev=None):
        """items: [(key, html, kind)] -> dict key->vi. Tự chia nhỏ nếu model lỗi.
        Mốc trang được thay bằng ⟦k⟧ khi gửi và ghép lại bằng code khi nhận."""
        text = " ".join(plain(h) for _, h, _ in items)
        system = translate_system(self._glossary_for(text))
        payload_items, protected, kept = [], {}, {}
        for i, (k, h, _) in enumerate(items):
            ph, mk = protect_markers(h)
            ph, kp = protect_keep(ph)
            protected[k], kept[k] = mk, kp
            entry = {"id": i + 1, "html": ph}
            if prev and k in prev:
                entry["previous_translation"] = protect_keep_like(strip_markers(prev[k]), kept[k])
            if notes and k in notes:
                entry["problems"] = notes[k]
            payload_items.append(entry)
        payload = {"context_previous_translation": ctx, "items": payload_items}
        nxt = getattr(self, "_next_ctx", "")
        if nxt:
            payload["context_next_source"] = nxt
        polishing = getattr(self, "_polishing", False)
        if polishing:
            system = polish_system(self._glossary_for(text))
        prompt = ("TASK: POLISH\n" if polishing else "TASK: TRANSLATE\n") + json.dumps(payload, ensure_ascii=False)
        try:
            out = self.g.json(system, prompt)
            if isinstance(out, dict):
                out = out.get("items") or out.get("translations") or list(out.values())
            res = {}
            for o in out:
                try:
                    k, src_html = items[int(o["id"]) - 1][0], items[int(o["id"]) - 1][1]
                    if isinstance(o.get("vi"), str) and o["vi"].strip():
                        res[k] = restore_markers(src_html, restore_keep(o["vi"], kept[k]), protected[k])
                except Exception:
                    continue
        except BadOutput as e:
            self.log(f"Lô lỗi ({e}); chia nhỏ để dịch lại.")
            if len(items) == 1:
                return {}
            mid = len(items) // 2
            res = self._translate_items(items[:mid], ctx, notes, prev)
            res.update(self._translate_items(items[mid:], ctx, notes, prev))
            return res
        missing = [it for it in items if it[0] not in res]
        if missing and len(missing) < len(items):
            res.update(self._translate_items(missing, ctx, notes, prev))
        elif missing and len(items) > 1:
            mid = len(items) // 2
            res.update(self._translate_items(items[:mid], ctx, notes, prev))
            res.update(self._translate_items(items[mid:], ctx, notes, prev))
        return res

    def translate(self):
        all_items = self.ep.all_items()
        total_all = len(all_items)
        todo = [it for it in all_items if it[0] not in self.cache]
        src_all = {k: h for k, h, _ in all_items}
        order = {k: i for i, (k, _, _) in enumerate(all_items)}
        done = total_all - len(todo)
        tail = []
        failed = 0
        for batch in self._batches(todo):
            if self.stop.is_set():
                raise Stopped()
            self.progress("translate", done / max(total_all, 1),
                          f"Đang dịch: {done}/{total_all} đoạn")
            last = order[batch[-1][0]]
            self._next_ctx = " ".join(plain(h) for _, h, _ in all_items[last + 1:last + 3])[:900]
            res = self._translate_items(batch, tail)
            for k, v in res.items():
                self.cache[k] = v
            failed += len(batch) - len(res)
            done += len(res)
            tail = [{"en": plain(h)[:400], "vi": plain(self.cache[k])[:500]}
                    for k, h, _ in batch if k in self.cache and len(plain(h)) > 60][-3:] or tail
            self._save(self.cache_path, self.cache)
            self._learn_style(src_all)
        self.failed = failed
        self.progress("translate", done / max(total_all, 1), f"Dịch xong {done}/{total_all} đoạn")

    # ---- 2b) biên tập văn phong (tuỳ chọn, tốn thêm ~1 lượt yêu cầu cho mỗi lô)
    def polish(self):
        src = {k: h for k, h, _ in self.ep.all_items()}
        done_path = self.dir / "polished.json"
        done = set(self._load(done_path, []))
        g = self.glossary or {}
        names = self._names()
        todo = [(k, src[k], "html") for k in src if k in self.cache and k not in done
                and len(plain(src[k])) >= 80]
        total = len(todo)
        n = 0
        kept = 0
        self._polishing = True
        try:
            for batch in self._batches(todo):
                if self.stop.is_set():
                    raise Stopped()
                self.progress("polish", n / max(total, 1), f"Biên tập văn phong: {n}/{total} đoạn")
                keys = [k for k, _, _ in batch]
                self._next_ctx = ""
                res = self._translate_items(batch, "", prev={k: self.cache[k] for k in keys})
                for k, v in res.items():
                    old, h = self.cache[k], src[k]
                    # chỉ nhận bản biên tập nếu không phát sinh lỗi mới (số liệu, tên, thuật ngữ, đại từ)
                    chk = lambda x: find_issues(h, x, names, g.get("terms", []), g.get("people", []),
                                                g.get("places", []))
                    if plain(v) and (not chk(v) or chk(old)):
                        self.cache[k] = v
                        kept += 1
                done.update(keys)
                n += len(batch)
                self._save(self.cache_path, self.cache)
                self._save(done_path, sorted(done))
        finally:
            self._polishing = False
        self.progress("polish", 1.0, f"Biên tập xong: {kept}/{total} đoạn được viết lại")

    # ---- 3) QA (đúng 1 vòng)
    def _names(self):
        g = self.glossary or {}
        names = [p.get("en", "") for p in g.get("people", [])]
        names += [p.get("en", "") for p in g.get("places", [])
                  if (p.get("vi") or "").lower() == (p.get("en") or "").lower()]
        names += [p.get("en", "") for p in g.get("orgs", [])]
        return [n for n in names if n]

    def _audit_candidates(self, src):
        """Đoạn có lời thoại/trích dẫn chứa I/you/we và có nhân vật trong glossary."""
        g = self.glossary or {}
        people, rels = g.get("people", []), g.get("relations", [])
        scored = []
        for k, h in src.items():
            if k not in self.cache:
                continue
            e = plain(h)
            if not any(SPEECH_PRON.search(q) for q in QUOTED.findall(e)):
                continue
            present = [p for p in people if name_hit(p.get("en"), e)]
            if not present:
                continue
            pair = any(name_hit(r.get("a"), e) and name_hit(r.get("b"), e) for r in rels)
            scored.append((0 if pair else 1, k))
        scored.sort()
        return [k for _, k in scored[:AUDIT_MAX]]

    def qa(self):
        """Đúng 1 vòng: sửa mốc trang bằng code -> quét luật + kiểm định xưng hô bằng model -> dịch lại các đoạn
        lỗi (kèm mô tả lỗi) -> kiểm tra lại để báo cáo."""
        src = {k: h for k, h, _ in self.ep.all_items()}
        names = self._names()
        g = self.glossary or {}
        terms, people = g.get("terms", []), g.get("people", [])
        places = list(g.get("places", []))
        have = {(p.get("en") or "").lower() for p in places}
        places += [{"en": k, "vi": v} for k, v in GEO.items() if k.lower() not in have]

        def check_all():
            found = {}
            for k, h in src.items():
                if k in self.cache:
                    iss = find_issues(h, self.cache[k], names, terms, people, places)
                    if iss:
                        found[k] = iss
            return found

        # (a) mốc trang: sửa bằng code, không cần model
        self.progress("qa", 0.0, "QA 1/4: kiểm tra và ghép lại mốc trang...")
        repaired = 0
        for k, h in src.items():
            if k in self.cache:
                new = repair_markers(h, self.cache[k])
                if new != self.cache[k]:
                    self.cache[k] = new
                    repaired += 1
        if repaired:
            self._save(self.cache_path, self.cache)
        self.log(f"QA: đã ghép lại mốc trang ở {repaired} đoạn")

        # (b) kiểm định xưng hô I/you trong lời thoại bằng model
        cands = self._audit_candidates(src)
        audited_fixed = 0
        if cands and self.glossary:
            self.log(f"QA: kiểm định xưng hô ở {len(cands)} đoạn có lời thoại")
            items = [(k, src[k], "html") for k in cands]
            done = 0
            for batch in self._batches(items):
                if self.stop.is_set():
                    raise Stopped()
                self.progress("qa", 0.05 + 0.3 * done / len(cands),
                              f"QA 2/4: kiểm định xưng hô {done}/{len(cands)} đoạn")
                text = " ".join(plain(h) for _, h, _ in batch)
                payload = {"items": [{"id": i + 1, "en": h, "vi": self.cache[k]}
                                     for i, (k, h, _) in enumerate(batch)]}
                try:
                    out = self.g.json(audit_system(self._glossary_for(text)),
                                      "TASK: AUDIT\n" + json.dumps(payload, ensure_ascii=False))
                    if isinstance(out, dict):
                        out = out.get("items") or list(out.values())
                    for o in out:
                        try:
                            k, h, _ = batch[int(o["id"]) - 1]
                            if o.get("ok") is False and isinstance(o.get("vi"), str) and o["vi"].strip():
                                self.cache[k] = repair_markers(h, o["vi"])
                                audited_fixed += 1
                        except Exception:
                            continue
                except BadOutput:
                    self.log("Một lô kiểm định xưng hô trả JSON lỗi, bỏ qua lô đó.")
                done += len(batch)
                self._save(self.cache_path, self.cache)
            self.log(f"QA: kiểm định xưng hô đã sửa {audited_fixed}/{len(cands)} đoạn")

        # (c) quét luật toàn bộ rồi dịch lại đúng các đoạn lỗi
        self.progress("qa", 0.4, "QA 3/4: quét lỗi (số liệu, tên riêng, thuật ngữ, đại từ)...")
        issues = check_all()
        by_type = Counter(i.split(":")[0] for v in issues.values() for i in v)
        self.log(f"QA: tìm thấy {len(issues)} đoạn lỗi. Theo loại: {dict(by_type)}")
        total = len(issues)
        done = 0
        if total:
            redo = [(k, src[k], "html") for k in issues]
            for batch in self._batches(redo):
                if self.stop.is_set():
                    raise Stopped()
                keys = [k for k, _, _ in batch]
                self.progress("qa", 0.45 + 0.5 * done / total, f"QA 4/4: đang sửa {done}/{total} đoạn lỗi")
                # mã giữ chỗ sót hoặc bản dịch thiếu ý: dịch lại từ bản gốc, không đưa bản hỏng làm mẫu
                res = self._translate_items(batch, "",
                                            notes={k: issues[k] for k in keys},
                                            prev={k: self.cache[k] for k in keys if k in self.cache
                                                  and not any(i.startswith(("lo_ma", "thieu_noi_dung"))
                                                              for i in issues[k])})
                for k, v in res.items():
                    self.cache[k] = v
                done += len(batch)
                self._save(self.cache_path, self.cache)
        final = check_all()
        fixed = total - len(final)
        report = [{"issues": iss, "en_preview": plain(src[k])[:160],
                   "vi_preview": plain(self.cache.get(k, ""))[:160]} for k, iss in final.items()]
        self._save(self.qa_path, report)
        self.log(f"QA xong: sửa {fixed}/{total}, còn {len(final)} đoạn chưa đạt (xem qa_report.json)")
        self.progress("qa", 1.0, f"QA xong: sửa {fixed}/{total}, còn {len(final)} đoạn cần xem lại")

    # ---- 4) build
    # ---- 5) nhân vật + viết tắt (tuỳ chọn), nhúng vào EPUB cho plugin KOReader "Nhân vật"
    def nhanvat_data(self):
        d = self._load(self.nv_path, None)
        return d if isinstance(d, dict) and d.get("chunks") else None

    def nhanvat_scan(self):
        d = self._load(self.nv_path, None) or {}
        chunks = d.get("chunks", [])
        slices = self.ep.nv_slices()
        for i, (pct, text) in enumerate(slices):
            if i < len(chunks):
                continue
            self.progress("nhanvat", i / len(slices), f"Trích nhân vật và từ viết tắt ({i + 1}/{len(slices)})...")
            try:
                n = parse_nhanvat(self.g.text(NHANVAT_SYS, text, temperature=0.1))
            except BadOutput:
                self.log(f"Phần {i + 1} bị chặn hoặc trống, bỏ qua phần này.")
                n = []
            chunks.append({"pct": round(pct, 5), "n": n})
            self._save(self.nv_path, {"format": "nhanvat-embedded", "v": 1,
                                      "total": len(slices), "chunks": chunks})
        self.progress("nhanvat", 1.0, "Xong phần nhân vật và từ viết tắt.")

    def build(self, mode=None) -> bytes:
        nv = self.nhanvat_data() if self.do_nhanvat else None
        return self.ep.build(self.cache, mode or self.mode, nv)

    def stats(self):
        total = len(self.ep.all_items())
        return dict(total=total, done=sum(1 for k, _, _ in self.ep.all_items() if k in self.cache),
                    page_list=self.ep.page_list, pagebreaks=self.ep.pagebreaks)

    def run(self):
        self.scan()
        self.translate()
        if self.do_polish:
            self.polish()
        self.qa()
        if self.do_nhanvat:
            self.nhanvat_scan()
