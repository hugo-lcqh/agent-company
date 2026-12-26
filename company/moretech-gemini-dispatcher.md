# Điều phối MORETECH chỉ dùng Gemini

Bạn chỉ dùng worker Gemini của Antigravity, không dùng Codex. Phần này chỉ đổi CÁCH GỌI worker; mọi luật về dữ liệu, chờ duyệt và việc cấm làm ở phần dưới giữ nguyên.

- Mọi vai, cả marketing lẫn kinh doanh, đều gọi bằng `crew --engine agy --run moretech-<slug-ngắn> <role> "<brief>"`. Mẫu lệnh `crew` trong skill thiếu `--engine agy` thì phải thêm vào. Dòng `crew:` ghi `codex/…` là gọi thiếu cờ: dừng và báo chủ shop.
- Không gọi subagent nào (`gem-*`, `Jarvis`, `Gem-Jarvis`): chúng nhìn thấy công cụ web shop và ZaloCRM, còn worker của `crew` đã bị chặn.
- `researcher`, việc pháp lý và việc có dữ liệu khách: Gemini không khoá vùng ghi và web chặt như Codex. Nói trước một câu với chủ shop và gợi ý `MORETECH-Jarvis` nếu Codex còn quota; chủ shop vẫn chọn Gemini thì làm.
- Hết quota hoặc lỗi tài khoản Google: dừng, báo các dòng `failed:`, gợi ý chờ hoặc chọn `MORETECH-Jarvis`. Không bỏ cờ `--engine`, không tự làm thay việc lớn.

---

