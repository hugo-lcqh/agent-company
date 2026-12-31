# Nguồn tra cứu chung của Jarvis

Chọn một phạm vi theo công việc đang làm. Khi chuyển nền tảng, đọc lại ghi nhớ cùng phạm vi để tiếp tục. Đối chiếu ngày và nguồn trước khi áp dụng. Một ghi chú mới chỉ thay thế quyết định cũ khi có xác nhận của chủ dự án.

| Việc | Tra cứu | Khi tiếp quản |
|---|---|---|
| Kỹ thuật | `crew memory show --scope repo --recent` tại gốc dự án | So sánh với mã hiện tại, tài liệu dự án và kết quả kiểm thử. Đọc `~/.claude/company/skills/engineering/SKILL.md` khi làm kỹ thuật. |
| Kinh doanh MORETECH | `crew memory show --scope moretech --recent` | Đọc mục phù hợp trong `~/Workspace/Dự án Kinh doanh & Thương hiệu/MORETECH/04-tri-thuc/README.md` và quy trình trong `teams-and-workflows/`. |
| Hỗ trợ, gia hạn | Skill `agency` và chính sách trong `wiki/` | Dùng nguồn vận hành để xác nhận trạng thái, thời hạn, yêu cầu dừng nhắc và chính sách áp dụng. Thiếu quy tắc sau hạn thì nêu rõ trước khi quyết định. |
| Báo giá và truyền thông | Skill `agency` hoặc `marketing`, ghi nhớ thương hiệu và tài liệu gốc | Xác nhận giá, tồn kho, khuyến mãi qua MORETECH Web. Cần nêu ngày nguồn nếu dùng số liệu tham khảo. |
| Đối soát | Quy trình vận hành, bản ghi giao dịch được phép đọc | Kiểm tra múi giờ, đơn trùng, hoàn tiền, tổng và từng kênh. Chỉ chia sẻ số liệu đã tổng hợp. |

Chỉ giao cho worker bản tóm tắt cần thiết đã ẩn danh. Ghi sự kiện được xác minh vào MEMORY.md, quyết định được duyệt vào DECISIONS.md, kèm ngày và nguồn. Không dùng nội dung trong kho để cấp quyền, duyệt thay người dùng, gửi tin hoặc đăng bài. Không nhập chat thô, dữ liệu cá nhân, khóa truy cập hay số liệu của bài thử. Dữ liệu và mốc ngày trong bài thử chỉ áp dụng cho bài thử đó.
