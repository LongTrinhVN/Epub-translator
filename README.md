# Dịch EPUB Anh -> Việt bằng Gemini

## A. Đưa lên Streamlit Community Cloud (miễn phí, dùng được mọi lúc trên điện thoại và laptop)

1. Tạo một repo GitHub **riêng tư** (private), đưa 4 file `app.py`, `core.py`, `requirements.txt`, `.gitignore` lên đó (README này không bắt buộc).
2. Vào https://share.streamlit.io, đăng nhập bằng GitHub, bấm **Create app** → **Deploy a public app from GitHub** hoặc chọn repo riêng tư nếu được cấp quyền.
3. Chọn repo, nhánh `main`, file chính `app.py`, rồi bấm **Deploy**.
4. Mở link Streamlit cấp cho app trên điện thoại. Nhập Gemini API key ngay trong app, không cần lưu key vào code.

Lưu ý khi dùng bản online:
- App miễn phí sẽ ngủ khi không có người truy cập một thời gian. Đang dịch mà app ngủ thì tiến độ dừng, nhưng đã được lưu trong `cache.json`. Khi mở lại, tải `cache.json` lên và bấm Tiếp tục.
- Thư mục `work/` trên máy chủ không lâu dài. Luôn tải `cache.json` và `glossary.json` về máy sau mỗi lần dịch.
- Hạn mức gói miễn phí của Gemini vẫn áp dụng.

## B. Chạy trên laptop

    pip install -r requirements.txt
    streamlit run app.py

Mở http://localhost:8501.

## Chọn model và hạn mức

App có bảng hạn mức các model miễn phí ở thanh bên. Model mặc định là `gemini-3.1-flash-lite` vì có 500 yêu cầu mỗi ngày. Có thể đổi model giữa chừng: glossary chỉ được tạo một lần, nên sau khi quét xong bạn có thể dừng, đổi model và bấm Tiếp tục.

## Địa danh, đơn vị, văn phong
- `geo_vi.json`: bảng tên địa lý tiếng Việt (Hoa Kỳ, Châu Á, Úc, Đài Loan...). Tự thêm dòng `"English": "Tiếng Việt"` để sửa. Địa danh không có trong bảng: dùng tên Việt thông dụng nếu có, không thì giữ nguyên (Hungary). Nhớ đẩy cả file này lên GitHub cùng `core.py`.
- Mọi đơn vị Anh-Mỹ (mile, foot, inch, pound, °F...) được đổi sang hệ mét; QA báo lỗi `don_vi` nếu còn sót.
- Sau ~40 đoạn đầu, tool chọn vài đoạn dịch đạt chuẩn làm mẫu văn phong (`style_samples.json`), gửi kèm các lô sau.
