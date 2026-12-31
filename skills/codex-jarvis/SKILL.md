---
name: codex-jarvis
description: Điều phối đầy đủ các phòng của Jarvis khi người dùng chọn Codex-Jarvis hoặc $codex-jarvis. Mọi worker chỉ dùng Codex, kể cả khi thử lại và soát chéo.
---

# Codex-Jarvis

Giữ model điều phối đang chọn. Đọc và áp dụng `~/.claude/company/skills/jarvis/references/codex-only.md` cho toàn bộ nhiệm vụ. Nếu không đọc được quy tắc thì dừng trước khi giao việc.

Luôn gọi `crew --engine codex` và kiểm tra hạn mức bằng `crew quota --codex-only`. Khi hết lựa chọn Codex, dừng và báo lỗi. Nếu đang ở hồ sơ MORETECH, giữ giới hạn của shop và dùng `$moretech-codex-jarvis`.
