"""
Lõi dịch EPUB Anh -> Việt bằng Gemini.

Quy trình:
  1) scan      : đọc toàn sách -> hồ sơ văn phong + danh sách nhân vật (giới tính, cách xưng hô)
                 + bảng thuật ngữ -> hợp nhất thành glossary.json
  2) translate : dịch từng lô đoạn văn theo glossary, có "ngữ cảnh" là đoạn đã dịch liền trước,
                 lưu cache sau mỗi lô (có thể dừng/tiếp tục)
  3) build     : ghép lại EPUB mới (giữ nguyên ảnh, CSS, mục lục, mốc trang in)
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
from urllib.parse import unquote

from bs4 import BeautifulSoup, NavigableString

BLOCK_TAGS = ["p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote",
              "figcaption", "dt", "dd", "td", "th", "caption", "div"]
XHTML_WRAP = ('<root xmlns="http://www.w3.org/1999/xhtml" '
              'xmlns:epub="http://www.idpf.org/2007/ops">{}</root>')
ROMAN_OR_NUM = re.compile(r"^[\sivxlcdmIVXLCDM\d\W]{0,8}$")


class QuotaExhausted(Exception):
    """Hết hạn mức (thường là hạn mức theo ngày của gói free)."""


class BadOutput(ValueError):
    """Model trả về JSON hỏng/trống/bị chặn."""


class Stopped(Exception):
    """Người dùng bấm dừng."""


# --------------------------------------------------------------------------- Gemini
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


class Gemini:
    def __init__(self, api_key, model, rpm=5, log=print, stop_event=None):
        from google import genai
        self.client = genai.Client(api_key=api_key)
        self.model = model
        self.min_gap = 60.0 / max(rpm, 1)
        self.last = 0.0
        self.log = log
        self.stop = stop_event or threading.Event()

    def json(self, system, prompt, temperature=0.3, retries=7):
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
                    d = min(15 * 2 ** attempt, 180)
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

    # văn bản thuần theo thứ tự đọc (để quét)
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
        """mode: 'vi' (chỉ tiếng Việt) hoặc 'bi' (đoạn Anh rồi đoạn Việt)."""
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
                    plain = re.sub(r"<[^>]+>", "", vi)
                    new_nodes = [BeautifulSoup("<x/>", "xml").new_string(plain)]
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
            "\"role\": str (short), \"aliases\": [str]}], \"orgs\": [{\"en\": str, \"note\": str}], "
            "\"terms\": [{\"en\": str, \"note\": str (domain meaning in this book)}], "
            "\"places\": [str]}. Terms = specialised/technical vocabulary and recurring "
            "concepts. Skip common words.\n\nTEXT:\n" + text)


def consolidate_prompt(profile, extracted):
    return ("TASK: CONSOLIDATE\nBook profile:\n" + json.dumps(profile, ensure_ascii=False) +
            "\n\nRaw entity lists extracted from consecutive parts of the book:\n" +
            json.dumps(extracted, ensure_ascii=False) +
            "\n\nMerge duplicates/aliases and decide ONE Vietnamese rendering for each. Rules:\n"
            "- Personal names: keep the original Latin spelling. Do not translate names.\n"
            "- Technical terms: use the standard Vietnamese term used in the field if one is "
            "established; otherwise keep the English term (optionally Vietnamese gloss in notes). "
            "Keep well-known acronyms (e.g. TSMC, EUV) unchanged.\n"
            "- For every person decide a fixed Vietnamese third-person pronoun for narration "
            "(e.g. 'ông ấy', 'bà ấy', 'anh ấy', 'cô ấy', 'ông', 'bà') consistent with gender, age "
            "and the author's register. Never mix several pronouns for one person. If gender is "
            "unknown, infer only when clear, else use the person's name instead of a pronoun.\n"
            "- Prefer repeating the name or a role noun over ambiguous pronouns when two people "
            "of the same gender appear close together.\n"
            "- Include at most ~250 people and ~300 terms/orgs, prioritising recurring ones.\n"
            "Return JSON: {\"style_guide\": str (Vietnamese, concrete instructions for tone, "
            "register, sentence length, how to handle numbers, units, quotes, titles), "
            "\"people\": [{\"en\": str, \"gender\": str, \"pronoun\": str, "
            "\"self_address\": str (how this person refers to himself/herself in quoted speech, "
            "or ''), \"note\": str}], "
            "\"terms\": [{\"en\": str, \"vi\": str}], "
            "\"addressing\": str (Vietnamese: rules for translating 'you' / 'your' in dialogue and "
            "quotes by speaker-listener relation, and for generic 'you' addressed to the reader)}")


def translate_system(glossary):
    g = glossary
    return (
        "You are an expert literary translator from English into Vietnamese. Translate faithfully "
        "and precisely, preserving meaning, context, nuance, numbers, and every factual detail; "
        "do not summarise, omit, add or explain. Write natural, fluent Vietnamese that reproduces "
        "the author's voice described below.\n\n"
        "STRICT RULES\n"
        "1. Each item is an HTML fragment. Keep ALL HTML tags and attributes exactly as they are "
        "(same tags, same order, same attributes, e.g. <a>, <span>, <i>, <sup>); translate only "
        "the visible text between tags. Keep entities such as &amp; as they are.\n"
        "2. Use the glossary term for term and name for name. Never vary a rendering.\n"
        "3. Third-person pronouns: use exactly the pronoun fixed for each person in the people "
        "table; never switch between anh/ông/hắn/ngài for the same person. If a pronoun would be "
        "ambiguous, repeat the name.\n"
        "4. The word 'you': in dialogue/quotes choose the Vietnamese address pair from the "
        "speaker and listener (gender, age, relationship) and keep it constant for that pair; "
        "for the generic 'you' addressed to the reader, follow the addressing rules.\n"
        "5. Terms of the field: use the standard Vietnamese term; do not coin new ones.\n"
        "6. 'context_previous_translation' is only for continuity: do NOT translate or return it.\n"
        "7. Return ONLY JSON: an array [{\"id\": <same id>, \"vi\": <translated HTML fragment>}] "
        "covering every item.\n\n"
        "AUTHOR'S VOICE / STYLE GUIDE\n" + str(g.get("style_guide", "")) + "\n" +
        "Book profile: " + json.dumps(g.get("profile", {}), ensure_ascii=False) + "\n\n"
        "ADDRESSING RULES\n" + str(g.get("addressing", "")) + "\n\n"
        "PEOPLE TABLE (en, gender, pronoun, self_address, note)\n" +
        json.dumps(g.get("people", []), ensure_ascii=False) + "\n\n"
        "GLOSSARY (en -> vi)\n" + json.dumps(g.get("terms", []), ensure_ascii=False))


# --------------------------------------------------------------------------- Pipeline
class Pipeline:
    def __init__(self, epub_bytes, api_key, model, workdir, mode="vi", rpm=5,
                 batch_chars=20000, progress=None, log=print, stop_event=None):
        from pathlib import Path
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
        self.cache = self._load(self.cache_path, {})
        self.glossary = self._load(self.gloss_path, None)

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
    def scan(self):
        if self.glossary:
            self.log("Đã có glossary từ lần chạy trước, bỏ qua bước quét.")
            return
        paras = self.ep.plain_paragraphs()
        full = "\n".join(paras)
        if not full.strip():
            raise RuntimeError("Không tìm thấy văn bản trong EPUB.")
        st = self._load(self.scan_path, {})

        # chia đoạn văn thành khối ~120k ký tự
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
            pts = [int(L * f) for f in (0.02, 0.25, 0.5, 0.75, 0.93)]
            sample = "\n\n---\n\n".join(full[s:s + 3500] for s in pts)
            st["profile"] = self.g.json(PROFILE_SYS, profile_prompt(sample))
            self._save(self.scan_path, st)
        st.setdefault("extracted", [])
        for i, ch in enumerate(chunks):
            if i < len(st["extracted"]):
                continue
            self.progress("scan", (i + 1) / total, f"Quét nhân vật và thuật ngữ ({i + 1}/{len(chunks)})...")
            try:
                st["extracted"].append(self.g.json(EXTRACT_SYS, extract_prompt(ch), temperature=0.1))
            except BadOutput:
                self.log(f"Khối {i + 1}: model trả JSON lỗi, bỏ qua khối này.")
                st["extracted"].append({})
            self._save(self.scan_path, st)
        self.progress("scan", (total - 1) / total, "Hợp nhất glossary và bảng xưng hô...")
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
        g["profile"] = st["profile"]
        self.glossary = g
        self._save(self.gloss_path, g)
        self.progress("scan", 1.0, "Xong bước quét.")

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

    def _translate_items(self, system, items, ctx):
        """items: [(key, html, kind)] -> dict key->vi. Tự chia nhỏ nếu model lỗi."""
        payload = {"context_previous_translation": ctx,
                   "items": [{"id": i + 1, "html": h} for i, (_, h, _) in enumerate(items)]}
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
            res = self._translate_items(system, items[:mid], ctx)
            res.update(self._translate_items(system, items[mid:], ctx))
            return res
        missing = [it for it in items if it[0] not in res]
        if missing and len(missing) < len(items):
            res.update(self._translate_items(system, missing, ctx))
        elif missing and len(items) > 1:
            mid = len(items) // 2
            res.update(self._translate_items(system, items[:mid], ctx))
            res.update(self._translate_items(system, items[mid:], ctx))
        return res

    def translate(self):
        system = translate_system(self.glossary)
        items = [it for it in self.ep.all_items() if it[0] not in self.cache]
        total_all = len(self.ep.all_items())
        done = total_all - len(items)
        tail = []
        failed = 0
        for batch in self._batches(items):
            if self.stop.is_set():
                raise Stopped()
            self.progress("translate", done / max(total_all, 1),
                          f"Đang dịch: {done}/{total_all} đoạn")
            res = self._translate_items(system, batch, tail[-3:])
            for k, v in res.items():
                self.cache[k] = v
            failed += len(batch) - len(res)
            done += len(res)
            tail = [re.sub(r"<[^>]+>", "", self.cache[k])[:400] for k, _, _ in batch if k in self.cache]
            self._save(self.cache_path, self.cache)
        self.failed = failed
        self.progress("translate", done / max(total_all, 1), f"Dịch xong {done}/{total_all} đoạn")

    # ---- 3) build
    def build(self, mode=None) -> bytes:
        return self.ep.build(self.cache, mode or self.mode)

    def stats(self):
        total = len(self.ep.all_items())
        return dict(total=total, done=sum(1 for k, _, _ in self.ep.all_items() if k in self.cache),
                    page_list=self.ep.page_list, pagebreaks=self.ep.pagebreaks)

    def run(self):
        self.scan()
        self.translate()
