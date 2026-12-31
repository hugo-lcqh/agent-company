---
name: jarvis
description: Điều phối Agent Company khi người dùng gọi $jarvis hoặc Jarvis trong Codex. Mặc định ưu tiên Codex cho worker, dự phòng bằng Gemini và Claude qua Antigravity. Dùng đúng skill riêng khi người dùng chọn một biến thể Jarvis.
---

# Jarvis trên Codex

Khi người dùng chọn `MORETECH-Codex-Jarvis` hoặc `MORETECH-Jarvis`, hay phiên đặt `CREW_MORETECH=1`, đọc skill tương ứng trong `~/.claude/company/skills/moretech-codex-jarvis/SKILL.md` hoặc `~/.claude/company/skills/moretech-jarvis/SKILL.md` rồi dừng quy trình chung tại đây. Nếu phiên hoặc người dùng yêu cầu chỉ dùng Codex thì chọn bản MORETECH chỉ dùng Codex.

Giữ model điều phối mà người dùng đã chọn trong Codex. Nếu phiên chưa có hướng dẫn điều phối chung, đọc `~/.claude/company/dispatcher.md`. Đọc quy trình tương ứng trong `~/.claude/company/skills/<tên>/SKILL.md`. Chọn `engineering` cho kỹ thuật, `marketing` cho nội dung và `agency` cho kinh doanh hoặc phối hợp nhiều phòng.

## Chọn chế độ

- Nếu người dùng yêu cầu chỉ dùng Codex, gọi `Codex-Jarvis` hoặc phiên đã đặt `CREW_CODEX_ONLY=1`, đọc [quy tắc chỉ dùng Codex](references/codex-only.md) và làm theo cho toàn bộ worker, kể cả khi thử lại và đánh giá độc lập. Giữ giới hạn của phiên và bỏ qua phần hỗn hợp bên dưới.
- Nếu người dùng chọn `Gem-Jarvis`, giữ chế độ riêng của phiên đó. Trong Codex, hướng dẫn mở `agy --agent Gem-Jarvis` và dừng điều phối hỗn hợp.
- Trong phiên Codex thông thường, `$jarvis` và lời gọi Jarvis mặc định dùng chế độ hỗn hợp.

## Mặc định dùng chế độ hỗn hợp

- Giao việc bằng `crew <role>[:<level>] "<brief>"`, giữ các cờ `--run` và `--report` khi cần. Không thêm `--engine` hoặc đặt `CREW_CODEX_ONLY`. Gộp các việc độc lập có phạm vi tách biệt vào một lệnh để chạy song song.
- Trước đợt từ ba việc, chạy `crew quota`. Để `crew` chọn model theo vai trò, độ khó, cấu hình cục bộ, hạn mức khả dụng và thời gian chờ. Chuỗi mặc định ưu tiên Codex, sau đó Gemini rồi Claude qua Antigravity nếu có trong chuỗi. Không đổi tài khoản, sửa chuỗi hay gọi từng nhà cung cấp thủ công.
- Kiểm tra manifest và dòng trạng thái `codex/` hoặc `agy/` cho từng việc. Làm theo quy trình kiểm thử và duyệt của phòng phụ trách. Nếu gặp `permission_denied` hoặc worker đã sửa file trước khi lỗi, dừng chuyển model và kiểm tra phạm vi. Khi hết lựa chọn, báo lý do và thời điểm có lại hạn mức nếu biết.
