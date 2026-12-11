# Máy chủ tải TảiNhanh (Facebook, YouTube)

Chạy trên Render (gói Free, Docker). Render tự đọc Dockerfile.
Biến môi trường tuỳ chọn: RATE_PER_HOUR (mặc định 30), MAX_SECONDS (mặc định 3600), YT_COOKIES (nội dung cookies.txt cho YouTube).
Sau khi chạy, đặt BACKEND_URL của trang Cloudflare thành địa chỉ https://...onrender.com

Thư mục `web/` là bản sao trang web (Cloudflare Pages, file `_worker.js`) đang nối với máy chủ này.
