"""Giao diện tab "Làm Ebook"."""
import hashlib
from pathlib import Path

import streamlit as st


def render():
    st.caption("Biến PDF có lớp chữ hoặc EPUB thành EPUB gọn gàng: bìa vừa màn hình, mục lục, chương, "
               "số trang in (nếu có), sửa lỗi font và bố cục. Không dịch, không sửa chính tả, không cần API key.")
    up = st.file_uploader("File PDF hoặc EPUB", type=["pdf", "epub"], key="eb_file")
    cover = st.file_uploader("(Tuỳ chọn) ảnh bìa JPG/PNG", type=["jpg", "jpeg", "png"], key="eb_cover")
    title = st.text_input("(Tuỳ chọn) tên sách", key="eb_title").strip()
    if not up:
        st.session_state.pop("eb_result", None)
        return
    data, cov = up.getvalue(), cover.getvalue() if cover else None
    sig = hashlib.sha1(b"\0".join([data, cov or b"", title.encode()])).hexdigest()
    if st.button("📚 Làm Ebook", type="primary", key="eb_go"):
        try:
            import ebook
            with st.spinner("Đang xử lý..."):
                st.session_state["eb_result"] = (sig, *ebook.make_ebook(data, up.name, cov, title or None))
        except Exception as e:  # noqa
            st.session_state.pop("eb_result", None)
            st.error(f"Không xử lý được: {e}")
    res = st.session_state.get("eb_result")
    if not res or res[0] != sig:
        return
    _, out, r = res
    st.success(f"Xong. Nguồn: {r['source']}.")
    st.write(f"- Bìa: {r['cover'] or 'không có'}\n- Mục lục: {r['toc']} mục\n- Mốc số trang: {r['pages_shown']}\n"
             f"- Đã bỏ {r['fonts_removed']} font nhúng, sửa {r['text_fixed']} đoạn chữ lỗi mã")
    if r.get("pages_are_pdf_order"):
        st.info("Số trang đang theo thứ tự trang của file PDF, có thể lệch so với số in trên giấy.")
    for w in r["warnings"]:
        st.warning(w)
    if r["errors"]:
        st.error("Tự kiểm tra còn thấy lỗi:\n\n" + "\n".join(f"- {e}" for e in r["errors"][:10]))
    else:
        st.caption("Tự kiểm tra cấu trúc và link: không thấy lỗi. Vẫn nên mở thử trên máy đọc của bạn.")
    st.download_button("⬇️ Tải EPUB", out, file_name=Path(up.name).stem + ".ebook.epub",
                       mime="application/epub+zip", key="eb_dl")
