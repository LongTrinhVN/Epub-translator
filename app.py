"""Giao diện web: streamlit run app.py  (chạy local hoặc deploy Streamlit Community Cloud)

Nhận EPUB hoặc PDF (có lớp chữ), xuất EPUB và/hoặc PDF.

Mỗi phiên làm việc có một mã ngẫu nhiên riêng (nằm trong đường link, tham số ?s=...) và một thư mục
riêng work/<mã>/<sách>/. Người khác không dùng chung dữ liệu, kể cả khi tải đúng cùng một file EPUB.
Mở lại đúng đường link đó để nối lại phiên (kể cả sau khi đóng trình duyệt).
"""
import hashlib
import json
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

import streamlit as st

import core
import ebook_ui
import mailer

try:
    import docs_io
    DOCS_ERR = ""
except Exception as _e:  # thiếu pymupdf: vẫn dùng được EPUB
    docs_io, DOCS_ERR = None, str(_e)

st.set_page_config(page_title="Dịch EPUB Anh → Việt", page_icon="📘", layout="centered")
WORK = Path("work")

# Hạn mức gói miễn phí theo ảnh chụp trong Google AI Studio (có thể thay đổi).
# Khoá là chuỗi con của tên model, thứ tự quan trọng: chuỗi cụ thể đứng trước.
# (RPM yêu cầu/phút, TPM token/phút, RPD yêu cầu/ngày, ghi chú)
FREE_LIMITS = [
    ("3.1-flash-lite", 15, 250_000, 500, "Khuyến nghị để dịch hàng loạt"),
    ("3.5-flash-lite", 15, 250_000, 500, "Dịch hàng loạt, phương án thay thế"),
    ("3.8-flash", 5, 250_000, 20, "Chất lượng cao, hợp để quét nhân vật/thuật ngữ"),
    ("3.6-flash", 5, 250_000, 20, "Chất lượng cao, RPD thấp"),
    ("4-hydrogen", 5, 250_000, 20, "Chưa rõ chất lượng, RPD thấp"),
    ("3-flash", 5, 250_000, 20, "Chất lượng cao, RPD thấp"),
    ("2.5-flash-lite", 10, 250_000, 20, "Sắp bị ngừng hỗ trợ, không nên dùng"),
]
DEFAULT_RPM = 12
PDF_SIZES = {"Điện thoại và tablet (110 × 176 mm)": (110, 176), "Tablet lớn (A5, 148 × 210 mm)": (148, 210)}
SID_RE = re.compile(r"^[0-9a-f]{32}$")


def limits_for(model_id: str):
    m = (model_id or "").lower()
    for key, rpm, tpm, rpd, note in FREE_LIMITS:
        if key in m:
            return rpm, tpm, rpd, note
    return None


def mail_config():
    """Cấu hình gửi mail từ Streamlit Secrets; None nếu chưa đặt (app chạy như không có mail)."""
    try:
        cfg = {k: str(st.secrets[k]) for k in ("SMTP_USER", "SMTP_APP_PASSWORD")}
        for k in ("ADMIN_EMAIL", "APP_URL"):
            cfg[k] = str(st.secrets.get(k, ""))
        return cfg
    except Exception:  # noqa: không có secrets.toml hoặc thiếu khoá
        return None


@st.cache_resource
def get_jobs():
    return {}


class Job:
    def __init__(self):
        self.status = "idle"   # idle | running | done | paused | error | stopped
        self.stage, self.frac, self.msg = "", 0.0, ""
        self.logs, self.error = [], ""
        self.stop = threading.Event()
        self.thread = None
        self.pipe = None

    def log(self, s):
        self.logs.append(time.strftime("%H:%M:%S ") + s)
        self.logs = self.logs[-200:]

    def progress(self, stage, frac, msg):
        self.stage, self.frac, self.msg = stage, frac, msg

    def start(self, data, key, model, mode, rpm, batch, wd, polish=False, nhanvat=False, on_finish=None):
        self.stop = threading.Event()
        self.status, self.error = "running", ""

        def target():
            try:
                self.pipe = core.Pipeline(data, key, model, wd, mode, rpm, batch,
                                          self.progress, self.log, self.stop, polish=polish,
                                          nhanvat=nhanvat)
                self.pipe.run()
                self.status = "done"
            except core.QuotaExhausted as e:
                self.status = "paused"
                self.error = ("Hết hạn mức API (thường là hạn mức theo ngày của gói miễn phí). "
                              "Tiến độ đã được lưu, bấm Tiếp tục khi hạn mức được làm mới. "
                              f"Chi tiết: {e}")
            except core.Stopped:
                self.status = "stopped"
            except Exception as e:  # noqa
                self.status = "error"
                self.error = f"{type(e).__name__}: {e}"
            self.error = self.error.replace(key, "***")
            if on_finish:
                on_finish(self.status, self.error, self.log)

        self.thread = threading.Thread(target=target, daemon=True)
        self.thread.start()


