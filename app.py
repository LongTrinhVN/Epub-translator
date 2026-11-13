"""Giao diện web: streamlit run app.py  (chạy local hoặc deploy Streamlit Community Cloud)"""
import hashlib
import json
import threading
import time
from pathlib import Path

import streamlit as st

import core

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


def limits_for(model_id: str):
    m = (model_id or "").lower()
    for key, rpm, tpm, rpd, note in FREE_LIMITS:
        if key in m:
            return rpm, tpm, rpd, note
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

    def start(self, data, key, model, mode, rpm, batch, wd):
        self.stop = threading.Event()
        self.status, self.error = "running", ""

        def target():
            try:
                self.pipe = core.Pipeline(data, key, model, wd, mode, rpm, batch,
                                          self.progress, self.log, self.stop)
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

        self.thread = threading.Thread(target=target, daemon=True)
        self.thread.start()


st.title("📘 Dịch EPUB Anh → Việt (Gemini)")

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
        # đưa các model miễn phí đã biết lên đầu danh sách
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

    with st.expander("Bảng hạn mức model miễn phí"):
        st.markdown("| Model | RPM | RPD | Ghi chú |\n|---|---|---|---|\n" + "\n".join(
            f"| {k} | {r} | {d} | {n} |" for k, r, _, d, n in FREE_LIMITS))
        st.caption("Số liệu lấy từ ảnh chụp Google AI Studio. Kiểm tra lại trước khi dùng.")

up = st.file_uploader("Tải file EPUB lên", type=["epub"])
extra = st.file_uploader("(Tuỳ chọn) Tải lại file tiến độ cache.json để tiếp tục", type=["json"])

if up:
    data = up.getvalue()
    fid = hashlib.sha1(data).hexdigest()[:12]
    wd = WORK / fid
    wd.mkdir(parents=True, exist_ok=True)
    if extra is not None and not (wd / "cache.json").exists():
        (wd / "cache.json").write_bytes(extra.getvalue())
    jobs = get_jobs()
    job = jobs.setdefault(fid, Job())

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
    label = "Tiếp tục" if job.status in ("paused", "stopped", "error") else "Bắt đầu dịch"
    b1, b2 = st.columns(2)
    if b1.button(label, disabled=running or not (api_key and model), type="primary"):
        job.start(data, api_key, model, mode, rpm, batch, wd)
        st.rerun()
    if b2.button("Dừng", disabled=not running):
        job.stop.set()

    if job.status != "idle":
        st.progress(min(max(job.frac, 0.0), 1.0), text=f"[{job.stage or '...'}] {job.msg}")
        if job.status == "done":
            st.success("Hoàn tất.")
        elif job.status in ("paused", "error"):
            st.warning(job.error)
        elif job.status == "stopped":
            st.info("Đã dừng. Tiến độ đã lưu.")
        with st.expander("Nhật ký"):
            st.text("\n".join(job.logs[-40:]))

    cache_p = wd / "cache.json"
    gloss_p = wd / "glossary.json"
    total = len(probe.all_items())
    if cache_p.exists():
        cache = json.loads(cache_p.read_text(encoding="utf-8"))
        done = sum(1 for k, _, _ in probe.all_items() if k in cache)
        st.write(f"Đã dịch {done}/{total} đoạn.")
        if not running:
            out = probe.build(cache, mode)
            name = Path(up.name).stem + (".vi.epub" if mode == "vi" else ".bilingual.epub")
            st.download_button("⬇️ Tải EPUB" + ("" if done == total
                                                else " (một phần, đoạn chưa dịch còn tiếng Anh)"),
                               out, file_name=name, mime="application/epub+zip")
            st.download_button("⬇️ Tải file tiến độ (cache.json)", cache_p.read_bytes(),
                               file_name="cache.json", mime="application/json")
    if gloss_p.exists() and not running:
        st.download_button("⬇️ Tải glossary.json (nhân vật, xưng hô, thuật ngữ)",
                           gloss_p.read_bytes(), file_name="glossary.json", mime="application/json")

    if job.status == "running":
        time.sleep(2)
        st.rerun()
else:
    st.info("Nhập API key ở thanh bên, chọn model, rồi tải EPUB lên.")
