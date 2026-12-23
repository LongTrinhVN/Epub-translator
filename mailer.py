"""Gửi bản dịch và thống kê qua Gmail.

Cấu hình trong Streamlit Secrets (không đưa vào code/repo):
    SMTP_USER = "gmail gửi đi"
    SMTP_APP_PASSWORD = "mật khẩu ứng dụng 16 ký tự"
    ADMIN_EMAIL = "mail nhận thống kê"
    # APP_URL = "https://...streamlit.app/"   (tuỳ chọn)
"""
import json
import re
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import core

APP_URL = "https://epub-translator-english2vietnamese.streamlit.app/"
# Gmail giới hạn 25 MB, file đính kèm còn phình ra khi mã hoá nên chừa biên.
MAX_ATTACH = 18 * 1024 * 1024
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")
STATUS_VI = {"done": "Hoàn tất", "paused": "Hết hạn mức", "error": "Lỗi", "stopped": "Người dùng dừng"}


def valid_email(s: str) -> bool:
    return bool(EMAIL_RE.fullmatch(s or ""))


def send(cfg, to, subject, body, files=()):
    msg = EmailMessage()
    msg["From"], msg["To"] = cfg["SMTP_USER"], to
    msg["Subject"] = " ".join(subject.split())  # không cho xuống dòng trong tiêu đề
    msg.set_content(body)
    for name, data, subtype in files:
        msg.add_attachment(data, maintype="application", subtype=subtype, filename=" ".join(name.split()))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=120) as s:
        s.login(cfg["SMTP_USER"], cfg["SMTP_APP_PASSWORD"])
        s.send_message(msg)


def build_files(o, data, wd):
    """Dựng file theo định dạng người dùng chọn. Trả về (danh sách file, lỗi, đã dịch, tổng)."""
    book = core.Epub(data)
    items = book.all_items()
    cache_p = wd / "cache.json"
    cache = json.loads(cache_p.read_text(encoding="utf-8")) if cache_p.exists() else {}
    done = sum(1 for k, _, _ in items if k in cache)
    files, errors = [], []
    if o["status"] != "done":
        return files, errors, done, len(items)
    base = o["stem"] + (".vi" if o["mode"] == "vi" else ".bilingual")
    if o["out_fmt"] in ("EPUB", "EPUB + PDF"):
        try:
            nv_p = wd / "nhanvat_data.json"
            nv = json.loads(nv_p.read_text(encoding="utf-8")) if o["nhanvat"] and nv_p.exists() else None
            files.append((base + ".epub", book.build(cache, o["mode"], nv), "epub+zip"))
        except Exception as e:  # noqa
            errors.append(f"Không dựng được EPUB: {e}")
    if o["out_fmt"] in ("PDF", "EPUB + PDF"):
        try:
            import docs_io
            pdf = docs_io.epub_to_pdf(core.Epub(data).build(cache, o["mode"]), o["pdf_pages"], o["pdf_mm"])
            files.append((base + ".pdf", pdf, "pdf"))
        except Exception as e:  # noqa
            errors.append(f"Không tạo được PDF: {e}")
    return files, errors, done, len(items)


def notify(cfg, o, data, wd, log):
    """Gọi khi một lượt dịch kết thúc. o: thông tin lượt dịch (xem app.py)."""
    link = f"{cfg.get('APP_URL') or APP_URL}?s={o['sid']}"
    status, to = o["status"], o["email"]
    mail_result = "không gửi (người dùng tự dừng)"
    done = total = "?"
    try:
        files, errors, done, total = build_files(o, data, wd)
        if status != "stopped":
            lines = [f"Sách: {o['name']}", f"Trạng thái: {STATUS_VI[status]}. Đã dịch {done}/{total} đoạn.", ""]
            attach = files
            if sum(len(f[1]) for f in files) > MAX_ATTACH:
                attach = []
                errors.append("File quá lớn để đính kèm, hãy tải trên web.")
            if status == "paused":
                lines.append("Hết hạn mức Gemini. Khi hạn mức được làm mới, mở link, tải lại đúng file sách, "
                             "nhập API key rồi bấm Tiếp tục.")
            elif status == "error":
                lines.append(f"Lỗi: {o['error']}")
                lines.append("Mở link, tải lại đúng file sách, nhập API key rồi bấm Tiếp tục.")
            elif done != total:
                lines.append("Một số đoạn chưa dịch được nên còn tiếng Anh.")
            lines += errors
            lines += ["", f"Link phiên của bạn (không chia sẻ): {link}",
                      "Máy chủ miễn phí không lưu dữ liệu lâu dài, hãy tải về sớm."]
            send(cfg, to, f"[Dịch sách] {STATUS_VI[status]}: {o['name']}", "\n".join(lines), attach)
            mail_result = f"đã gửi ({len(attach)} file)"
            log(f"Đã gửi mail tới {to}.")
    except Exception as e:  # noqa
        mail_result = f"lỗi: {type(e).__name__}: {e}"
        log(f"Không gửi được mail: {type(e).__name__}: {e}")

    admin = (cfg.get("ADMIN_EMAIL") or "").strip()
    if not admin or admin.lower() == to.lower():
        return
    now = datetime.now(timezone(timedelta(hours=7))).strftime("%Y-%m-%d %H:%M")
    body = "\n".join([
        f"Thời gian (giờ VN): {now}", f"Người dùng: {to}", f"File: {o['name']}", f"Model: {o['model']}",
        f"Định dạng: {o['out_fmt']}", f"Đã dịch: {done}/{total} đoạn", f"Trạng thái: {STATUS_VI[status]}",
        f"Mail cho người dùng: {mail_result}"] + ([f"Lỗi: {o['error']}"] if o["error"] else []))
    try:
        send(cfg, admin, f"[Thống kê] {to}: {STATUS_VI[status]}", body)
    except Exception as e:  # noqa
        log(f"Không gửi được thống kê: {type(e).__name__}")