def purge(sid: str):
    """Xoá toàn bộ dữ liệu của phiên: thư mục work/<sid>/ và các job trong bộ nhớ."""
    jobs = get_jobs()
    for k in [k for k in jobs if k[0] == sid]:
        jobs[k].stop.set()
        jobs.pop(k, None)
    shutil.rmtree(WORK / sid, ignore_errors=True)
    st.session_state["purged"] = True


# ---- mã phiên riêng, nằm trong đường link
sid = st.query_params.get("s", "")
if not SID_RE.match(sid or ""):
    sid = uuid.uuid4().hex
    st.query_params["s"] = sid

st.title("📘 Dịch EPUB Anh → Việt (Gemini)")
st.caption("Dữ liệu của bạn nằm trong phiên riêng gắn với đường link này. Hãy lưu (bookmark) đúng link "
           "đang mở để nối lại sau. Không gửi link này cho người khác.")

if st.session_state.pop("purged", False):
    st.success("Đã xoá toàn bộ dữ liệu của phiên này trên máy chủ (bản dịch, glossary, tiến độ, nhật ký).")

with st.sidebar:
    st.header("Cài đặt")
    api_key = st.text_input("Gemini API key", type="password",
                            help="Lấy tại Google AI Studio. Key chỉ nằm trong bộ nhớ phiên làm việc, không được lưu lại.")
    if st.button("Tải danh sách model") and api_key:
        try:
            st.session_state["models"] = core.list_gemini_models(api_key)
        except Exception as e:  # noqa
            st.error(f"Không lấy được danh sách model: {e}")
    models = st.session_state.get("models", [])
    if models:
        known = [m for m in models if limits_for(m)]
        other = [m for m in models if not limits_for(m)]
        model = st.selectbox("Model", known + other)
    else:
        model = st.text_input("Model", value="gemini-3.1-flash-lite",
                              help="Bấm 'Tải danh sách model' để chọn từ danh sách thật của API.")

    lim = limits_for(model)
    if lim:
        l_rpm, l_tpm, l_rpd, note = lim
        st.caption(f"Hạn mức gói miễn phí: {l_rpm} RPM · {l_tpm // 1000}K TPM · {l_rpd} RPD. {note}")
        rpm_default = max(1, min(DEFAULT_RPM, l_rpm - 3))
    else:
        st.caption("Chưa có hạn mức cho model này trong bảng. Đặt RPM thấp (5) để an toàn.")
        rpm_default = 5

    mode_label = st.radio("Đầu ra", ["Chỉ tiếng Việt", "Song ngữ (đoạn Anh, rồi đoạn Việt)"])
    mode = "vi" if mode_label.startswith("Chỉ") else "bi"
    rpm = st.slider("Số yêu cầu mỗi phút (RPM)", 1, 60, rpm_default,
                    help="Đặt thấp hơn hạn mức RPM của model.")
    batch = st.slider("Kích thước mỗi lô (ký tự)", 5000, 40000, 20000, 1000,
                      help="Lô lớn = ít yêu cầu hơn nhưng dễ lỗi JSON hơn.")
    auto_purge = st.checkbox("Tự xoá dữ liệu trên máy chủ sau khi tải file (chỉ khi đã dịch 100%)",
                             value=False,
                             help="Tắt thì bạn vẫn tiếp tục được sau này. Bật thì sau khi bấm tải EPUB hoàn chỉnh, "
                                  "mọi dữ liệu của phiên bị xoá.")

    polish = st.checkbox("Biên tập văn phong (mượt và tự nhiên hơn)", value=True,
                         help="Thêm một lượt viết lại sau khi dịch để câu văn mượt, đúng nhịp và năng lượng của tác giả. "
                              "Tốn thêm khoảng một lượt yêu cầu cho mỗi lô, nên chậm hơn và dùng nhiều hạn mức hơn.")

    nhanvat = st.checkbox("Nhân vật: thêm thông tin nhân vật và từ viết tắt vào EPUB", value=False,
                          help="Sau khi dịch, trích danh sách nhân vật (vai trò) và từ viết tắt (nghĩa đầy đủ) rồi "
                               "nhúng vào chính file EPUB. Plugin KOReader \"Nhân vật\" trên Kindle đọc được, "
                               "bạn chỉ cần bôi đen tên và bấm Nhân vật, không cần wifi hay quét lại. "
                               "Tốn thêm khoảng một yêu cầu cho mỗi 30.000 ký tự của sách.")

    out_fmt = st.radio("Định dạng xuất", ["EPUB", "PDF", "EPUB + PDF"],
                       help="PDF được dựng từ bản dịch hoàn chỉnh, khổ nhỏ để đọc trên điện thoại và tablet.")
    pdf_pages, pdf_size_label = True, list(PDF_SIZES)[0]
    if out_fmt != "EPUB":
        pdf_pages = st.checkbox("PDF: hiện số trang in gốc ⟨123⟩ ở lề", value=True,
                                help="Chỉ có tác dụng khi file có mốc trang in (page-list).")
        pdf_size_label = st.selectbox("PDF: khổ trang", list(PDF_SIZES))

    with st.expander("Bảng hạn mức model miễn phí"):
        st.markdown("| Model | RPM | RPD | Ghi chú |\n|---|---|---|---|\n" + "\n".join(
            f"| {k} | {r} | {d} | {n} |" for k, r, _, d, n in FREE_LIMITS))
        st.caption("Số liệu lấy từ ảnh chụp Google AI Studio. Kiểm tra lại trước khi dùng.")

