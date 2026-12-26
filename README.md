# Dịch sách Anh → Việt bằng Gemini (EPUB và PDF)

👉 **Mở web để translate: [epub-translator-english2vietnamese.streamlit.app](https://epub-translator-english2vietnamese.streamlit.app/)**

Nhận **EPUB** hoặc **PDF có lớp chữ**, dịch bằng Gemini, xuất **EPUB** và/hoặc **PDF** (khổ điện thoại/tablet).

Điểm chính:
- Tự quét toàn sách để lập bảng nhân vật (giới tính, đại từ), quan hệ xưng hô, địa danh, thuật ngữ; dịch nhất quán theo bảng đó.
- Địa danh dùng tên Việt chuẩn (Hoa Kỳ, Châu Á, Úc...), tên người/công ty giữ nguyên; đơn vị Anh–Mỹ đổi sang hệ mét.
- Ký hiệu và viết tắt (R&D, AT&T, C++, ™...) được bảo vệ bằng code, không để model làm rơi.
- Giữ mốc trang in (page-list) để app đọc sách hiển thị số trang như bản in.
- Một vòng QA có kiểm tra số liệu, tên riêng, thuật ngữ, đại từ, xưng hô, ký hiệu, đơn vị, đoạn thiếu ý; bước biên tập văn phong tuỳ chọn.

---

## 1. Các file cần có trong repo

| File | Vai trò |
|---|---|
| `app.py` | Giao diện Streamlit |
| `core.py` | Quét, dịch, QA, dựng EPUB |
| `docs_io.py` | PDF → EPUB và EPUB → PDF |
| `ebook.py`, `ebook_ui.py` | Tab *Làm Ebook* |
| `mailer.py` | Gửi bản dịch về email và thống kê sử dụng |
| `geo_vi.json` | Bảng tên địa lý tiếng Việt (tự thêm dòng được) |
| `keep_terms.json` | Ký hiệu/viết tắt phải giữ nguyên (tự thêm được) |
| `requirements.txt` | Thư viện Python |
| `packages.txt` | Thư viện hệ thống cho WeasyPrint (xuất PDF) |
| `tests/test_nhanvat_embed.py` | Test phần trích nhân vật và nhúng vào EPUB (`python tests/test_nhanvat_embed.py`) |
| `.gitignore` | Không đưa thư mục `work/` lên GitHub |

Thiếu `packages.txt` thì app vẫn chạy, nhưng nút tạo PDF sẽ báo lỗi.

## 2. Tạo app trên Streamlit Community Cloud (miễn phí)

1. **Tạo repo GitHub.** Vào github.com → *New repository* → đặt tên (ví dụ `Epub-translator`) → chọn **Private** → *Create*.
2. **Đưa file lên.** Trong repo bấm *Add file → Upload files*, kéo đủ các file ở bảng trên (cả `geo_vi.json`, `keep_terms.json`, `packages.txt`) → *Commit changes*.
3. **Triển khai.** Vào https://share.streamlit.io → đăng nhập bằng GitHub (cấp quyền cho repo riêng tư nếu được hỏi) → *Create app* → *Deploy a public app from GitHub*:
   - Repository: repo vừa tạo; Branch: `main`; Main file path: `app.py`.
   - Đặt *App URL* dễ nhớ.
   - Bấm **Deploy** và chờ. Lần đầu lâu hơn vì cài PyMuPDF, WeasyPrint và các gói trong `packages.txt`.
4. **Giới hạn người xem.** Trên Streamlit Cloud: *Share* của app → chọn *Only specific people can view* → thêm email của bạn (và người bạn muốn cho dùng).
5. **Dùng.** Mở link trên điện thoại hoặc laptop, nhập Gemini API key ở thanh bên. Key chỉ nằm trong bộ nhớ phiên, không được lưu vào code hay file.

**Cập nhật code sau này:** sửa file trên GitHub (hoặc upload đè) → vào Streamlit Cloud → *Manage app* → *Reboot app*.

**API key:** lấy tại Google AI Studio. Không dán key vào chat, README hay code. Nếu lỡ lộ, xoá key đó trong AI Studio và tạo key mới.

### Gửi bản dịch qua email (tuỳ chọn)

1. Dùng một Gmail riêng để gửi: bật *Xác minh 2 bước*, rồi tạo *Mật khẩu ứng dụng* tại https://myaccount.google.com/apppasswords.
2. Streamlit Cloud → *Manage app* → *Settings* → *Secrets*, dán (giữ dấu nháy):

```
SMTP_USER = "gmail-gui-di@gmail.com"
SMTP_APP_PASSWORD = "16 ky tu"
ADMIN_EMAIL = "mail-nhan-thong-ke@gmail.com"
```

Không ghi các giá trị này vào code hay repo. Chưa đặt Secrets thì ô email không hiện. Gửi theo định dạng đã chọn; file lớn quá thì mail chỉ có link. Hết hạn mức hoặc lỗi thì gửi mail báo. App bị ngủ hoặc khởi động lại giữa chừng thì không có mail.

## 3. Chạy trên laptop (không bắt buộc)

```
pip install -r requirements.txt
streamlit run app.py
```

Mở http://localhost:8501. Muốn xuất PDF trên laptop cần cài thêm thư viện hệ thống của WeasyPrint (xem hướng dẫn cài đặt của WeasyPrint cho hệ điều hành của bạn; trên Windows cần GTK/Pango).

## 4. Cách dùng

1. Nhập API key, bấm *Tải danh sách model*, chọn model (mặc định `gemini-3.1-flash-lite` vì hạn mức ngày cao nhất ở gói miễn phí).
2. Chọn *Đầu ra* (chỉ tiếng Việt hoặc song ngữ), *Định dạng xuất* (EPUB, PDF hoặc cả hai), có bật *Biên tập văn phong* hay không.
3. Tải EPUB hoặc PDF lên.
   - **PDF** được chuyển sang EPUB trước. App hiện kết quả chuyển (số chương, bảng, hình, công thức, nguồn số trang). Bạn có thể tải EPUB đó về mở thử trước khi dịch.
4. Bấm *Bắt đầu dịch*. Có thể bấm *Dừng* và *Tiếp tục* bất cứ lúc nào; tiến độ lưu trong `cache.json`.
5. Khi xong, tải EPUB; với PDF thì bấm *Tạo PDF* rồi tải.
6. Tải thêm `glossary.json` và `qa_report.json` nếu muốn xem bảng thuật ngữ hoặc các đoạn QA còn nghi ngờ.

### Tuỳ chọn *Nhân vật* (đọc trên Kindle với KOReader)
Bật *Nhân vật: thêm thông tin nhân vật và từ viết tắt vào EPUB* trước khi bấm dịch. Sau khi dịch xong, app chạy thêm một bước trích từ bản gốc: mỗi nhân vật có tên riêng (vai trò, việc họ làm) và mỗi từ viết tắt (nghĩa đầy đủ theo sách, mô tả ngắn), theo từng phần của sách (khoảng 30.000 ký tự một yêu cầu, có thể dừng và tiếp tục). Kết quả nhúng vào chính file EPUB tải về dưới dạng file `nhanvat.json` (khai báo trong manifest của OPF), nên bạn chỉ gửi một file `.epub` sang Kindle.

Plugin [nhanvat.koplugin](https://github.com/LongTrinhVN/nhanvat.koplugin) (repo riêng, có hướng dẫn cài) đọc file này: chép thư mục plugin vào `koreader/plugins/` trên Kindle, mở sách, bôi đen tên hoặc từ viết tắt rồi bấm *Nhân vật*. Không cần wifi, không cần quét lại, và chỉ hiện những gì đã xuất hiện trước vị trí bạn đang đọc. Sách không có `nhanvat.json` vẫn dùng plugin như bình thường (quét bằng API hoặc tra trực tiếp).

Giới hạn đã biết: vị trí xuất hiện tính theo tỉ lệ ký tự của sách gốc, nên gần đúng chứ không chính xác từng trang; việc đọc file bên trong EPUB của plugin (thư viện zip của KOReader, dự phòng bằng lệnh `unzip`) chưa được kiểm chứng trên Kindle thật.

Dữ liệu trích nằm trong thư mục phiên (`nhanvat_data.json`), mất khi thư mục bị dọn; hãy tải EPUB về ngay khi xong.

### Dữ liệu và riêng tư
- Mỗi phiên có mã riêng nằm trong link (`?s=...`) và thư mục riêng trên máy chủ; người khác không thấy dữ liệu của bạn. Hãy bookmark đúng link đang mở để nối lại sau, và không gửi link đó cho ai.
- Thư mục trên Streamlit Cloud không lâu dài. Luôn tải `cache.json` và `glossary.json` về sau mỗi lần dịch.
- Nút *Xoá toàn bộ dữ liệu* xoá bản dịch, glossary, tiến độ và nhật ký của phiên. Có thể bật *Tự xoá* sau khi tải file (chỉ khi dịch 100% và chọn một định dạng xuất).

### Tab *Làm Ebook* (không cần API key)
Tải PDF có lớp chữ hoặc EPUB, nhận lại EPUB đã dọn: bìa co theo màn hình (tự lấy hoặc tải ảnh lên), mục lục và chương, page-list nếu file có mốc trang, bỏ font nhúng, sửa chữ dính và dấu tiếng Việt tổ hợp rời. Không dịch, không sửa chính tả, không OCR. App tự kiểm tra cấu trúc và link, không thay cho việc mở thử trên máy đọc.

## 5. Chuyển đổi định dạng: làm được gì, giới hạn gì

**PDF → EPUB** (cần PDF có lớp chữ, không phải bản scan):
- Dựng EPUB3 có mục lục (từ outline của PDF, nếu không có thì từ tiêu đề nhận diện được), page-list và mốc trang in.
- Số trang in lấy từ page labels của PDF; nếu không có thì từ số in ở chân trang; nếu cả hai không có thì dùng số thứ tự trang của file PDF (app cảnh báo).
- Bỏ đầu trang/chân trang lặp, nối đoạn bị ngắt giữa hai trang, bỏ gạch nối cuối dòng.
- Bảng có đường kẻ → `<table>` (dịch được); hình → ảnh; công thức và biểu đồ vector → ảnh (**không dịch được chữ trong ảnh**).
- Ghi chú cuối trang được tách thành đoạn ghi chú đặt cuối trang, chưa liên kết ngược với chỗ trích dẫn.
- Chuyển từ PDF luôn có sai số, nhất là bảng không kẻ đường, công thức phức tạp, bố cục nhiều cột lồng nhau. Bản scan cần OCR trước (công cụ này không có OCR).

**EPUB → PDF:** khổ nhỏ hợp điện thoại và tablet (110 × 176 mm, hoặc A5), có trang tiêu đề, mục lục kèm số trang, bookmark, ảnh, bảng và (tuỳ chọn) số trang in gốc ⟨123⟩ ở lề. PDF không tự chảy chữ theo màn hình như EPUB; nếu đọc trên điện thoại, EPUB vẫn thoải mái hơn.

**EPUB → EPUB:** giữ ảnh, CSS, mục lục, page-list; chỉ thay chữ.

Kiểm tra: EPUB sinh ra từ PDF thử đã qua EPUBCheck không lỗi.

## 6. Tuỳ chỉnh

- **`geo_vi.json`:** thêm `"English": "Tiếng Việt"` cho tên địa lý bạn muốn dùng. Tên không có trong bảng: model dùng tên Việt thông dụng nếu có, không thì giữ nguyên (ví dụ Hungary).
- **`keep_terms.json`:** thêm chuỗi vào mảng `keep` cho ký hiệu/viết tắt phải giữ nguyên. Các dạng như R&D, AT&T, C++, Intel® được tự nhận diện.
- Sau khi sửa hai file này nhớ đẩy lên GitHub và reboot app.

## 7. Hạn mức và chi phí

Gói miễn phí của Gemini có giới hạn yêu cầu mỗi phút và mỗi ngày (bảng trong app lấy từ ảnh chụp Google AI Studio, có thể đã đổi). Dịch cả cuốn có thể mất nhiều ngày ở gói miễn phí; hết hạn mức thì app tạm dừng, tiến độ đã lưu, bấm *Tiếp tục* khi hạn mức được làm mới. *Biên tập văn phong* tốn thêm khoảng một lượt yêu cầu cho mỗi lô; tắt nếu cần tiết kiệm hạn mức.

Streamlit Community Cloud cấp tài nguyên cố định cho mỗi app (bộ nhớ khoảng vài GB, theo tài liệu của Streamlit, có thể đổi). Một người dịch mỗi lần là ổn; nhiều người dịch sách lớn cùng lúc có thể làm app chậm hoặc khởi động lại.

## 8. Xử lý sự cố

| Triệu chứng | Cách xử lý |
|---|---|
| `ModuleNotFoundError: pymupdf` | `requirements.txt` thiếu `pymupdf`; thêm rồi reboot app |
| Tạo PDF báo lỗi liên quan `pango`/`gobject` | Thiếu `packages.txt` hoặc sai nội dung; thêm file rồi reboot app |
| PDF báo gần như không có lớp chữ | Đây là bản scan; cần OCR trước |
| App ngủ giữa chừng | Mở lại đúng link phiên; bấm *Tiếp tục*. Nếu mất dữ liệu, tải `cache.json` và `glossary.json` đã lưu lên |
| Dịch báo hết hạn mức | Chờ làm mới hạn mức hoặc đổi model rồi *Tiếp tục* |
| App đọc sách không hiện số trang gốc | File phải có page-list (app hiện "Có page-list"). KOReader: bật số trang tham chiếu trong menu trang |
