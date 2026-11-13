"""
Lõi dịch EPUB Anh -> Việt bằng Gemini (phiên bản 2).

Quy trình:
  1) scan      : đọc toàn sách -> hồ sơ văn phong, nhân vật (giới tính, đại từ), địa danh, tổ chức,
                 thuật ngữ -> hợp nhất thành glossary.json. Tên riêng giữ nguyên tiếng Anh.
  2) translate : dịch từng lô đoạn văn; mỗi lô chỉ nhận nhân vật/thuật ngữ xuất hiện trong lô đó;
                 có ngữ cảnh là phần cuối của lô trước. Lưu cache sau mỗi lô.
  3) qa        : tự kiểm tra từng đoạn (còn tiếng Anh, giống bản gốc, số bị đổi, tên riêng bị dịch),
                 dịch lại các đoạn lỗi kèm mô tả lỗi. Ghi qa_report.json.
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


def looks_like_reference(e: str) -> bool:
    """Dòng chú thích/tài liệu tham khảo: nhiều tên riêng + có năm + nhiều dấu phẩy."""
    words = e.split()
    if len(words) < 6:
        return False
    caps = sum(1 for w in words if w[:1].isupper())
    return bool(YEAR.search(e)) and e.count(",") >= 2 and caps / len(words) >= 0.3


def name_missing(name: str, e: str, v: str) -> bool:
    """Tên có trong bản gốc nhưng không còn trong bản dịch.
    Chấp nhận khi tác giả/bản dịch chỉ dùng họ (vd 'Grove' thay cho 'Andy Grove')."""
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


def find_issues(en_html: str, vi_html: str, names: list) -> list:
    """Trả về danh sách mã lỗi dạng 'loai: mô tả'. Rỗng nghĩa là đạt."""
    e, v = plain(en_html), plain(vi_html)
    if not v:
        return ["rong: bản dịch rỗng"]
    issues = []
    ref = looks_like_reference(e)
    if not ref:
        if e == v and len(e) >= MIN_SAME_LEN and len(STOP_EN.findall(e)) >= 3:
            issues.append("chua_dich: còn nguyên tiếng Anh, chưa dịch")
        else:
            # bỏ các đoạn trích đặt trong ngoặc kép mà bản gốc cũng có nguyên văn (tên sách, tiêu đề)
            v2 = v
            for q in QUOTED.findall(v):
                if q in e:
                    v2 = v2.replace(q, " ")
            n_vi = len(STOP_EN.findall(v2))
            if n_vi >= 4 and n_vi / max(1, len(v2.split())) > 0.06:
                issues.append("tieng_anh: còn nhiều từ tiếng Anh xen lẫn")
    ne = Counter(re.findall(r"\d+", e))
    nv = Counter(re.findall(r"\d+", v))
    lost = [k for k in ne if nv[k] < ne[k]]
    invented = [k for k in nv if len(k) >= 3 and nv[k] > ne[k]]
    if lost or invented:
        issues.append("so_lieu: số/năm không khớp bản gốc (không được đổi, bỏ hay thêm số, năm, đơn vị): "
                      + ", ".join((lost + invented)[:6]))
    missing = [n for n in names if n and n.strip() and name_missing(n, e, v)]
    if missing:
        issues.append("ten_rieng: tên riêng bị dịch hoặc phiên âm, phải giữ nguyên: "
                      + ", ".join(missing[:6]))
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
        from google.genai import types
        cfg = types.GenerateContentConfig(
            system_instruction=system, temperature=temperature,
            response_mime_type="application/json")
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
            return parse_json(txt)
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

    def build(self, cache: dict, mode="vi") -> bytes:
        """Mỗi lần build đọc lại EPUB gốc nên gọi nhiều lần không làm hỏng dữ liệu."""
        return Epub(self.data)._build(cache, mode)

    def _build(self, cache: dict, mode="vi") -> bytes:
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
        replaced[self.opf_path] = opf.encode("utf-8")

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zout:
            for info in self.zin.infolist():
                data = replaced.get(info.filename, None)
                if data is None:
                    data = self.zin.read(info.filename)
                zout.writestr(copy.copy(info), data)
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
            "\"role\": str (short), \"aliases\": [str]}], "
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
            "- PROPER NOUNS (people, places, organisations, companies, products, publications, "
            "titles of works): the Vietnamese value must be IDENTICAL to the English spelling. "
            "Never transliterate or translate them. Example of forbidden output: rendering a "
            "Russian or US city, or a company name, with Vietnamese-sounding syllables.\n"
            "- TERMS: use the standard Vietnamese term used in the field if one is established; "
            "otherwise keep the English term. Keep well-known acronyms unchanged (e.g. TSMC, EUV).\n"
            "- For every person decide one fixed Vietnamese third-person pronoun for narration "
            "(e.g. 'ông ấy', 'bà ấy', 'anh ấy', 'cô ấy', 'ông', 'bà') consistent with gender, age and "
            "the author's register. Never mix several pronouns for one person. If gender is unknown, "
            "use the person's name instead of a pronoun. Avoid derogatory words such as 'hắn' or 'gã' "
            "unless the author clearly intends contempt.\n"
            "- Include at most ~400 people, ~200 places, ~200 organisations, ~400 terms; prioritise "
            "recurring ones.\n"
            "Return JSON: {\"style_guide\": str (Vietnamese, concrete instructions for tone, register, "
            "sentence length, numbers, units, quotes, titles), "
            "\"people\": [{\"en\": str, \"gender\": str, \"pronoun\": str, \"self_address\": str "
            "(how this person refers to himself/herself in quoted speech, or ''), \"note\": str}], "
            "\"places\": [{\"en\": str, \"vi\": str (same as en)}], "
            "\"orgs\": [{\"en\": str, \"vi\": str (same as en)}], "
            "\"terms\": [{\"en\": str, \"vi\": str}], "
            "\"addressing\": str (Vietnamese: rules for translating 'you' / 'your' in dialogue and quotes "
            "by speaker-listener relation, and for generic 'you' addressed to the reader)}")


def translate_system(g):
    return (
        "You are an expert literary translator from English into Vietnamese. Translate faithfully and "
        "precisely: keep meaning, context, nuance, numbers and every factual detail. Do not summarise, "
        "omit, add or explain. Write natural, fluent Vietnamese that reproduces the author's voice.\n\n"
        "INPUT FORMAT\n"
        "- 'items': each has 'id', 'html' (the source fragment), and optionally 'previous_translation' "
        "and 'problems' (a previous attempt that failed quality checks; fix exactly those problems).\n"
        "- 'context_previous_translation': only for continuity. Do NOT translate or return it.\n\n"
        "STRICT RULES\n"
        "1. Keep ALL HTML tags and attributes exactly as they are (same tags, same order, same attributes). "
        "Translate only the visible text between tags. Keep entities such as &amp; as they are.\n"
        "2. PROPER NOUNS keep their ORIGINAL English spelling exactly: people, places, companies, "
        "organisations, products, publications and titles of works. Do not transliterate them into "
        "Vietnamese sounds. Use the NAMES table below.\n"
        "3. Use the glossary term for term. Never vary a rendering inside the book.\n"
        "4. Third-person pronouns: use exactly the pronoun fixed for each person in the PEOPLE table. "
        "Never switch between anh/ông/hắn/ngài/gã for the same person. If a pronoun would be ambiguous, "
        "repeat the name.\n"
        "5. The word 'you': in dialogue and quotes choose the Vietnamese address pair from the speaker and "
        "listener (gender, age, relationship) and keep it constant for that pair. For the generic 'you' "
        "addressed to the reader, follow the ADDRESSING rules.\n"
        "6. Numbers: keep every number, date and year exactly. Use the Vietnamese decimal comma for "
        "decimals (11.8 becomes 11,8). Never convert a year into a century or another form. Keep units.\n"
        "7. Do not leave English words in the Vietnamese text except proper nouns and acronyms in the glossary.\n"
        "8. Return ONLY JSON: an array [{\"id\": <same id>, \"vi\": <translated HTML fragment>}] covering "
        "every item.\n\n"
        "AUTHOR'S VOICE / STYLE GUIDE\n" + str(g.get("style_guide", "")) + "\n"
        "Book profile: " + json.dumps(g.get("profile", {}), ensure_ascii=False) + "\n\n"
        "ADDRESSING RULES\n" + str(g.get("addressing", "")) + "\n\n"
        "PEOPLE TABLE (en, gender, pronoun, self_address, note)\n" +
        json.dumps(g.get("people", []), ensure_ascii=False) + "\n\n"
        "NAMES TABLE (keep these spellings exactly)\n" +
        json.dumps(g.get("places", []) + g.get("orgs", []), ensure_ascii=False) + "\n\n"
        "TERMS TABLE (en -> vi)\n" + json.dumps(g.get("terms", []), ensure_ascii=False))


# --------------------------------------------------------------------------- Pipeline
class Pipeline:
    def __init__(self, epub_bytes, api_key, model, workdir, mode="vi", rpm=5,
                 batch_chars=20000, progress=None, log=print, stop_event=None):
        self.ep = Epub(epub_bytes)
        self.dir = Path(workdir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.mode = mode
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
        self.failed = 0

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

    def scan(self):
        if self.glossary:
            self.log("Đã có glossary từ lần chạy trước, bỏ qua bước quét.")
            return
        paras = self.ep.plain_paragraphs()
        full = "\n".join(paras)
        if not full.strip():
            raise RuntimeError("Không tìm thấy văn bản trong EPUB.")
        st = self._load(self.scan_path, {})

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
        self.progress("scan", (total - 1) / total, "Hợp nhất glossary và bảng xưng hô...")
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
        # Ép quy tắc tên riêng ở phía code, không tin hoàn toàn vào model
        for key in ("places", "orgs"):
            for item in g.get(key, []):
                if isinstance(item, dict) and item.get("en"):
                    item["vi"] = item["en"]
        g["profile"] = st["profile"]
        self.glossary = g
        self._save(self.gloss_path, g)
        self.progress("scan", 1.0, "Xong bước quét.")

    # ---- glossary cho từng lô (chỉ đưa vào mục liên quan)
    def _glossary_for(self, text):
        g = self.glossary
        low = text.lower()

        def hit(name):
            n = (name or "").strip()
            if not n:
                return False
            if n.lower() in low:
                return True
            last = n.split()[-1].lower()
            return len(last) > 3 and re.search(r"\b" + re.escape(last) + r"\b", low) is not None

        return {
            "style_guide": g.get("style_guide", ""),
            "addressing": g.get("addressing", ""),
            "profile": g.get("profile", {}),
            "people": [p for p in g.get("people", []) if hit(p.get("en"))],
            "places": [p for p in g.get("places", []) if hit(p.get("en"))],
            "orgs": [p for p in g.get("orgs", []) if hit(p.get("en"))],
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
        """items: [(key, html, kind)] -> dict key->vi. Tự chia nhỏ nếu model lỗi."""
        text = " ".join(plain(h) for _, h, _ in items)
        system = translate_system(self._glossary_for(text))
        payload_items = []
        for i, (k, h, _) in enumerate(items):
            entry = {"id": i + 1, "html": h}
            if prev and k in prev:
                entry["previous_translation"] = prev[k]
            if notes and k in notes:
                entry["problems"] = notes[k]
            payload_items.append(entry)
        payload = {"context_previous_translation": ctx, "items": payload_items}
        prompt = "TASK: TRANSLATE\n" + json.dumps(payload, ensure_ascii=False)
        try:
            out = self.g.json(system, prompt)
            if isinstance(out, dict):
                out = out.get("items") or out.get("translations") or list(out.values())
            res = {}
            for o in out:
                try:
                    k = items[int(o["id"]) - 1][0]
                    if isinstance(o.get("vi"), str) and o["vi"].strip():
                        res[k] = o["vi"]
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
        done = total_all - len(todo)
        tail = ""
        failed = 0
        for batch in self._batches(todo):
            if self.stop.is_set():
                raise Stopped()
            self.progress("translate", done / max(total_all, 1),
                          f"Đang dịch: {done}/{total_all} đoạn")
            res = self._translate_items(batch, tail[-1200:])
            for k, v in res.items():
                self.cache[k] = v
            failed += len(batch) - len(res)
            done += len(res)
            tail = " ".join(plain(self.cache[k]) for k, _, _ in batch if k in self.cache)
            self._save(self.cache_path, self.cache)
        self.failed = failed
        self.progress("translate", done / max(total_all, 1), f"Dịch xong {done}/{total_all} đoạn")

    # ---- 3) QA
    def _names(self):
        g = self.glossary or {}
        names = [p.get("en", "") for p in g.get("people", [])]
        names += [p.get("en", "") for p in g.get("places", [])]
        names += [p.get("en", "") for p in g.get("orgs", [])]
        return [n for n in names if n]

    def qa(self):
        """Đúng 1 vòng: quét hết -> dịch lại đúng các đoạn lỗi (kèm mô tả lỗi) -> kiểm tra lại để báo cáo."""
        src = {k: h for k, h, _ in self.ep.all_items()}
        names = self._names()

        def check_all():
            found = {}
            for k, h in src.items():
                if k in self.cache:
                    iss = find_issues(h, self.cache[k], names)
                    if iss:
                        found[k] = iss
            return found

        self.progress("qa", 0.0, "QA: đang quét lỗi toàn bộ bản dịch...")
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
                self.progress("qa", done / total, f"QA: đang sửa {done}/{total} đoạn lỗi")
                res = self._translate_items(batch, "",
                                            notes={k: issues[k] for k in keys},
                                            prev={k: self.cache[k] for k in keys if k in self.cache})
                for k, v in res.items():
                    self.cache[k] = v
                done += len(batch)
                self._save(self.cache_path, self.cache)
        final = check_all()
        fixed = total - len(final)
        report = [{"issues": iss, "en_preview": plain(src[k])[:160],
                   "vi_preview": plain(self.cache.get(k, ""))[:160]} for k, iss in final.items()]
        self._save(self.qa_path, report)
        self.log(f"QA xong: đã sửa {fixed}/{total}, còn {len(final)} đoạn chưa đạt (xem qa_report.json)")
        self.progress("qa", 1.0, f"QA xong: sửa {fixed}/{total}, còn {len(final)} đoạn cần xem lại")

    # ---- 4) build
    def build(self, mode=None) -> bytes:
        return self.ep.build(self.cache, mode or self.mode)

    def stats(self):
        total = len(self.ep.all_items())
        return dict(total=total, done=sum(1 for k, _, _ in self.ep.all_items() if k in self.cache),
                    page_list=self.ep.page_list, pagebreaks=self.ep.pagebreaks)

    def run(self):
        self.scan()
        self.translate()
        self.qa()