tab_tr, tab_eb = st.tabs(["🌐 Dịch sách", "📚 Làm Ebook"])
# vẽ tab Làm Ebook trước: phần dịch bên dưới có st.stop()/st.rerun()
with tab_eb:
    ebook_ui.render()

with tab_tr:
    mail_cfg = mail_config()
    email = ""
    if mail_cfg:
        email = st.text_input("Email nhận bản dịch", placeholder="ban@gmail.com",
                              help="Dịch xong app tự gửi file về đây. Bấm Bắt đầu dịch rồi có thể đóng trang.").strip()
        st.caption("Email và tên file được ghi nhận để thống kê sử dụng.")
        if email and not mailer.valid_email(email):
            st.error("Email chưa đúng.")

    up = st.file_uploader("Tải file EPUB hoặc PDF lên", type=["epub", "pdf"])
    c_up, g_up = st.columns(2)
    extra = c_up.file_uploader("(Tuỳ chọn) cache.json để tiếp tục", type=["json"])
    extra_g = g_up.file_uploader("(Tuỳ chọn) glossary.json để tiếp tục", type=["json"])

    if up:
        raw = up.getvalue()
        fid = hashlib.sha1(raw).hexdigest()[:12]
        wd = WORK / sid / fid          # thư mục riêng của phiên, không dùng chung với ai
        wd.mkdir(parents=True, exist_ok=True)
        is_pdf = up.name.lower().endswith(".pdf") or raw[:5] == b"%PDF-"
        convert_rep = None
        if is_pdf:
            if docs_io is None:
                st.error(f"Chưa cài được thư viện đọc PDF (pymupdf): {DOCS_ERR}")
                st.stop()
            src_p, rep_p = wd / "source.epub", wd / "convert_report.json"
            if not src_p.exists():
                with st.spinner("Đang chuyển PDF sang EPUB (tách chữ, tiêu đề, bảng, hình, mục lục, số trang)..."):
                    try:
                        epub_bytes, rep = docs_io.pdf_to_epub(raw, fallback_title=Path(up.name).stem.replace("_", " "))
                    except Exception as e:  # noqa
                        st.error(f"Không chuyển được PDF: {e}")
                        st.stop()
                src_p.write_bytes(epub_bytes)
                rep_p.write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
            data = src_p.read_bytes()
            convert_rep = json.loads(rep_p.read_text(encoding="utf-8"))
        else:
            data = raw
        for upl, fname in ((extra, "cache.json"), (extra_g, "glossary.json")):
            if upl is not None and not (wd / fname).exists():
                try:
                    json.loads(upl.getvalue())
                    (wd / fname).write_bytes(upl.getvalue())
                except Exception:
                    st.error(f"{fname} không phải JSON hợp lệ, đã bỏ qua.")
        jobs = get_jobs()
        job = jobs.setdefault((sid, fid), Job())

        if convert_rep:
            with st.expander("Kết quả chuyển PDF sang EPUB", expanded=True):
                r = convert_rep
                st.write(f"{r['pages']} trang → {r['chapters']} chương, {r['toc_entries']} mục lục từ PDF, "
                         f"{r['tables']} bảng, {r['images']} hình, {r['formulas']} công thức và {r['figures']} biểu đồ "
                         f"(công thức và biểu đồ giữ dạng ảnh, không dịch). Số trang in: {r['page_labels']}.")
                for w in r.get("warnings", []):
                    st.warning(w)
                st.caption("Chuyển đổi từ PDF luôn có sai số (đặc biệt bảng, công thức, ghi chú cuối trang, bố cục nhiều "
                           "cột). Nên mở thử EPUB gốc đã chuyển trước khi dịch cả cuốn.")
                st.download_button("⬇️ Tải EPUB chuyển từ PDF (chưa dịch)", data,
                                   file_name=Path(up.name).stem + ".epub", mime="application/epub+zip")
        try:
            probe = core.Epub(data)
            c1, c2, c3 = st.columns(3)
            c1.metric("Đoạn cần dịch", len(probe.all_items()))
            c2.metric("Mốc trang in", probe.pagebreaks)
            c3.metric("Có page-list", "Có" if probe.page_list else "Không")
            if probe.page_list or probe.pagebreaks:
                st.caption("Mốc trang in và page-list được giữ nguyên trong bản dịch. App đọc sách có hiển thị "
                           "số trang thật hay không tuỳ vào app đọc sách.")
            else:
                st.caption("File này không có mốc trang in, nên không thể hiển thị số trang thật.")
        except Exception as e:  # noqa
            st.error(f"Không đọc được EPUB: {e}")
            st.stop()

        running = job.status == "running"
        label = "Tiếp tục" if job.status in ("paused", "stopped", "error") or (wd / "cache.json").exists() \
            else "Bắt đầu dịch"
        b1, b2 = st.columns(2)
        if b1.button(label, disabled=running or not (api_key and model)
                     or bool(mail_cfg and not mailer.valid_email(email)), type="primary"):
            on_finish = None
            if mail_cfg:
                info = {"sid": sid, "email": email, "name": up.name, "stem": Path(up.name).stem, "model": model,
                        "mode": mode, "nhanvat": nhanvat, "out_fmt": out_fmt, "pdf_pages": pdf_pages,
                        "pdf_mm": PDF_SIZES[pdf_size_label]}

                def on_finish(status, error, log, info=info, cfg=mail_cfg, data=data, wd=wd):
                    mailer.notify(cfg, {**info, "status": status, "error": error}, data, wd, log)

            job.start(data, api_key, model, mode, rpm, batch, wd, polish, nhanvat, on_finish)
            st.rerun()
        if b2.button("Dừng", disabled=not running):
            job.stop.set()

        if job.status != "idle":
            st.progress(min(max(job.frac, 0.0), 1.0), text=f"[{job.stage or '...'}] {job.msg}")
            if job.status == "done":
                st.success("Hoàn tất.")
                if mail_cfg:
                    st.caption("Mail được gửi ngay sau đó, xem Nhật ký nếu chưa thấy (kiểm tra cả mục Spam).")
            elif job.status in ("paused", "error"):
                st.warning(job.error)
            elif job.status == "stopped":
                st.info("Đã dừng. Tiến độ đã lưu.")
            with st.expander("Nhật ký"):
                st.text("\n".join(job.logs[-40:]))

        cache_p = wd / "cache.json"
        gloss_p = wd / "glossary.json"
        qa_p = wd / "qa_report.json"
        total = len(probe.all_items())
        nv_data = None
        if nhanvat and (wd / "nhanvat_data.json").exists():
            try:
                nv_data = json.loads((wd / "nhanvat_data.json").read_text(encoding="utf-8"))
                if nv_data.get("total") and len(nv_data.get("chunks", [])) < nv_data["total"]:
                    st.caption(f"Nhân vật: mới trích {len(nv_data['chunks'])}/{nv_data['total']} phần, "
                               "bản tải về hiện chỉ có thông tin nhân vật của phần đã xong.")
            except Exception:  # noqa
                nv_data = None
        if cache_p.exists():
            cache = json.loads(cache_p.read_text(encoding="utf-8"))
            done = sum(1 for k, _, _ in probe.all_items() if k in cache)
            st.write(f"Đã dịch {done}/{total} đoạn.")
            if not running:
                stem = Path(up.name).stem
                suffix = ".vi" if mode == "vi" else ".bilingual"
                complete = done == total
                part = "" if complete else " (một phần, đoạn chưa dịch còn tiếng Anh)"
                want_epub = out_fmt in ("EPUB", "EPUB + PDF")
                want_pdf = out_fmt in ("PDF", "EPUB + PDF")
                auto = auto_purge and complete and out_fmt != "EPUB + PDF"
                if want_epub:
                    st.download_button(
                        "⬇️ Tải EPUB" + part, probe.build(cache, mode, nv_data), file_name=stem + suffix + ".epub",
                        mime="application/epub+zip",
                        on_click=(purge if (auto and out_fmt == "EPUB") else None),
                        args=((sid,) if (auto and out_fmt == "EPUB") else None))
                if want_pdf:
                    w_mm, h_mm = PDF_SIZES[pdf_size_label]
                    pdf_p = wd / f"out_{mode}_{int(pdf_pages)}_{w_mm}.pdf"
                    fresh = pdf_p.exists() and pdf_p.stat().st_mtime >= cache_p.stat().st_mtime
                    if not fresh:
                        if st.button("📄 Tạo PDF (vài chục giây đến vài phút)"):
                            with st.spinner("Đang dựng PDF..."):
                                try:
                                    pdf = docs_io.epub_to_pdf(probe.build(cache, mode), pdf_pages, (w_mm, h_mm))
                                    pdf_p.write_bytes(pdf)
                                except Exception as e:  # noqa
                                    st.error(f"Không tạo được PDF: {e}")
                                else:
                                    st.rerun()
                    else:
                        st.download_button(
                            "⬇️ Tải PDF" + part, pdf_p.read_bytes(), file_name=stem + suffix + ".pdf",
                            mime="application/pdf",
                            on_click=(purge if (auto and out_fmt == "PDF") else None),
                            args=((sid,) if (auto and out_fmt == "PDF") else None))
                if auto_purge and out_fmt == "EPUB + PDF":
                    st.caption("Tự xoá dữ liệu chỉ hoạt động khi chọn một định dạng xuất. Với EPUB + PDF, hãy tải cả "
                               "hai rồi bấm nút xoá ở cuối trang.")
                st.download_button("⬇️ Tải file tiến độ (cache.json)", cache_p.read_bytes(),
                                   file_name="cache.json", mime="application/json")
        if gloss_p.exists() and not running:
            st.download_button("⬇️ Tải glossary.json (nhân vật, xưng hô, thuật ngữ)",
                               gloss_p.read_bytes(), file_name="glossary.json", mime="application/json")
        if qa_p.exists() and not running:
            st.download_button("⬇️ Tải qa_report.json (các đoạn nên xem lại)",
                               qa_p.read_bytes(), file_name="qa_report.json", mime="application/json")

        if job.status == "running" or (job.thread and job.thread.is_alive()):
            time.sleep(2)
            st.rerun()

    busy = any(j.status == "running" for k, j in get_jobs().items() if k[0] == sid)
    if busy:
        pass  # đang chạy: không cho xoá
    elif (WORK / sid).exists():
        st.divider()
        st.subheader("Xoá dữ liệu")
        st.caption("Xoá vĩnh viễn bản dịch, glossary, tiến độ và nhật ký của phiên này trên máy chủ. "
                   "Sau khi xoá không thể tiếp tục. Hãy tải về những gì bạn cần trước.")
        sure = st.checkbox("Tôi đã tải về những gì cần giữ và muốn xoá hết")
        st.button("🗑️ Xoá toàn bộ dữ liệu của phiên này", disabled=not sure,
                  on_click=purge, args=(sid,))

    if not up:
        st.info("Nhập API key ở thanh bên, chọn model, rồi tải EPUB hoặc PDF lên.")
